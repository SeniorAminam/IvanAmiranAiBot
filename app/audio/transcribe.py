"""Local Whisper STT. faster-whisper is a CTranslate2 implementation of Whisper large-v3."""
from __future__ import annotations

import logging
from functools import lru_cache
from time import perf_counter

from ..config import Settings
from ..observability import log_event
from ..security import safe_error

logger = logging.getLogger(__name__)


@lru_cache(maxsize=2)
def _model(model_name: str, device: str, compute_type: str):
    from faster_whisper import WhisperModel
    return WhisperModel(model_name, device=device, compute_type=compute_type)


def _load(settings: Settings):
    """Load the configured model, falling back to CPU when CUDA is unusable.

    A GPU host that loses its driver or cuDNN libraries should still transcribe
    audio; a failed voice note is a lost experience, a slow one is not.
    """
    device, compute_type = settings.stt_device, settings.stt_compute_type
    started = perf_counter()
    try:
        model = _model(settings.stt_model, device, compute_type)
    except Exception as exc:
        if device == "cpu":
            log_event(logger, "stt.model.load.failed", level=logging.ERROR,
                      device=device, compute_type=compute_type,
                      model=settings.stt_model, error=safe_error(exc))
            raise
        log_event(logger, "stt.device.fallback", level=logging.WARNING,
                  requested_device=device, requested_compute_type=compute_type,
                  fallback_device="cpu", fallback_compute_type="int8",
                  model=settings.stt_model, error=safe_error(exc))
        device, compute_type = "cpu", "int8"
        model = _model(settings.stt_model, device, compute_type)
    log_event(logger, "stt.model.loaded", model=settings.stt_model, device=device,
              compute_type=compute_type,
              duration_ms=round((perf_counter() - started) * 1000, 1))
    return model


def transcribe(path: str, settings: Settings | None = None) -> tuple[str, str, str]:
    """Return (verbatim text, detected language, model id)."""
    settings = settings or Settings()
    model = _load(settings)
    started = perf_counter()
    segments, info = model.transcribe(
        path, language="fa", beam_size=5, vad_filter=True,
        condition_on_previous_text=False,
    )
    text = "".join(segment.text for segment in segments)
    log_event(logger, "stt.transcribe.completed", model=settings.stt_model,
              language=info.language or "fa",
              duration_ms=round((perf_counter() - started) * 1000, 1),
              text_chars=len(text))
    return text, info.language or "fa", settings.stt_model
