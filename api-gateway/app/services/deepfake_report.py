"""Canonical segment-wise deepfake detection report builder."""

from typing import Any, Dict, List, Optional


def build_deepfake_report(
    segment_results: List[Dict[str, Any]],
    audio_metadata: Dict[str, Any],
    failed_segments: Optional[List[Dict[str, Any]]] = None,
    conflicts: Optional[List[str]] = None,
) -> Dict[str, Any]:
    """Build the canonical deepfake detection report with final_verdict, audio_analysis, segments, and summary."""
    failed_list = failed_segments or []
    ordered_segments = sorted(segment_results, key=lambda s: int(s.get("window_index", 0)))

    if not ordered_segments:
        label = "INCONCLUSIVE"
        confidence = 0.0
        any_fake = False
        risk_level = "MEDIUM"
    else:
        any_fake = any(bool(s.get("is_deepfake", False)) for s in ordered_segments)
        if any_fake:
            fake_confs = [float(s.get("confidence", 0.0)) for s in ordered_segments if s.get("is_deepfake")]
            label = "FAKE"
            confidence = round(max(fake_confs), 4)
            risk_level = "HIGH"
        else:
            non_fake_labels = [str(s.get("result", "")).upper() for s in ordered_segments]
            label = "GENUINE" if non_fake_labels and all(lbl == "GENUINE" for lbl in non_fake_labels) else "INCONCLUSIVE"
            confs = [float(s.get("confidence", 0.0)) for s in ordered_segments]
            confidence = round(max(confs) if confs else 0.0, 4)
            risk_level = "LOW" if label == "GENUINE" else "MEDIUM"

    segments: List[Dict[str, Any]] = []
    for s in ordered_segments:
        dur = float(s.get("valid_duration", 0.0))
        seg_item: Dict[str, Any] = {
            "segment_id": int(s.get("window_index", 0)) + 1,
            "window_index": int(s.get("window_index", 0)),
            "start_time": float(s.get("start", 0.0)),
            "end_time": float(s.get("end", 0.0)),
            "duration": dur,
            "is_partial": bool(s.get("is_partial", False)),
            "label": str(s.get("result", "INCONCLUSIVE")).upper(),
            "result": str(s.get("result", "INCONCLUSIVE")).upper(),
            "confidence": float(s.get("confidence", 0.0)),
            "is_deepfake": bool(s.get("is_deepfake", False)),
            "status": "COMPLETED",
        }
        if s.get("conflict"):
            seg_item["conflict"] = True
        segments.append(seg_item)

    for fw in failed_list:
        start_t = float(fw.get("start", 0.0))
        end_t = float(fw.get("end", 0.0))
        segments.append({
            "segment_id": int(fw.get("window_index", 0)) + 1,
            "window_index": int(fw.get("window_index", 0)),
            "start_time": start_t,
            "end_time": end_t,
            "duration": round(max(0.0, end_t - start_t), 4),
            "label": "FAILED",
            "confidence": None,
            "is_deepfake": None,
            "status": "FAILED",
            "error_code": str(fw.get("error_code", "INFERENCE_ERROR")),
        })

    segments.sort(key=lambda item: (item["start_time"], item["segment_id"]))

    fake_count = sum(1 for s in ordered_segments if s.get("is_deepfake"))
    genuine_count = sum(
        1 for s in ordered_segments
        if not s.get("is_deepfake") and str(s.get("result", "")).upper() == "GENUINE"
    )
    total_duration = float(
        audio_metadata.get("total_duration_seconds")
        or max((s["end_time"] for s in segments), default=0.0)
    )

    data: Dict[str, Any] = {
        "label": label,
        "confidence": confidence,
        "is_deepfake": any_fake,
        "final_verdict": {
            "label": label,
            "confidence": confidence,
            "is_deepfake": any_fake,
            "risk_level": risk_level,
        },
        "audio_analysis": {
            "total_duration_seconds": total_duration,
            "total_segments": len(segments),
            "processed_segments": len(ordered_segments),
            "failed_segments": len(failed_list),
            "window_duration_seconds": float(audio_metadata.get("window_duration_seconds", 5.0)),
            "sample_rate": int(audio_metadata.get("sample_rate", 16000)),
            "channels": int(audio_metadata.get("channels", 1)),
            "audio_format": str(audio_metadata.get("audio_format", "pcm_s16le")),
        },
        "segments": segments,
        "summary": {
            "total_segments": len(segments),
            "processed_segments": len(ordered_segments),
            "fake_segments": fake_count,
            "genuine_segments": genuine_count,
            "failed_segments": len(failed_list),
        },
        "windows_processed": len(ordered_segments),
        "failed_windows": len(failed_list),
    }
    if conflicts:
        data["conflicts"] = conflicts
    return data
