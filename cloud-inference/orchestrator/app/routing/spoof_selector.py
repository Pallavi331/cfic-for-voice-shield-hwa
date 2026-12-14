"""Spoof model selector routing all deepfake detection exclusively to PellaV2."""

from app.core.config import settings


class SpoofModelSelector:
    """Routes all acoustic spoof detection requests exclusively to PellaV2 K12 INT8."""

    def select_spoof_endpoint(self, language_code: str = "") -> tuple[str, str]:
        """Return (pellav2_service_url, 'pellav2-k12-int8')."""
        url = (settings.pellav2_service_url or "").strip()
        if not url:
            raise ValueError("INFERENCE_PELLAV2_SERVICE_URL is not configured.")
        return url, "pellav2-k12-int8"


spoof_selector = SpoofModelSelector()
