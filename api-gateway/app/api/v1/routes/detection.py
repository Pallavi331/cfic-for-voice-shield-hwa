"""Deepfake detection route (POST /api/v1/detect)."""

from fastapi import APIRouter, Depends, File, Request, UploadFile
from app.api.routes.analyze import get_request_id, verify_api_key_and_rate_limit
from app.core.concurrency import concurrency_manager
from app.core.errors import CFICException, ErrorResponse
from app.schemas.v1_endpoints import DeepfakeDetectionResponse
from app.services.audio_decoder import AudioDecodeError, audio_decoder
from app.services.audio_service import audio_service
from app.services.deepfake_report import build_deepfake_report
from app.services.deepfake_service import deepfake_service

router = APIRouter()


@router.post(
    "/detect",
    response_model=DeepfakeDetectionResponse,
    tags=["Deepfake Detection"],
    summary="Detect synthetic or deepfake audio using PellaV2",
    description=(
        "Performs audio deepfake detection only using the PellaV2 inference service. "
        "Does not execute conversational risk assessment or the combined orchestrator."
    ),
    responses={
        400: {"model": ErrorResponse, "description": "Missing, empty, or corrupted audio payload"},
        401: {"model": ErrorResponse, "description": "Missing or invalid API key"},
        413: {"model": ErrorResponse, "description": "Audio payload too large"},
        415: {"model": ErrorResponse, "description": "Unsupported audio format"},
        429: {"model": ErrorResponse, "description": "Rate limit exceeded"},
        503: {"model": ErrorResponse, "description": "PellaV2 model service unavailable"},
        504: {"model": ErrorResponse, "description": "PellaV2 inference timeout"},
    },
)
async def detect_deepfake(
    request: Request,
    file: UploadFile = File(..., description="Audio file payload (WAV/MP3/FLAC/OGG)"),
    _: None = Depends(verify_api_key_and_rate_limit),
) -> DeepfakeDetectionResponse:
    """Validate audio and run PellaV2 deepfake detection only."""
    req_id = get_request_id(request)
    content = await file.read()
    filename = file.filename or "audio.wav"
    content_type = file.content_type or "audio/wav"

    audio_service.validate_audio_payload(
        content=content,
        filename=filename,
        content_type=content_type,
    )

    try:
        canonical = audio_decoder.decode_to_canonical(content)
        canonical_wav = canonical.wav_bytes
    except AudioDecodeError as exc:
        raise CFICException(status_code=exc.status_code, error_code=exc.code, detail=exc.message)

    async with concurrency_manager.acquire_slot():
        result = await deepfake_service.detect(
            audio=canonical_wav,
            filename="audio.wav",
            content_type="audio/wav",
            request_id=req_id,
        )

    duration_s = float(getattr(canonical, "duration_seconds", 0.0) or 0.0)
    result_dict = result.model_dump() if hasattr(result, "model_dump") else dict(result)
    raw_label = str(result_dict.get("label") or result_dict.get("prediction") or "INCONCLUSIVE").upper()
    raw_conf = float(result_dict.get("confidence", 0.0))
    is_deepfake = bool(result_dict.get("is_deepfake", raw_label in {"FAKE", "SPOOF", "SPOOFED"}))

    canonical_report = build_deepfake_report(
        segment_results=[
            {
                "window_index": 0,
                "start": 0.0,
                "end": duration_s,
                "valid_duration": duration_s,
                "is_partial": False,
                "result": raw_label,
                "confidence": raw_conf,
                "is_deepfake": is_deepfake,
            }
        ],
        audio_metadata={
            "total_duration_seconds": duration_s,
            "window_duration_seconds": duration_s,
            "sample_rate": 16000,
            "channels": 1,
            "audio_format": "pcm_s16le",
        },
    )
    if isinstance(result, dict):
        canonical_report.update({k: v for k, v in result.items() if k not in canonical_report})

    return DeepfakeDetectionResponse(
        success=True,
        task="deepfake_detection",
        result=canonical_report,
    )
