"""Readable structured logs for every service boundary and pipeline stage."""
from __future__ import annotations

import contextvars
import json
import logging
import os
import re
import sys
from contextlib import contextmanager
from datetime import datetime, timezone
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Iterator

_context: contextvars.ContextVar[dict[str, object]] = contextvars.ContextVar(
    "ivan_log_context", default={}
)
_SENSITIVE_KEYS = {
    "text", "content", "payload", "body", "prompt", "transcript", "token",
    "secret", "password", "api_key", "file_id", "question", "answer",
    "message", "caption", "raw", "response_text", "query", "history",
    "evidence", "context", "input", "output", "data", "result",
    "authorization", "headers",
}
_MESSAGE_REDACTIONS = (
    (re.compile(r"(?i)(/bot)[^/\s\"'<>]+"), r"\1[REDACTED]"),
    (re.compile(r"(?i)(\bBearer\s+)\S+"), r"\1[REDACTED]"),
    (re.compile(r"(?i)([?&](?:secret|token|api[_-]?key|password|signature|policy|key-pair-id|expires|x-amz-[^=]+)=)[^&\s\"'<>]+"), r"\1[REDACTED]"),
    (re.compile(r"(?i)(https?://)[^/@\s]+:[^/@\s]+@"), r"\1[REDACTED]@"),
)


def _redact_message(message: object) -> str:
    text = str(message).replace("\r", " ").replace("\n", " ")
    for pattern, replacement in _MESSAGE_REDACTIONS:
        text = pattern.sub(replacement, text)
    for name in (
        "BALE_TOKEN", "BALE_WEBHOOK_SECRET", "OPENAI_API_KEY", "HF_TOKEN",
        "MINIO_SECRET_KEY", "POSTGRES_PASSWORD", "PROXY_PASS",
    ):
        secret = os.getenv(name, "")
        if secret:
            text = text.replace(secret, "[REDACTED]")
    return text[:1000]


def _safe_field(key: str, value: object) -> object:
    normalized = key.lower()
    if normalized in _SENSITIVE_KEYS or normalized.endswith((
        "_text", "_content", "_payload", "_body", "_prompt", "_transcript",
        "_token", "_secret", "_password", "_api_key", "_file_id", "_query",
        "_history", "_evidence", "_context", "_input", "_output", "_data",
        "_result", "_response", "_headers", "_authorization",
    )):
        return "[omitted]"
    if key == "error":
        from .security import safe_error
        return safe_error(value if isinstance(value, BaseException) else str(value))[:500]
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, (list, tuple, set)):
        return [_safe_field("item", item) for item in list(value)[:20]]
    if isinstance(value, dict):
        return {str(k): _safe_field(str(k), v) for k, v in list(value.items())[:30]}
    return str(value).replace("\r", " ").replace("\n", " ")[:500]


class _JsonEventFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        row = {
            "ts": datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z"),
            "level": record.levelname,
            "service": os.getenv("LOG_SERVICE", "app"),
            "logger": record.name,
            "event": _redact_message(getattr(record, "ivan_event", record.getMessage())),
        }
        fields = getattr(record, "ivan_fields", {})
        if fields:
            row.update(fields)
        return json.dumps(row, ensure_ascii=False, separators=(",", ":"), default=str)


def _stream_handler() -> logging.Handler:
    handler = logging.StreamHandler(sys.stdout)
    handler._ivan_json_handler = True  # type: ignore[attr-defined]
    return handler


def _file_handler(service: str) -> logging.Handler | None:
    """Rotating JSON-lines file on the host, so logs survive container restarts."""
    directory = os.getenv("LOG_DIR", "").strip()
    if not directory or directory.lower() in {"off", "none", "0"}:
        return None
    try:
        max_bytes = max(1, int(os.getenv("LOG_MAX_MB", "20"))) * 1024 * 1024
        backups = max(1, int(os.getenv("LOG_BACKUP_COUNT", "10")))
        path = Path(directory)
        path.mkdir(parents=True, exist_ok=True)
        handler = RotatingFileHandler(
            path / f"{service}.log", maxBytes=max_bytes, backupCount=backups, encoding="utf-8",
        )
    except (OSError, ValueError):
        return None  # stdout stays: an unwritable log dir must never break startup
    handler._ivan_json_handler = True  # type: ignore[attr-defined]
    handler._ivan_file_handler = True  # type: ignore[attr-defined]
    return handler


def configure_logging(service: str | None = None) -> None:
    if service:
        os.environ.setdefault("LOG_SERVICE", service)
    raw_level = os.getenv("LOG_LEVEL", "INFO").upper()
    level = getattr(logging, raw_level, logging.INFO)
    root = logging.getLogger()
    root.setLevel(level)
    handlers = [h for h in root.handlers if getattr(h, "_ivan_json_handler", False)]
    if not handlers:
        handlers = [_stream_handler()]
    if not any(getattr(h, "_ivan_file_handler", False) for h in handlers):
        file_handler = _file_handler(service or os.getenv("LOG_SERVICE", "app"))
        if file_handler is not None:
            handlers.append(file_handler)
    for handler in handlers:
        handler.setLevel(level)
        handler.setFormatter(_JsonEventFormatter())
        if handler not in root.handlers:
            root.addHandler(handler)
    # Uvicorn's default access line can include the webhook query string, which
    # contains the shared secret. Application ingress events are logged below.
    access = logging.getLogger("uvicorn.access")
    access.disabled = True
    # httpx logs the full URL at INFO. Bale embeds its bot token in that path,
    # and model download URLs can contain temporary signed query parameters.
    # The app's own adapters log safe request metadata and status instead.
    for name in ("httpx", "httpcore", "httpx2", "httpcore2"):
        logging.getLogger(name).setLevel(max(level, logging.WARNING))


def log_event(logger: logging.Logger, event: str, *, level: int = logging.INFO,
              **fields: object) -> None:
    merged = dict(_context.get())
    merged.update(fields)
    safe = {key: _safe_field(key, value) for key, value in merged.items()}
    logger.log(level, event, extra={"ivan_event": event, "ivan_fields": safe})


@contextmanager
def bind_log_context(**fields: object) -> Iterator[None]:
    merged = dict(_context.get())
    merged.update({key: _safe_field(key, value) for key, value in fields.items()})
    token = _context.set(merged)
    try:
        yield
    finally:
        _context.reset(token)
