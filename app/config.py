"""Environment-driven configuration. No secrets are stored in source."""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path


def _int(name: str, default: int) -> int:
    return int(os.getenv(name, str(default)))


def _float(name: str, default: float) -> float:
    return float(os.getenv(name, str(default)))


def _bool(name: str, default: bool) -> bool:
    return os.getenv(name, str(default)).lower() in {"1", "true", "yes", "on"}


def _configured(value: str) -> bool:
    return bool(value) and not value.upper().startswith(("YOUR_", "CHANGE_"))


@dataclass(frozen=True)
class Settings:
    # Core
    database_url: str = field(default_factory=lambda: os.environ["DATABASE_URL"])
    redis_url: str = field(default_factory=lambda: os.getenv("REDIS_URL", "redis://localhost:6379/0"))
    environment: str = field(default_factory=lambda: os.getenv("ENVIRONMENT", "dev"))

    # Messaging. Base URL is set by BALE_API_BASE; no endpoint is hardcoded here.
    messaging_adapter: str = field(default_factory=lambda: os.getenv("MESSAGING_ADAPTER", "bale"))
    bale_token: str = field(default_factory=lambda: os.getenv("BALE_TOKEN", ""))
    bale_api_base: str = field(default_factory=lambda: os.getenv("BALE_API_BASE", ""))
    bale_poll_interval: float = field(default_factory=lambda: _float("BALE_POLL_INTERVAL", 1.0))
    bale_webhook_secret: str = field(default_factory=lambda: os.getenv("BALE_WEBHOOK_SECRET", ""))
    admin_user_ids: frozenset[str] = field(default_factory=lambda: frozenset(
        value.strip() for value in os.getenv("ADMIN_USER_IDS", "").split(",") if value.strip()
    ))
    # Manager web panel (/admin): password hash and session signing secret.
    admin_password_hash: str = field(default_factory=lambda: os.getenv("ADMIN_PASSWORD_HASH", ""))
    admin_session_secret: str = field(default_factory=lambda: os.getenv("ADMIN_SESSION_SECRET", ""))
    admin_session_ttl_sec: int = field(default_factory=lambda: _int("ADMIN_SESSION_TTL_SEC", 43200))
    log_level: str = field(default_factory=lambda: os.getenv("LOG_LEVEL", "INFO").upper())

    # Storage
    storage_backend: str = field(default_factory=lambda: os.getenv("STORAGE_BACKEND", "local"))
    local_audio_dir: Path = field(default_factory=lambda: Path(os.getenv("LOCAL_AUDIO_DIR", "./var/audio")))
    minio_endpoint: str = field(default_factory=lambda: os.getenv("MINIO_ENDPOINT", "localhost:9000"))
    minio_access_key: str = field(default_factory=lambda: os.getenv("MINIO_ACCESS_KEY", ""))
    minio_secret_key: str = field(default_factory=lambda: os.getenv("MINIO_SECRET_KEY", ""))
    minio_bucket: str = field(default_factory=lambda: os.getenv("MINIO_BUCKET", "ivan-audio"))
    minio_secure: bool = field(default_factory=lambda: _bool("MINIO_SECURE", False))
    # Bale's getFile is documented at 20 MB, so a higher local limit is unreachable.
    max_audio_mb: int = field(default_factory=lambda: _int("MAX_AUDIO_MB", 20))

    # Speech to text
    stt_backend: str = field(default_factory=lambda: os.getenv("STT_BACKEND", "faster-whisper"))
    stt_model: str = field(default_factory=lambda: os.getenv("STT_MODEL", "large-v3"))
    stt_device: str = field(default_factory=lambda: os.getenv("STT_DEVICE", "cpu"))
    stt_compute_type: str = field(default_factory=lambda: os.getenv("STT_COMPUTE_TYPE", "int8"))
    stt_concurrency: int = field(default_factory=lambda: _int("STT_CONCURRENCY", 1))

    # Chat model: the already-running Gemma 4 on the rented GPU box.
    openai_base_url: str = field(default_factory=lambda: os.getenv("OPENAI_BASE_URL", ""))
    openai_api_key: str = field(default_factory=lambda: os.getenv("OPENAI_API_KEY", ""))
    openai_model: str = field(default_factory=lambda: os.getenv("OPENAI_MODEL", ""))
    # Embeddings stay local and are independent of the chat model.
    embedding_model: str = field(default_factory=lambda: os.getenv("EMBEDDING_MODEL", "BAAI/bge-m3"))
    embedding_dim: int = field(default_factory=lambda: _int("EMBEDDING_DIM", 1024))
    llm_timeout_sec: int = field(default_factory=lambda: _int("LLM_TIMEOUT_SEC", 300))
    llm_concurrency: int = field(default_factory=lambda: _int("LLM_CONCURRENCY", 1))

    # Retrieval / dialogue
    rag_top_k: int = field(default_factory=lambda: _int("RAG_TOP_K", 8))
    rag_min_score: float = field(default_factory=lambda: _float("RAG_MIN_SCORE", 0.25))
    max_clarifications: int = field(default_factory=lambda: _int("MAX_CLARIFICATIONS", 2))
    max_history_turns: int = field(default_factory=lambda: _int("MAX_HISTORY_TURNS", 8))

    # Training / datasets
    dataset_dir: Path = field(default_factory=lambda: Path(os.getenv("DATASET_DIR", "./var/datasets")))

    def require_for_startup(self) -> list[str]:
        """Return missing required settings; startup logs them instead of crashing mid-request."""
        missing = []
        for name, value in (
            ("OPENAI_BASE_URL", self.openai_base_url),
            ("OPENAI_MODEL", self.openai_model),
            ("OPENAI_API_KEY", self.openai_api_key),
        ):
            if not _configured(value):
                missing.append(name)
        if self.messaging_adapter == "bale" and not _configured(self.bale_token):
            missing.append("BALE_TOKEN (ingress only; API/health still start)")
        if self.messaging_adapter == "bale" and not _configured(self.bale_api_base):
            missing.append("BALE_API_BASE (see README.md)")
        # Approvals are the only path into searchable knowledge, so this is required.
        # The /admin web credentials stay optional: the bot panel works without them.
        if not self.admin_user_ids:
            missing.append("ADMIN_USER_IDS (nobody could approve knowledge)")
        return missing
