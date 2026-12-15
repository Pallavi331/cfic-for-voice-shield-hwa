# CloudForge Intelligence Core (CFIC) × VoiceShield

<p align="center">
  <strong>Team Prompt Pirates</strong><br/>
  SAI Labs · HackWithAditya 2026
</p>

> **Building Intelligence. Securing Voices.**

CFIC (CloudForge Intelligence Core) is a distributed AI inference and orchestration platform powering **VoiceShield**, a real-time voice security system designed to detect AI-generated speech, manipulated audio, voice impersonation, and conversational fraud.

CFIC combines acoustic deepfake detection, language identification, multilingual automatic speech recognition, and conversational risk assessment through independently deployable AI microservices.

The platform uses a microservices architecture with Docker Compose, FastAPI, an inference orchestrator, and Cloudflare Tunnel for secure public API access.

VoiceShield's Android client communicates with the platform through real-time WebSocket audio streaming and chunk-based inference.

---

# 1. Project Overview

VoiceShield addresses two complementary dimensions of voice security.

## 1.1 Acoustic intelligence

Determines whether incoming audio contains genuine human speech or potentially synthetic/manipulated speech.

- PellaV2 K12 INT8 acoustic detection.
- Five-second audio inference windows.
- Segment-level predictions.
- Confidence-based classification.
- Global prediction aggregation.
- Partial audio-window processing.

**PellaV2 K12 INT8 is the sole deepfake detection model in the current architecture.**

## 1.2 Conversational intelligence

Evaluates recognized speech to identify suspicious or potentially fraudulent conversational behavior.

- Automatic language identification.
- Language-specific speech recognition.
- English, Telugu, and Hindi ASR.
- Gemma-powered RIAS conversational assessment.
- Fraud, impersonation, threats, urgency, and social-engineering analysis.

## 1.3 Core objectives

- Detect AI-generated and manipulated speech.
- Identify supported spoken languages.
- Transcribe multilingual speech.
- Detect suspicious conversational intent.
- Combine acoustic and conversational evidence.
- Return structured inference results.
- Support real-time streaming and chunk-based processing.
- Maintain independently deployable model services.
- Operate within constrained CPU and memory environments.

---

# 2. System Architecture

CFIC follows a decoupled microservices architecture deployed using Docker Compose.

## 2.1 High-level architecture

```mermaid
flowchart TD
    A["VoiceShield Android Application"] --> B["Cloudflare Edge"]
    B --> C["Cloudflare Tunnel"]
    C --> D["API Gateway :8000"]

    D --> E["WebSocket Streaming"]
    E --> F["Audio Buffer and Chunk Processor"]

    F --> G["Cloud Inference Orchestrator :8200"]

    G --> H["PellaV2 K12 INT8 :8321"]
    G --> I["Language Identification :8301"]

    I --> J{"Language Router"}

    J -->|English| K["English ASR :8311"]
    J -->|Telugu| L["Telugu IndicConformer :8312"]
    J -->|Hindi| M["Hindi IndicConformer :8313"]

    K --> N["Transcript"]
    L --> N
    M --> N

    N --> O["Gemma RIAS :8331"]

    H --> P["Acoustic Evidence"]
    O --> Q["Conversational Evidence"]

    P --> R["CFIC Result Aggregation"]
    Q --> R

    R --> S["Analysis Response"]
    S --> A
```

## 2.2 Architectural layers

| Layer | Component | Responsibility |
|---|---|---|
| Client | VoiceShield Android | Real-time audio capture and streaming |
| Edge | Cloudflare | Public HTTPS/WSS ingress |
| Gateway | FastAPI API Gateway | Authentication, WebSocket and request management |
| Audio processing | Streaming Audio Buffer | Audio normalization and chunk reconstruction |
| Orchestration | Cloud Inference Orchestrator | Model coordination and routing |
| Acoustic intelligence | PellaV2 K12 INT8 | Synthetic speech detection |
| Language intelligence | Open-Vakgyata | Language identification |
| Speech intelligence | Whisper / IndicConformer | Speech recognition |
| Conversational intelligence | Gemma RIAS | Conversational risk assessment |
| Decision intelligence | CFIC aggregation | Structured evidence aggregation |

## 2.3 Current Docker services

The current deployment contains eight CFIC application services and one Cloudflare Tunnel service.

| Service | Container | Internal Port |
|---|---|---:|
| API Gateway | `cfic-api-gateway` | 8000 |
| Inference Orchestrator | `cfic-inference-orchestrator` | 8200 |
| Language Identification | `cfic-model-lid` | 8301 |
| English ASR | `cfic-model-asr-en` | 8311 |
| Telugu ASR | `cfic-model-asr-te` | 8312 |
| Hindi ASR | `cfic-model-asr-hi` | 8313 |
| PellaV2 K12 INT8 | `cfic-model-pellav2` | 8321 |
| Gemma RIAS | `cfic-model-rias-gemma` | 8331 |
| Cloudflare Tunnel | `cfic-cloudflared` | Outbound tunnel |

**Removed services:**

- `model-vmc-south`
- `model-aasist-fallback`

Their Docker Compose definitions, active routing configurations, model directories, and running containers have been removed.

There is no VMC or AASIST fallback in the current deepfake detection pipeline.

---

# 3. Inference Architecture

The Cloud Inference Orchestrator coordinates the individual model services.

## 3.1 Acoustic detection flow

```mermaid
flowchart TD
    A["Incoming Audio Window"] --> B["Audio Normalization"]
    B --> C["PellaV2 K12 INT8"]
    C --> D["Acoustic Prediction"]
    D --> E["Confidence and Segment Result"]
    E --> F["Global Aggregation"]
```

The acoustic detection pipeline exclusively uses PellaV2 K12 INT8.

If PellaV2 is unavailable, the inference pipeline must report an explicit failure rather than silently switching to another model or returning a mock prediction.

## 3.2 Conversational risk assessment flow

```mermaid
flowchart TD
    A["Incoming Audio"] --> B["Language Identification"]
    B --> C{"Detected Language"}

    C -->|en| D["English ASR"]
    C -->|te| E["Telugu ASR"]
    C -->|hi| F["Hindi ASR"]

    C -->|Unsupported| G["Unsupported Language Handling"]

    D --> H["Recognized Transcript"]
    E --> H
    F --> H

    H --> I["Gemma RIAS"]
    I --> J["Conversational Risk Assessment"]
```

## 3.3 Language routing

| Language | Language Code | Model | Service |
|---|---|---|---|
| English | `en` | Whisper Base English | `model-asr-en` |
| Telugu | `te` | IndicConformer Telugu | `model-asr-te` |
| Hindi | `hi` | IndicConformer Hindi | `model-asr-hi` |

Unsupported languages are handled through the orchestrator's language-routing policy. They must not be silently routed to an unrelated ASR model.

## 3.4 Combined analysis

The combined analysis coordinates:

1. Acoustic deepfake detection through PellaV2.
2. Language identification through LID.
3. Language-specific speech recognition.
4. Conversational risk assessment through RIAS.
5. Aggregation of the available inference results.

Acoustic authenticity and conversational intent are separate signals. A genuine-sounding voice can still participate in a fraudulent conversation.

---

# 4. Real-Time WebSocket Audio Streaming

The primary VoiceShield Android integration uses real-time WebSocket streaming.

**Public WebSocket endpoint**

```text
wss://cfic-api.yuvatejasainadh.me/ws/analyze
```

**Local WebSocket endpoint**

```text
ws://localhost:8000/ws/analyze
```

The WebSocket implementation supports real-time audio delivery, 5-second PCM chunk buffering, and incremental inference (`prediction` and `progress` events emitted before `end` for `pcm_s16le` in `deepfake_detection` and `combined` modes, plus `final_result` on `end`). Risk-only (`risk_assessment`) and non-PCM container formats (`wav`, `mp3`, `flac`, `ogg`) are evaluated on `end`. The legacy `/ws/v1/analyze` endpoint is also preserved for Cloud Inference Orchestrator windowed streaming.

There is no audio recording or file-upload workflow in the VoiceShield streaming integration.

## 4.1 Streaming architecture

```mermaid
flowchart TD
    A["Android Microphone"] --> B["Real-Time Audio Capture"]
    B --> C["Audio Chunking"]
    C --> D["WebSocket Client"]

    D --> E["API Gateway"]
    E --> F["Streaming Session Manager"]

    F --> G["Audio Window Buffer"]
    G --> H["Bounded Processing Queue"]

    H --> I["Inference Worker"]
    I --> J["Cloud Inference Orchestrator"]

    J --> K["PellaV2 / LID / ASR / RIAS"]

    K --> L["Inference Results"]
    L --> M["Progress and Prediction Events"]
    M --> D
```

## 4.2 Audio format

The streaming pipeline uses a canonical audio representation.

| Property | Value |
|---|---|
| Encoding | PCM signed 16-bit little-endian |
| Sample rate | 16,000 Hz |
| Channels | Mono |
| Sample width | 16 bits |
| Transport | Binary WebSocket frames |
| Default inference window | 5 seconds |

Incoming audio chunks are reconstructed into inference windows by the server. Network chunk boundaries do not have to align with inference-window boundaries.

## 4.3 Five-second audio windowing

At 16 kHz mono PCM s16le:

```text
16,000 samples/second
× 2 bytes/sample
× 5 seconds

= 160,000 bytes
```

Examples:

| Audio Duration | PCM Payload | Inference Windows |
|---|---:|---|
| 5 seconds | 160,000 bytes | 1 complete |
| 7 seconds | 224,000 bytes | 1 complete + 1 partial |
| 10 seconds | 320,000 bytes | 2 complete |
| 12 seconds | 384,000 bytes | 2 complete + 1 partial |

Partial windows are handled according to the existing streaming finalization logic.

## 4.4 Analysis modes

The unified WebSocket implementation supports:

| Mode | Function |
|---|---|
| `deepfake_detection` | Acoustic deepfake detection using PellaV2 |
| `risk_assessment` | Language identification, ASR, and RIAS |
| `combined` | Combined acoustic and conversational analysis |

The default Android streaming mode is `deepfake_detection`. Users can change the analysis mode through the application settings.

## 4.5 Streaming safeguards

The implementation includes:

- Independent streaming sessions.
- Authentication.
- Five-second audio-window reconstruction.
- Partial audio-window processing.
- Bounded processing queues.
- Backpressure handling.
- Maximum payload handling.
- Session cleanup.
- Disconnect handling.
- Partial failure handling.
- Incremental inference results.

**Important:** Preserve the existing WebSocket protocol and chunking implementation when modifying the gateway or Android application.

---

# 5. Acoustic Intelligence — PellaV2 K12 INT8

PellaV2 is the only acoustic deepfake detection model in the current CFIC architecture.

It uses a K12 INT8 quantized checkpoint to reduce CPU memory consumption and support inference in a constrained Docker environment.

## 5.1 Model information

| Parameter | Value |
|---|---|
| Model | PellaV2 |
| Variant | K12 |
| Quantization | INT8 |
| Runtime | PyTorch CPU |
| Checkpoint | `pellav2_k12_int8_final.pt` |
| Input sample rate | 16 kHz |
| Default threshold | 0.50 |

## 5.2 Model source

Hugging Face:

https://huggingface.co/varunpadavala/cfic-pellav2-k12-int8

Pinned revision:

```text
7e07beb19629efd2edd959112d2cebf57cbcfb91
```

Checkpoint SHA-256:

```text
41c14cd6252fd3e94475b3277eb13b6f8fc463d5edf5b741b521f14bcfda0f98
```

## 5.3 Model directory

```text
cloud-inference/
└── models/
    └── pellav2/
        ├── app/
        │   ├── config.py
        │   ├── model.py
        │   └── main.py
        ├── config/
        │   ├── w2v_bert_config.json
        │   └── k12_calibration.json
        ├── weights/
        │   └── pellav2_k12_int8_final.pt
        └── Dockerfile
```

## 5.4 Runtime configuration

```env
PELLAV2_USE_MOCK=false
PELLAV2_CHECKPOINT_FORMAT=int8
PELLAV2_MODEL_PATH=/app/weights/pellav2_k12_int8_final.pt
PELLAV2_CONFIG_PATH=/app/config/w2v_bert_config.json
PELLAV2_CALIBRATION_PATH=/app/config/k12_calibration.json
PELLAV2_THRESHOLD=0.50
```

## 5.5 Readiness verification

```powershell
curl.exe -i http://localhost:8321/ready
```

The readiness endpoint should indicate that the model has loaded successfully.

A healthy container alone is not proof of successful inference. Always validate actual model predictions using audio samples.

---

# 6. Language Intelligence — LID and ASR

## 6.1 Language Identification

Selected model:

```text
onecxi/open-vakgyata
```

Service:

```text
model-lid
Port: 8301
```

Responsibilities:

- Detect the spoken language.
- Return language identification results.
- Provide language codes for downstream routing.
- Handle unsupported languages.
- Prevent inappropriate ASR selection.

## 6.2 English ASR

Service:

```text
model-asr-en
Port: 8311
```

Model:

```text
Whisper Base English
```

Responsibilities:

- Convert English speech into text.
- Supply recognized text to the RIAS pipeline.

## 6.3 Telugu ASR

Service:

```text
model-asr-te
Port: 8312
```

Official Hugging Face model:

```text
ai4bharat/indicconformer_stt_te_hybrid_rnnt_large
```

Checkpoint:

```text
cloud-inference/models/asr/indicconformer/telugu/weights/
indicconformer_stt_te_hybrid_rnnt_large.nemo
```

## 6.4 Hindi ASR

Service:

```text
model-asr-hi
Port: 8313
```

Official Hugging Face model:

```text
ai4bharat/indicconformer_stt_hi_hybrid_rnnt_large
```

Checkpoint:

```text
cloud-inference/models/asr/indicconformer/hindi/weights/
indicconformer_stt_hi_hybrid_rnnt_large.nemo
```

## 6.5 IndicConformer implementation

The Telugu and Hindi ASR services use real NeMo model loading with the AI4Bharat NeMo fork.

Implementation characteristics:

- CPU-based PyTorch inference.
- 16 kHz audio processing.
- Language-specific model configuration.
- Audio decoding and resampling.
- Real checkpoint loading.
- Model readiness checks.
- No mock fallback when real inference is required.

Model weights are maintained outside Git and must not be committed.

## 6.6 ASR validation results

Previously verified sample outputs:

| Language | Example Transcription | Reported Latency |
|---|---|---:|
| Telugu | నమస్కారం మీ బ్యాంక్ ఖాతా వివరాలు తనిఖీ చేయండి | 612.77 ms |
| Hindi | नमस्ते कृपया अपने बैंक खाते की जाँच करें | 556.58 ms |

These are individual sample measurements, not guaranteed production latency.

---

# 7. Conversational Intelligence — RIAS Gemma

RIAS (Risk Intelligence Assessment System) analyzes recognized speech to identify suspicious conversational behavior.

Service:

```text
model-rias-gemma
Port: 8331
```

RIAS operates independently of PellaV2.

## 7.1 Responsibilities

- Analyze recognized transcripts.
- Identify potentially fraudulent conversational intent.
- Detect artificial urgency.
- Identify financial manipulation.
- Detect impersonation attempts.
- Identify threatening or coercive language.
- Recognize social-engineering patterns.
- Return structured risk-assessment results.

## 7.2 Processing flow

```mermaid
flowchart TD
    A["Recognized Transcript"] --> B["RIAS Input"]
    B --> C["Gemma Inference"]
    C --> D["Risk Classification"]
    D --> E["Structured Assessment"]
    E --> F["Orchestrator"]
```

The RIAS service is invoked through the orchestrator's conversational risk-assessment pipeline.

Model readiness and successful inference should be checked independently.

---

# 8. Public API and Cloudflare Deployment

The public application entry point is:

```text
https://cfic-api.yuvatejasainadh.me
```

Cloudflare Tunnel forwards external HTTPS and WebSocket traffic to the API Gateway.

## 8.1 Production endpoints

| Interface | URL |
|---|---|
| Public API base | `https://cfic-api.yuvatejasainadh.me` |
| Public WebSocket | `wss://cfic-api.yuvatejasainadh.me/ws/analyze` |
| Health check | `https://cfic-api.yuvatejasainadh.me/health` |
| Local API Gateway | `http://localhost:8000` |
| Local API documentation | `http://localhost:8000/docs` |

## 8.2 Traffic flow

```mermaid
flowchart LR
    A["VoiceShield Android"] --> B["Cloudflare Edge"]
    B --> C["Cloudflare Tunnel"]
    C --> D["API Gateway :8000"]
    D --> E["Private Docker Network"]
    E --> F["Inference Orchestrator :8200"]
    F --> G["Model Microservices"]
```

## 8.3 Health verification

Public API:

```powershell
curl.exe -i https://cfic-api.yuvatejasainadh.me/health
```

Local API:

```powershell
curl.exe -i http://localhost:8000/health
```

Orchestrator:

```powershell
curl.exe -i http://localhost:8200/health
```

The orchestrator health response reports the configured downstream services.

Individual model readiness should also be checked before running inference.

---

# 9. Repository Structure

```text
CFIC-VoiceShield-HackVersion/
│
├── api-gateway/
│   ├── app/
│   │   ├── api/
│   │   ├── core/
│   │   ├── middleware/
│   │   ├── orchestration/
│   │   ├── schemas/
│   │   └── services/
│   │
│   ├── tests/
│   │   ├── unit/
│   │   ├── integration/
│   │   └── contracts/
│   │
│   └── Dockerfile
│
├── cloud-inference/
│   ├── orchestrator/
│   │   ├── app/
│   │   │   ├── api/
│   │   │   ├── core/
│   │   │   ├── routing/
│   │   │   ├── schemas/
│   │   │   └── services/
│   │   └── tests/
│   │
│   ├── models/
│   │   ├── lid/
│   │   ├── asr/
│   │   │   └── indicconformer/
│   │   │       ├── telugu/
│   │   │       └── hindi/
│   │   ├── pellav2/
│   │   │   ├── app/
│   │   │   ├── config/
│   │   │   ├── weights/
│   │   │   └── Dockerfile
│   │   └── rias/
│   │
│   └── shared/
│
├── docs/
│   ├── WEBSOCKET_STREAMING.md
│   ├── AUDIO_FORMAT_SUPPORT.md
│   └── architecture/
│
├── infrastructure/
│   ├── monitoring/
│   ├── postgres/
│   └── redis/
│
├── scripts/
│
├── docker-compose.yml
├── .env.example
├── requirements-dev.txt
└── README.md
```

This is a conceptual repository layout. Refer to the actual repository for the exact current file structure.

**Removed directories:**

```text
cloud-inference/models/vmc-south/
cloud-inference/models/aasist-fallback/
```

These directories are no longer part of the active architecture.

---

# 10. Installation and Deployment

## 10.1 Prerequisites

- Windows 10/11, Linux, or macOS.
- Docker Desktop or Docker Engine.
- Docker Compose V2.
- Git.
- Python 3.10 or later for local development.
- Sufficient available RAM and CPU resources.
- Required model checkpoints.
- Cloudflare Tunnel token for public deployment.

## 10.2 Clone the repository

```powershell
git clone https://github.com/yuvatejasainadh/cfic-for-voice-shield-hwa.git

cd cfic-for-voice-shield-hwa
```

## 10.3 Configure environment variables

Create the environment file:

```powershell
Copy-Item .env.example .env
```

Configure the required variables using the actual Compose configuration.

Example:

```env
CFIC_API_KEY=your-local-api-key
CLOUDFLARE_TUNNEL_TOKEN=your-cloudflare-tunnel-token
```

Set all required model service URLs and application configuration according to `docker-compose.yml`.

Never commit real credentials, API keys, Hugging Face tokens, or private configuration files.

## 10.4 Prepare model checkpoints

Ensure all required model checkpoints are available in their configured directories.

Important model artifacts include:

```text
PellaV2:
cloud-inference/models/pellav2/weights/

Telugu ASR:
cloud-inference/models/asr/indicconformer/telugu/weights/

Hindi ASR:
cloud-inference/models/asr/indicconformer/hindi/weights/

English ASR:
Configured English ASR model directory.

LID:
Configured Open-Vakgyata model directory.

RIAS:
Configured Gemma model directory.
```

Telugu and Hindi model downloads require appropriate Hugging Face access.

The model weights must remain outside version control.

## 10.5 Validate Docker Compose

```powershell
docker compose config
```

Resolve configuration errors and missing required variables before starting services.

## 10.6 Build services

```powershell
docker compose build
```

## 10.7 Start the complete stack

```powershell
docker compose up -d
```

## 10.8 Check container status

```powershell
docker compose ps
```

Expected application services:

```text
cfic-api-gateway
cfic-inference-orchestrator
cfic-model-lid
cfic-model-asr-en
cfic-model-asr-te
cfic-model-asr-hi
cfic-model-pellav2
cfic-model-rias-gemma
cfic-cloudflared
```

## 10.9 Inspect logs

All services:

```powershell
docker compose logs -f
```

API Gateway:

```powershell
docker compose logs -f api-gateway
```

Orchestrator:

```powershell
docker compose logs -f cloud-inference-orchestrator
```

PellaV2:

```powershell
docker compose logs -f model-pellav2
```

RIAS:

```powershell
docker compose logs -f model-rias-gemma
```

## 10.10 Stop services

```powershell
docker compose down
```

Avoid deleting named volumes or model caches unless intentionally required.

---

# 11. Testing and Validation

CFIC includes unit tests and integration tests for model routing, inference orchestration, WebSocket streaming, and audio processing.

## 11.1 Orchestrator tests

Run from the orchestrator directory:

```powershell
cd cloud-inference/orchestrator

pytest tests -v
```

Previously verified after removal of VMC South and AASIST:

```text
18/18 tests passed
```

The test suite includes:
- Language routing.
- PellaV2 integration.
- RIAS integration.
- Unsupported language handling.
- Orchestrator inference behavior.

## 11.2 WebSocket integration tests

Run the existing WebSocket integration tests:

```powershell
pytest api-gateway/tests/integration/test_ws_unified.py -v
```

Previously verified result:

```text
16/16 tests passed
```

Coverage includes:

- Authentication.
- Analysis mode isolation.
- Audio chunking.
- Maximum payload handling.
- Session cleanup.
- Partial failure handling.

## 11.3 Telugu and Hindi ASR tests

Run the relevant ASR test suites using the project's configured Python environment.

Previously verified:

- Telugu ASR: 2/2 passed.
- Hindi ASR: 2/2 passed.

Both services successfully loaded real IndicConformer checkpoints and produced sample transcriptions.

## 11.4 Real audio evaluation

Use appropriately labeled and consented audio samples.

Recommended evaluation categories:

- Genuine human speech.
- AI-generated speech.
- Voice-cloned speech.
- Partially manipulated speech.
- English recordings.
- Telugu recordings.
- Hindi recordings.

Measure:

- Accuracy.
- Precision.
- Recall.
- F1-score.
- Equal Error Rate.
- False Acceptance Rate.
- False Rejection Rate.
- Segment-level confidence.
- Inference latency.
- Peak memory consumption.

Synthetic test fixtures should not be treated as proof of real-world detection accuracy.

---

# 12. Concurrent Execution and Resource Verification

The full CFIC stack has undergone an initial concurrent startup and inference verification on Windows using Docker Desktop and WSL2.

## 12.1 Tested environment

| Resource | Measured Value |
|---|---:|
| Windows physical RAM | 15.65 GiB |
| Available Windows RAM at baseline | 3.23 GiB |
| Logical CPUs | 12 |
| Docker / WSL2 CPUs | 12 |
| Docker / WSL2 memory limit | 7.583 GiB |

## 12.2 Service verification

The following services were verified after the architecture cleanup:

| Service | Container | Reported Status |
|---|---|---|
| API Gateway | `cfic-api-gateway` | Healthy |
| Inference Orchestrator | `cfic-inference-orchestrator` | Healthy |
| Language Identification | `cfic-model-lid` | Healthy |
| English ASR | `cfic-model-asr-en` | Healthy |
| Telugu ASR | `cfic-model-asr-te` | Healthy |
| Hindi ASR | `cfic-model-asr-hi` | Healthy |
| PellaV2 | `cfic-model-pellav2` | Healthy |
| RIAS Gemma | `cfic-model-rias-gemma` | Healthy |
| Cloudflare Tunnel | `cfic-cloudflared` | Running |

## 12.3 Observed memory consumption

Previous full-stack measurements:

| Service | Observed RAM |
|---|---:|
| Telugu ASR | 1.311 GiB |
| Hindi ASR | 1.311 GiB |
| PellaV2 | 1.043 GiB |
| RIAS Gemma | 1.049 GiB |
| LID | 350.6 MiB |
| English ASR | 312.8 MiB |
| Orchestrator | 45.77 MiB |
| API Gateway | 43.97 MiB |

These are observed measurements from the reported test, not fixed resource requirements.

## 12.4 Concurrent inference test

Three concurrent inference requests were submitted through the Cloud Inference Orchestrator:

- Telugu.
- Hindi.
- English.

Reported results:

| Metric | Result |
|---|---:|
| Concurrent requests | 3 |
| Successful requests | 3 |
| Failed requests | 0 |
| Average reported latency | 22,719.5 ms |
| OOM kills | 0 |

PellaV2 spoof inference succeeded for all three requests.

**Important test limitation:** The synthetic gTTS Telugu and Hindi samples were incorrectly identified by LID as Gujarati (`gu`). Consequently, ASR was skipped by the unsupported-language guard. This test verified concurrent request handling and the guard behavior, but it did not prove successful Telugu and Hindi end-to-end ASR through LID.

Real Telugu and Hindi recordings must be used for a valid multilingual end-to-end test.

## 12.5 Before and after architecture cleanup

| Measurement | Before removal | After removal |
|---|---:|---:|
| Docker memory usage | ~6.10 GiB | ~5.99 GiB |
| WSL2 memory limit | 7.583 GiB | 7.583 GiB |
| OOM kills | 0 | 0 |
| Container restarts | 0 | 0 |

The observed memory reduction was approximately 0.11 GiB.

Removing VMC South and AASIST simplified the architecture and removed unnecessary fallback services. The actual memory reduction was relatively small.

## 12.6 Current verification verdict

**PASS WITH LIMITATIONS**

Verified:
- Remaining services started and became healthy.
- PellaV2 is the only deepfake detection model.
- Orchestrator regression tests passed.
- Three concurrent inference requests completed without OOM.
- No container restarts were reported.

Still requiring further verification:
- Sustained concurrent inference.
- Full real-audio Telugu and Hindi end-to-end routing.
- Multiple simultaneous WebSocket sessions under load.
- REST and WebSocket coexistence under sustained load.
- Peak memory during sustained RIAS and PellaV2 inference.

A successful short test does not guarantee that OOM cannot occur under higher traffic or longer workloads.

---

# 13. Security and Reliability

## 13.1 API security

The API Gateway provides configuration for:

- API-key authentication.
- Request validation.
- WebSocket authentication.
- Structured error handling.
- Request management.
- Payload limits.

## 13.2 Infrastructure security

- Keep model-serving endpoints private.
- Expose only the API Gateway through Cloudflare Tunnel.
- Store credentials outside Git.
- Never expose model-service ports publicly.
- Avoid logging sensitive audio or authentication information.
- Validate incoming WebSocket control messages.
- Apply appropriate request and inference timeouts.

## 13.3 Reliability

The architecture supports:

- Independent model containers.
- Model readiness checks.
- Health checks.
- Bounded WebSocket processing queues.
- Audio buffer limits.
- Session cleanup.
- Downstream error handling.
- Explicit model inference failures.

A healthy container does not automatically indicate successful model inference. Validate model readiness and actual predictions independently.

---

# 14. Team — Prompt Pirates

**Organization:** SAI Labs  
**Event:** HackWithAditya 2026

| Contributor | Role | Primary Responsibilities |
|---|---|---|
| Yuvateja Sainadh | Applied AI Engineer, Systems Architect & Cloud Infrastructure Architect | CFIC architecture, API Gateway, inference orchestration, decision engine, Docker infrastructure, service integration and system validation |
| Pallavi | Cloud Engineer | Telugu ASR containerization, service deployment and integration |
| Varshu | Cloud Engineer | Hindi ASR containerization, service deployment and integration |
| Varun | MLOps Architect & ML Infrastructure Engineer | PellaV2 optimization, quantization, model packaging, benchmarking and deployment |
| David | ML Engineer | ML pipeline development, model integration, evaluation and inference validation |

Team responsibilities describe the assigned ownership areas. Git history and pull requests should be used to establish exact individual code contributions.

---

# 15. Development Workflow

All contributors should use feature branches and reviewed integration changes.

## 15.1 Update main

```powershell
git switch main
git pull origin main
```

## 15.2 Create a feature branch

```powershell
git switch -c feat/your-feature-name
```

## 15.3 Implement and test

Make the required changes and run the relevant unit and integration tests.

## 15.4 Commit reviewed files

```powershell
git add <files>

git commit -m "feat: describe your changes"
```

## 15.5 Push feature branch

```powershell
git push -u origin feat/your-feature-name
```

## 15.6 Development principles

1. Preserve existing API contracts.
2. Keep model services independently deployable.
3. Avoid unnecessary cross-service dependencies.
4. Add unit tests for new functionality.
5. Validate integration behavior.
6. Update documentation alongside architectural changes.
7. Review Docker configuration before merging.
8. Never commit secrets, credentials, private audio, or unapproved model binaries.
9. Do not reintroduce removed VMC or AASIST services.
10. Keep PellaV2 as the sole deepfake detection model.

---

# 16. Current Architecture and Limitations

| Component | Status |
|---|---|
| CFIC microservices architecture | Implemented |
| FastAPI API Gateway | Implemented |
| Cloud Inference Orchestrator | Implemented |
| Public Cloudflare Tunnel | Deployed and health-verified |
| PellaV2 K12 INT8 | Integrated |
| Exclusive PellaV2 spoof routing | Implemented and regression-tested |
| Open-Vakgyata LID | Integrated |
| English ASR | Integrated |
| Telugu IndicConformer ASR | Real model integrated and sample-tested |
| Hindi IndicConformer ASR | Real model integrated and sample-tested |
| Gemma RIAS | Integrated |
| Unified WebSocket streaming | Implemented |
| Five-second audio chunking | Implemented and tested |
| Partial audio-window handling | Implemented and tested |
| Authentication and session isolation | Integration-tested |
| Concurrent inference | Initial 3-request test passed |
| Sustained production load | Requires further verification |
| Real multilingual end-to-end accuracy | Requires dedicated evaluation |

## Important limitations

- The primary Android integration uses real-time WebSocket streaming.
- WebSocket audio processing uses PCM s16le at 16 kHz mono.
- Language routing depends on LID prediction quality.
- Unsupported languages are handled explicitly.
- Acoustic and conversational predictions are separate signals.
- Full production performance depends on host CPU, RAM, model initialization, and concurrency.
- A successful short concurrent test does not establish unlimited concurrency or production readiness.

---

# 17. Roadmap

- [x] Establish decoupled microservices architecture.
- [x] Implement API Gateway.
- [x] Implement Cloud Inference Orchestrator.
- [x] Integrate PellaV2 K12 INT8.
- [x] Make PellaV2 the exclusive deepfake detection model.
- [x] Remove VMC South.
- [x] Remove AASIST fallback.
- [x] Integrate language identification.
- [x] Integrate English ASR.
- [x] Integrate Telugu IndicConformer ASR.
- [x] Integrate Hindi IndicConformer ASR.
- [x] Integrate Gemma RIAS.
- [x] Implement real-time WebSocket audio streaming.
- [x] Implement five-second audio-window buffering.
- [x] Implement partial audio-window processing.
- [x] Implement concurrent WebSocket session handling.
- [x] Deploy public API through Cloudflare Tunnel.
- [x] Complete WebSocket regression tests.
- [x] Complete orchestrator regression tests.
- [x] Perform initial full-stack concurrent inference test.
- [ ] Validate real-world spoof-detection accuracy.
- [ ] Validate Telugu and Hindi end-to-end routing using verified recordings.
- [ ] Benchmark sustained multilingual inference.
- [ ] Verify concurrent REST and WebSocket workloads.
- [ ] Improve production observability and monitoring.
- [ ] Complete production load testing and hardening.

---

# 18. Project Identity

**CloudForge Intelligence Core (CFIC) × VoiceShield**

**Team:** Prompt Pirates  
**Organization:** SAI Labs  
**Event:** HackWithAditya 2026

CFIC provides the distributed intelligence, orchestration, and inference infrastructure behind VoiceShield.

By combining acoustic authenticity detection with multilingual conversational risk assessment, VoiceShield aims to make voice interactions safer, more transparent, and more resistant to AI-powered impersonation and fraud.

<p align="center">
  <strong>Prompt Pirates</strong><br/>
  Building Intelligence. Securing Voices.
</p>
