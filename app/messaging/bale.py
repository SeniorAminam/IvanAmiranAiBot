"""Bale Bot API adapter — endpoints and fields from https://docs.bale.ai (2026-11-26).

No Telegram SDK is used. Facts encoded here:
  * base: https://tapi.bale.ai/bot<token>/<METHOD>, token in URL path
  * getUpdates(offset, limit, timeout); offset = last update_id + 1 acknowledges
  * Voice has ONLY file_id/file_unique_id (no duration/size/mime)
  * Audio has file_name + mime_type + file_size; Document similar
  * getFile -> file_path -> https://tapi.bale.ai/file/bot<token>/<file_path> (<=20 MB)
  * sendMessage text <= 4096 chars; reply and inline keyboards supported
  * callback_query updates are acknowledged with answerCallbackQuery
  * setWebhook exists but only ports 443/88; polling is the default here
"""
from __future__ import annotations

import json
import logging
from pathlib import Path
from time import perf_counter

import httpx

from ..config import Settings
from ..observability import log_event
from ..security import redact_pii, safe_error
from .base import IncomingMessage, MessageKind, MessagingPort

MAX_DOWNLOAD_BYTES = 20 * 1024 * 1024   # documented getFile limit
MAX_TEXT_CHARS = 4096                   # documented sendMessage limit
logger = logging.getLogger(__name__)


class BaleAPIError(RuntimeError):
    pass


class BaleMessenger(MessagingPort):
    def __init__(self, settings: Settings | None = None):
        settings = settings or Settings()
        self.settings = settings
        if not settings.bale_token:
            raise BaleAPIError("BALE_TOKEN is required")
        self.base = (settings.bale_api_base or "https://tapi.bale.ai").rstrip("/")
        self._offset: int | None = None
        self._client = httpx.Client(timeout=max(30, int(settings.bale_poll_interval) + 20))

    def _url(self, method: str) -> str:
        return f"{self.base}/bot{self.settings.bale_token}/{method}"

    def _post(self, method: str, payload: dict) -> dict:
        started = perf_counter()
        level = logging.DEBUG if method == "getUpdates" else logging.INFO
        metrics: dict[str, object] = {"api_method": method}
        if method == "getUpdates":
            metrics.update({"offset": payload.get("offset"), "limit": payload.get("limit"),
                            "long_poll_seconds": payload.get("timeout")})
        elif method == "sendMessage":
            markup = payload.get("reply_markup") or {}
            # What the expert/manager actually sees in the bot, redacted and clipped.
            preview = redact_pii(str(payload.get("text", ""))).replace("\n", " ")[:200]
            metrics.update({"chat_id": payload.get("chat_id"),
                            "message_chars": len(str(payload.get("text", ""))),
                            "preview": preview,
                            "reply_buttons": sum(len(row) for row in markup.get("keyboard", [])),
                            "inline_buttons": sum(len(row) for row in markup.get("inline_keyboard", []))})
        elif method == "getFile":
            metrics["file_id_present"] = bool(payload.get("file_id"))
        log_event(logger, "bale.api.request", level=level, **metrics)
        try:
            response = self._client.post(self._url(method), json=payload)
            response.raise_for_status()
            data = response.json()
            if data.get("ok") is False:
                raise BaleAPIError(f"{method}: {data.get('description', 'Bale returned ok=false')}")
            result = data.get("result", data)
            completed = {**metrics, "http_status": response.status_code,
                         "response_bytes": len(response.content),
                         "duration_ms": round((perf_counter() - started) * 1000, 1)}
            if method == "getUpdates":
                completed["update_count"] = len(result) if isinstance(result, list) else 0
            log_event(logger, "bale.api.response", level=level, **completed)
            return result
        except Exception as exc:
            http_status = None
            error_detail = safe_error(exc)
            if isinstance(exc, httpx.HTTPStatusError):
                http_status = exc.response.status_code
                try:
                    description = exc.response.json().get("description")
                    if description:
                        error_detail = safe_error(str(description))
                except (ValueError, AttributeError):
                    pass
            callback_ack = method == "answerCallbackQuery"
            log_event(logger, "bale.callback.ack_failed" if callback_ack else "bale.api.failed",
                      level=logging.WARNING if callback_ack else logging.ERROR,
                      **metrics, http_status=http_status,
                      duration_ms=round((perf_counter() - started) * 1000, 1),
                      error=error_detail)
            # Callback acknowledgement only dismisses Bale's client spinner.
            # An expired callback must never stop the underlying bot action.
            if callback_ack:
                return {}
            raise

    def get_updates(self, offset: int | None = None, timeout_sec: int = 10) -> list[dict]:
        params: dict = {"limit": 100, "timeout": timeout_sec}
        if offset is not None:
            params["offset"] = offset
        elif self._offset is not None:
            params["offset"] = self._offset
        return self._post("getUpdates", params)

    def confirm_update(self, update_id: int) -> None:
        # Bale acknowledges earlier updates when a higher offset is sent.
        self._offset = update_id + 1

    def parse_update(self, update: dict) -> IncomingMessage | None:
        callback = update.get("callback_query")
        if callback:
            sender = callback.get("from") or {}
            return IncomingMessage(
                message_id=str((callback.get("message") or {}).get("message_id", "")),
                sender_id=str(sender.get("id", "")),
                sender_name=sender.get("first_name"),
                kind=MessageKind.callback,
                callback_data=callback.get("data"),
                callback_id=str(callback.get("id", "")),
                raw=update,
            )
        message = update.get("message")
        if not message:
            return None
        sender = message.get("from") or {}
        base = dict(
            message_id=str(message.get("message_id", "")),
            sender_id=str(sender.get("id", "")),
            sender_name=sender.get("first_name"),
            caption=message.get("caption", "") or "",
            raw=update,
        )
        if message.get("text"):
            return IncomingMessage(**base, kind=MessageKind.text, text=message["text"])
        if message.get("voice"):
            voice = message["voice"]  # no duration/size/mime in the documented Voice object
            return IncomingMessage(**base, kind=MessageKind.voice, file_id=voice.get("file_id"))
        if message.get("audio"):
            audio = message["audio"]
            return IncomingMessage(
                **base, kind=MessageKind.audio, file_id=audio.get("file_id"),
                file_size=audio.get("file_size"), mime_type=audio.get("mime_type"),
                duration_sec=audio.get("duration"),
            )
        if message.get("document"):
            doc = message["document"]
            return IncomingMessage(
                **base, kind=MessageKind.document, file_id=doc.get("file_id"),
                file_size=doc.get("file_size"), mime_type=doc.get("mime_type"),
            )
        return IncomingMessage(**base, kind=MessageKind.unknown)

    def send_text(self, chat_id: str, text: str, keyboard: list[list[str]] | None = None,
                  *, inline_keyboard: list[list[dict[str, str]]] | None = None) -> None:
        payload: dict = {"chat_id": chat_id, "text": text[:MAX_TEXT_CHARS]}
        if inline_keyboard:
            payload["reply_markup"] = {"inline_keyboard": inline_keyboard}
        elif keyboard:
            payload["reply_markup"] = {"keyboard": keyboard, "resize_keyboard": True}
        self._post("sendMessage", payload)

    def answer_callback_query(self, callback_id: str, text: str = "") -> None:
        payload: dict = {"callback_query_id": callback_id}
        if text:
            payload["text"] = text[:200]
        self._post("answerCallbackQuery", payload)

    def download_file(self, file_id: str) -> tuple[bytes, str]:
        started = perf_counter()
        try:
            file_obj = self._post("getFile", {"file_id": file_id})
            file_path = file_obj["file_path"]
            url = f"{self.base}/file/bot{self.settings.bale_token}/{file_path}"
            with self._client.stream("GET", url) as response:
                response.raise_for_status()
                length = int(response.headers.get("content-length", 0))
                if length > MAX_DOWNLOAD_BYTES:
                    raise BaleAPIError("file exceeds the documented 20 MB getFile limit")
                chunks, total = [], 0
                for chunk in response.iter_bytes(16384):
                    total += len(chunk)
                    if total > MAX_DOWNLOAD_BYTES:
                        raise BaleAPIError("file exceeds the documented 20 MB getFile limit")
                    chunks.append(chunk)
            data = b"".join(chunks)
            suffix = Path(file_path).suffix or ".bin"
            log_event(logger, "bale.file.downloaded", bytes=len(data), suffix=suffix,
                      duration_ms=round((perf_counter() - started) * 1000, 1))
            return data, suffix
        except Exception as exc:
            log_event(logger, "bale.file.download_failed", level=logging.ERROR,
                      duration_ms=round((perf_counter() - started) * 1000, 1),
                      error=safe_error(exc))
            raise

    def get_me(self) -> dict:
        return self._post("getMe", {})

    def set_webhook(self, url: str) -> dict:
        """HTTPS only; Bale accepts ports 443 and 88."""
        return self._post("setWebhook", {"url": url})

    @staticmethod
    def keyboard_json(rows: list[list[str]]) -> str:
        return json.dumps({"keyboard": rows, "resize_keyboard": True}, ensure_ascii=False)
