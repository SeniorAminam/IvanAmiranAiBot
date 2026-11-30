"""Schema-validated extraction; ungrounded points are dropped, never invented."""
from __future__ import annotations

import json
import re

from pydantic import BaseModel, Field, ValidationError, field_validator

from .base import LLM
from .prompts import EXTRACT_SYSTEM, EXTRACT_USER


class KeyPoint(BaseModel):
    text: str
    quote: str


class Extraction(BaseModel):
    title: str = ""
    topic: str = ""
    category: str = ""
    summary: str = ""
    evidence_type: str = "تجربه شخصی"
    key_points: list[KeyPoint] = Field(default_factory=list)
    methods: list[str] = Field(default_factory=list)
    examples: list[str] = Field(default_factory=list)
    conditions: list[str] = Field(default_factory=list)
    exceptions: list[str] = Field(default_factory=list)
    risks: list[str] = Field(default_factory=list)
    limitations: list[str] = Field(default_factory=list)
    tags: list[str] = Field(default_factory=list)
    needs_clarification: bool = False
    clarification_question: str = ""

    @field_validator("methods", "examples", "conditions", "exceptions", "risks", "limitations", "tags",
                     mode="before")
    @classmethod
    def _as_string_list(cls, value):
        if value is None:
            return []
        if isinstance(value, str):
            return [value] if value.strip() else []
        return value


def _parse_json(raw: str) -> dict:
    match = re.search(r"\{.*\}", raw, flags=re.S)
    if not match:
        raise ValueError("model response contains no JSON object")
    return json.loads(match.group(0))


def normalize_for_quote(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip()


def extract_knowledge(llm: LLM, text: str, categories: list[str]) -> Extraction:
    """One retry on malformed output; missing quotes are rejected, not filled in."""
    prompt = EXTRACT_USER.format(text=text, categories="، ".join(categories) or "عمومی")
    last_error: Exception | None = None
    for _ in range(2):
        try:
            data = _parse_json(llm.chat(EXTRACT_SYSTEM, prompt, json_mode=True))
            result = Extraction.model_validate(data)
            break
        except (ValueError, ValidationError, TypeError) as exc:
            last_error = exc
    else:
        raise ValueError(f"model did not return valid extraction JSON: {last_error}") from last_error

    source = normalize_for_quote(text)
    result.key_points = [
        p for p in result.key_points
        if p.quote.strip() and normalize_for_quote(p.quote) in source
    ]
    result.evidence_type = (
        result.evidence_type if result.evidence_type in {
            "تجربه شخصی", "نظر فردی", "مشاهده بازار", "پیشنهاد اجرایی", "واقعیت تأییدشده"
        } else "تجربه شخصی"
    )
    return result
