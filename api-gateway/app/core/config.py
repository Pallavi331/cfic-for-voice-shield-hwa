"""Configuration settings for CFIC API Gateway."""

from pydantic import model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

_PLACEHOLDER_API_KEYS = frozenset({
    "replace-me-for-local-testing",
    "changeme",
    "change-me",
    "default",
    "secret",
})


class Settings(BaseSettings):
    app_name: str = "CFIC-VoiceShield-API-Gateway"
    environment: str = "development"
    api_key: str = ""

    @model_validator(mode="after")
    def _validate_api_key_for_environment(self) -> "Settings":
        env = self.environment.strip().lower()
        if env not in {"development", "dev", "test", "testing", "local"}:
            key = self.api_key.strip()
            if not key or key.lower() in _PLACEHOLDER_API_KEYS:
                raise ValueError(
                    "CFIC_API_KEY must be explicitly configured with a non-placeholder value "
                    f"when environment={self.environment!r}."
                )
        return self
    rate_limit_requests: int = 30
    rate_limit_window_seconds: int = 60
    max_audio_bytes: int = 25 * 1024 * 1024  # 25 MiB upload limit
    max_audio_duration_seconds: float = 120.0  # 2 minutes max audio duration
    rate_limit_max_tracked_clients: int = 10000

    # Queueing & Concurrency Limits
    max_concurrent_inferences: int = 10
    max_queue_capacity: int = 20
    queue_timeout_seconds: float = 10.0

    # Cloud Inference Subsystem URL (internal orchestration)
    cloud_inference_url: str = "http://cloud-inference-orchestrator:8200"
    cloud_inference_timeout: float = 60.0
    use_cloud_inference: bool = True
    allow_legacy_fallback: bool = False

    # Downstream service URLs
    pella_base_url: str = "http://localhost:8101"
    transcription_base_url: str = "http://localhost:8102"
    rias_service_url: str = "http://model-rias-gemma:8331"
    rias_timeout_seconds: float = 30.0
    request_timeout_seconds: float = 60.0

    # External fast APIs (Groq / OpenAI-compatible) for low-latency ASR & RIAS
    groq_api_key: str = ""
    asr_api_model: str = "whisper-large-v3-turbo"
    llm_api_key: str = ""
    llm_base_url: str = "https://api.groq.com/openai/v1"
    llm_model: str = "llama-3.1-8b-instant"
    llm_timeout_seconds: float = 10.0

    # WebSocket Streaming Settings
    ws_max_audio_duration_seconds: float = 300.0
    ws_max_buffer_bytes: int = 10 * 1024 * 1024  # 10 MiB per session buffer
    ws_queue_maxsize: int = 16
    ws_idle_timeout_seconds: float = 60.0
    ws_processing_timeout_seconds: float = 90.0
    ws_max_concurrent_sessions: int = 50
    ws_default_window_duration_seconds: float = 5.0

    # Firebase Authentication & RBAC Settings
    firebase_project_id: str = ""
    firebase_credentials_path: str = ""
    firebase_credentials_json: str = ""
    firebase_check_revoked: bool = True
    ws_ticket_ttl_seconds: int = 60

    # PostgreSQL Persistence & Connection Pooling
    database_url: str = "postgresql+asyncpg://cfic_user:CHANGE_ME@localhost:5432/cfic_voiceshield"
    db_pool_size: int = 10
    db_max_overflow: int = 20
    db_pool_timeout: int = 30
    db_pool_recycle: int = 1800

    model_config = SettingsConfigDict(
        env_prefix="CFIC_",
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )


settings = Settings()
