"""Chat adapter for any OpenAI-compatible endpoint (the rented Gemma-4 server)."""
from __future__ import annotations

import json
import logging
from time import perf_counter

import httpx

from ..config import Settings
from ..observability import log_event
from ..security import safe_error
from .base import LLM, LLMError

logger = logging.getLogger(__name__)


def parse_payload(text: str) -> dict:
    """Some proxies append `data: [DONE]` after the JSON object; strip that safely."""
    payload = text.split("\ndata:")[0].split("data:")[0].strip()
    try:
        data = json.loads(payload)
    except ValueError as exc:
        raise LLMError("unusable chat completion payload") from exc
    if not isinstance(data, dict):
        raise LLMError("unusable chat completion payload")
    return data


def parse_completion(text: str) -> str:
    data = parse_payload(text)
    try:
        content = data["choices"][0]["message"]["content"]
    except (KeyError, IndexError, TypeError) as exc:
        raise LLMError("unusable chat completion payload") from exc
    if not isinstance(content, str) or not content.strip():
        raise LLMError("model returned an empty response")
    return content


class OpenAICompatibleChat(LLM):
    def __init__(self, settings: Settings | None = None):
        self.settings = settings or Settings()
        if not self.settings.openai_base_url or not self.settings.openai_api_key:
            raise LLMError("OPENAI_BASE_URL and OPENAI_API_KEY must be configured")
        if not self.settings.openai_model:
            raise LLMError("OPENAI_MODEL must be configured")
        self.base = self.settings.openai_base_url.rstrip("/")
        self.timeout = self.settings.llm_timeout_sec

    def chat(self, system: str, user: str, *, json_mode: bool = False) -> str:
        body: dict = {
            "model": self.settings.openai_model,
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
            "temperature": 0.2,
        }
        if json_mode:
            # Supported by the Gemma 4 endpoint via the standard JSON-mode field.
            body["response_format"] = {"type": "json_object"}
        started = perf_counter()
        log_event(logger, "llm.chat.request", model=self.settings.openai_model,
                  endpoint_host=httpx.URL(self.base).host,
                  system_chars=len(system), user_chars=len(user), json_mode=json_mode,
                  timeout_seconds=self.timeout)
        try:
            r = httpx.post(
                f"{self.base}/chat/completions",
                json=body,
                headers={"Authorization": f"Bearer {self.settings.openai_api_key}"},
                timeout=self.timeout,
            )
            r.raise_for_status()
        except httpx.HTTPError as exc:
            log_event(logger, "llm.chat.failed", level=logging.ERROR,
                      model=self.settings.openai_model, endpoint_host=httpx.URL(self.base).host,
                      duration_ms=round((perf_counter() - started) * 1000, 1),
                      error=safe_error(exc))
            raise LLMError(f"chat request failed: {exc}") from exc
        try:
            payload = parse_payload(r.text)
            content = payload["choices"][0]["message"]["content"]
            if not isinstance(content, str) or not content.strip():
                raise LLMError("model returned an empty response")
        except (LLMError, KeyError, IndexError, TypeError) as exc:
            log_event(logger, "llm.chat.invalid_response", level=logging.ERROR,
                      model=self.settings.openai_model, http_status=r.status_code,
                      response_bytes=len(r.content),
                      duration_ms=round((perf_counter() - started) * 1000, 1),
                      error=safe_error(exc))
            raise LLMError(str(exc)) from exc
        usage = payload.get("usage")
        usage = usage if isinstance(usage, dict) else {}
        log_event(logger, "llm.chat.response", model=payload.get("model") or self.settings.openai_model,
                  http_status=r.status_code, response_chars=len(content),
                  response_id=payload.get("id"),
                  finish_reason=(payload.get("choices") or [{}])[0].get("finish_reason"),
                  prompt_tokens=usage.get("prompt_tokens"),
                  completion_tokens=usage.get("completion_tokens"),
                  total_tokens=usage.get("total_tokens"),
                  usage_reported=bool(usage),
                  duration_ms=round((perf_counter() - started) * 1000, 1))
        return content
