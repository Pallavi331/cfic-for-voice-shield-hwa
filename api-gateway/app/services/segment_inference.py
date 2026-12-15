"""Shared segment-wise deepfake inference processor."""

from typing import Any, Dict, List

from app.services.audio_window_buffer import AudioWindow
from app.services.deepfake_report import build_deepfake_report
from app.services.deepfake_service import deepfake_service


async def run_segmented_deepfake_inference(
    windows: List[AudioWindow],
    request_id: str,
    audio_metadata: Dict[str, Any],
) -> Dict[str, Any]:
    """Run PellaV2 inference sequentially over 5-second audio windows and build the canonical report."""
    segment_results: List[Dict[str, Any]] = []
    failed_segments: List[Dict[str, Any]] = []

    for w in windows:
        try:
            res = await deepfake_service.detect(
                audio=w.wav_bytes,
                filename=f"segment_{w.window_index}.wav",
                content_type="audio/wav",
                request_id=f"{request_id}-seg-{w.window_index}",
            )
            res_dict = res.model_dump() if hasattr(res, "model_dump") else dict(res)
            raw_label = str(res_dict.get("label") or res_dict.get("prediction") or "INCONCLUSIVE").upper()
            raw_conf = float(res_dict.get("confidence", 0.0))
            is_deepfake = bool(res_dict.get("is_deepfake", raw_label in {"FAKE", "SPOOF", "SPOOFED"}))
            segment_results.append({
                "window_index": w.window_index,
                "start": w.start_seconds,
                "end": w.end_seconds,
                "valid_duration": w.valid_duration_seconds,
                "is_partial": w.is_partial,
                "result": raw_label,
                "confidence": raw_conf,
                "is_deepfake": is_deepfake,
            })
        except Exception:
            failed_segments.append({
                "window_index": w.window_index,
                "start": w.start_seconds,
                "end": w.end_seconds,
                "error_code": "INFERENCE_ERROR",
            })

    return build_deepfake_report(
        segment_results=segment_results,
        audio_metadata=audio_metadata,
        failed_segments=failed_segments,
    )
