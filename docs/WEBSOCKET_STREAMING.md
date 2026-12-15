# WebSocket Real-Time Audio Streaming (`/ws/analyze` & `/ws/v1/analyze`)

## Overview
VoiceShield provides two WebSocket streaming endpoints:
1. **`/ws/analyze`** (Primary authenticated unified endpoint): Supports `deepfake_detection`, `risk_assessment`, and `combined` modes (`X-API-Key` header or `api_key` query parameter). For `pcm_s16le` streams in `deepfake_detection` and `combined` modes, it segments audio into 5-second windows via `AudioWindowBuffer` and streams incremental `window_received`, `prediction`, and `progress` events **before** `end` is received, followed by `processing` and `final_result` at `end`. Non-PCM formats (`wav`, `mp3`, `flac`, `ogg`) and `risk_assessment` mode process the assembled stream on `end`.
2. **`/ws/v1/analyze`** (5-second windowed cloud orchestrator endpoint): Real-time `pcm_s16le` binary audio streaming with automatic segmentation into 5-second inference windows, incremental `prediction`/`progress` events, and `completed` summary via the Cloud Inference Orchestrator.

## Connection Lifecycle
1. **Connect** to `ws://localhost:8000/ws/v1/analyze` (or `wss://<your-cloudflare-domain>/ws/v1/analyze`).
2. **Initialize**: Send a JSON `start` message.
3. **Ready**: Server responds with `ready` including `window_bytes`.
4. **Stream**: Send arbitrary-sized binary `pcm_s16le` frames. Server buffers and emits `window_received`, `prediction`, and `progress` events as 5-second windows complete.
5. **End**: Send `{"type": "end"}`. Server flushes any remaining partial audio (< 5s), runs final inference, and emits `completed`.

## Protocol Messages

### Client → Server: `start`
```json
{
  "type": "start",
  "session_id": "session_001",
  "audio_format": "pcm_s16le",
  "sample_rate": 16000,
  "channels": 1,
  "window_duration": 5
}
```

### Client → Server: Binary Audio Frames
Raw `pcm_s16le` binary frames of any size. `AudioWindowBuffer` segments them into exact `sample_rate * channels * 2 * window_duration` byte windows.

### Client → Server: `end`
```json
{
  "type": "end"
}
```

### Server → Client Events
- `ready`: Session initialized.
- `window_received`: A 5-second window (or final partial window) was queued.
- `prediction`: Incremental window inference result (`window_index`, `start`, `end`, `valid_duration`, `is_partial`, `result`, `confidence`).
- `progress`: Processing progress (`windows_completed`, `received_duration`, `queue_depth`).
- `completed`: Final aggregated result (`prediction_id`, `global_result`, `global_confidence`, `risk_level`, `actual_audio_duration`, `windows_processed`, `segments`, `processing_metadata`).
- `error`: Structured error (`error_code`, `detail`).

## Limits & Configuration
- `CFIC_WS_MAX_AUDIO_DURATION_SECONDS`: `300.0` (5 minutes)
- `CFIC_WS_MAX_BUFFER_BYTES`: `10485760` (10 MiB)
- `CFIC_WS_QUEUE_MAXSIZE`: `16` (bounded backpressure queue)
- `CFIC_WS_IDLE_TIMEOUT_SECONDS`: `60.0`

## Example Python Client
```python
import asyncio, json, websockets

async def stream_audio(pcm_bytes: bytes):
    uri = "ws://localhost:8000/ws/v1/analyze"
    async with websockets.connect(uri) as ws:
        await ws.send(json.dumps({
            "type": "start",
            "session_id": "py_client_001",
            "audio_format": "pcm_s16le",
            "sample_rate": 16000,
            "channels": 1,
            "window_duration": 5,
        }))
        print(await ws.recv())  # ready

        for i in range(0, len(pcm_bytes), 32000):
            await ws.send(pcm_bytes[i:i+32000])
        await ws.send(json.dumps({"type": "end"}))

        async for msg in ws:
            data = json.loads(msg)
            print(data)
            if data.get("type") == "completed":
                break
```

## Example JavaScript Client
```javascript
const ws = new WebSocket("wss://api.example.com/ws/v1/analyze");
ws.onopen = () => {
  ws.send(JSON.stringify({
    type: "start",
    session_id: "js_client_001",
    audio_format: "pcm_s16le",
    sample_rate: 16000,
    channels: 1,
    window_duration: 5
  }));
};
ws.onmessage = (event) => {
  const msg = JSON.parse(event.data);
  console.log(msg);
};
```

## Testing
```bash
# Unit & WebSocket integration tests
.venv/Scripts/python.exe -m pytest api-gateway/tests/unit/test_audio_window_buffer.py api-gateway/tests/integration/test_ws_analyze.py -v
```
