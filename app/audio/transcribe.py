"""Local Whisper STT. faster-whisper is a CTranslate2 implementation of Whisper large-v3."""
from __future__ import annotations

from functools import lru_cache

from ..config import Settings


@lru_cache(maxsize=1)
def _model(model_name: str, device: str, compute_type: str):
    from faster_whisper import WhisperModel
    return WhisperModel(model_name, device=device, compute_type=compute_type)


def transcribe(path: str, settings: Settings | None = None) -> tuple[str, str, str]:
    """Return (verbatim text, detected language, model id)."""
    settings = settings or Settings()
    model = _model(settings.stt_model, settings.stt_device, settings.stt_compute_type)
    segments, info = model.transcribe(
        path, language="fa", beam_size=5, vad_filter=True,
        condition_on_previous_text=False,
    )
    text = "".join(segment.text for segment in segments)
    return text, info.language or "fa", settings.stt_model
