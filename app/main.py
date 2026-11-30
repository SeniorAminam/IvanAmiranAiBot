"""IVAN KNOWLEDGE HTTP service: health checks and Bale ingress."""
from __future__ import annotations

import json
import hmac
import logging
import uuid
from contextlib import asynccontextmanager
from time import perf_counter

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse
from sqlalchemy import text

from .admin.routes import router as admin_router
from .bot.handlers import handle_message
from .config import Settings
from .db import get_engine, get_session_factory, init_schema
from .messaging.registry import get_messenger
from .observability import bind_log_context, configure_logging, log_event
from .worker.queue import get_redis
from .security import safe_error

MAX_WEBHOOK_BYTES = 1_048_576
configure_logging("api")
logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(_: FastAPI):
    init_schema()
    yield


app = FastAPI(
    title="IVAN KNOWLEDGE", lifespan=lifespan,
    docs_url=None, redoc_url=None, openapi_url=None,
)
# Manager panel: server-rendered HTML with a signed-cookie login.
app.include_router(admin_router)


@app.exception_handler(HTTPException)
async def _http_error(request: Request, exc: HTTPException):
    log_event(logger, "http.request.rejected", level=logging.WARNING if exc.status_code >= 500 else logging.INFO,
              method=request.method, path=request.url.path, status=exc.status_code,
              reason=safe_error(str(exc.detail)))
    return JSONResponse(status_code=exc.status_code, content={"detail": exc.detail})


@app.get("/health")
def health() -> JSONResponse:
    settings = Settings()
    checks: dict[str, str] = {}
    try:
        with get_engine().connect() as conn:
            conn.execute(text("SELECT 1"))
        checks["postgres"] = "ok"
    except Exception as exc:
        checks["postgres"] = "error"
        log_event(logger, "health.dependency.failed", level=logging.ERROR,
                  dependency="postgres", error=safe_error(exc))
    try:
        get_redis().ping()
        checks["redis"] = "ok"
    except Exception as exc:
        checks["redis"] = "error"
        log_event(logger, "health.dependency.failed", level=logging.ERROR,
                  dependency="redis", error=safe_error(exc))
    missing = settings.require_for_startup()
    checks["config"] = "ok" if not missing else "missing: " + ", ".join(missing)
    degraded = any(v != "ok" for v in checks.values())
    if degraded:
        log_event(logger, "health.degraded", level=logging.WARNING, checks=checks)
    return JSONResponse(status_code=200 if not degraded else 503, content=checks)


@app.post("/webhook/bale")
async def bale_webhook(request: Request) -> dict:
    started = perf_counter()
    request_id = uuid.uuid4().hex[:12]
    settings = Settings()
    if not settings.bale_webhook_secret:
        log_event(logger, "webhook.rejected", level=logging.ERROR, request_id=request_id,
                  reason="secret_not_configured")
        raise HTTPException(status_code=503, detail="webhook authentication is not configured")
    supplied_secret = request.query_params.get("secret", "")
    if not hmac.compare_digest(supplied_secret, settings.bale_webhook_secret):
        log_event(logger, "webhook.rejected", level=logging.WARNING, request_id=request_id,
                  reason="invalid_secret")
        raise HTTPException(status_code=403, detail="invalid webhook secret")

    declared_size = request.headers.get("content-length")
    if declared_size:
        try:
            if int(declared_size) > MAX_WEBHOOK_BYTES:
                log_event(logger, "webhook.rejected", level=logging.WARNING, request_id=request_id,
                          reason="body_too_large", declared_bytes=int(declared_size))
                raise HTTPException(status_code=413, detail="webhook body too large")
        except ValueError:
            raise HTTPException(status_code=400, detail="invalid content length") from None
    try:
        body = bytearray()
        async for chunk in request.stream():
            body.extend(chunk)
            if len(body) > MAX_WEBHOOK_BYTES:
                log_event(logger, "webhook.rejected", level=logging.WARNING, request_id=request_id,
                          reason="body_too_large", received_bytes=len(body))
                raise HTTPException(status_code=413, detail="webhook body too large")
        update = json.loads(body.decode("utf-8"))
        if not isinstance(update, dict):
            raise HTTPException(status_code=400, detail="webhook update must be an object")
    except HTTPException:
        raise
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        log_event(logger, "webhook.rejected", level=logging.WARNING, request_id=request_id,
                  reason="invalid_json", error=safe_error(exc))
        raise HTTPException(status_code=400, detail="invalid webhook JSON") from exc
    try:
        messenger = get_messenger(settings)
        message = messenger.parse_update(update)
        if message is None:
            log_event(logger, "webhook.update.ignored", request_id=request_id,
                      update_id=update.get("update_id"), body_bytes=len(body))
            return {"ok": True, "ignored": True}
        with bind_log_context(request_id=request_id, update_id=update.get("update_id"),
                              user_id=message.sender_id, message_id=message.message_id):
            log_event(logger, "webhook.update.received", kind=message.kind.value,
                      body_bytes=len(body), text_chars=len(message.text or message.caption or ""))
            db = get_session_factory()()
            try:
                handle_message(db, message, messenger)
            finally:
                db.close()
            log_event(logger, "webhook.update.processed", duration_ms=round((perf_counter() - started) * 1000, 1))
        return {"ok": True}
    except Exception as exc:
        log_event(logger, "webhook.update.failed", level=logging.ERROR,
                  request_id=request_id, duration_ms=round((perf_counter() - started) * 1000, 1),
                  error=safe_error(exc))
        raise HTTPException(status_code=500, detail="update processing failed") from exc
