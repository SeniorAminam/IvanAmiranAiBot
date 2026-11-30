"""Sentence-transformers embeddings for an on-premise server."""
from __future__ import annotations

from functools import lru_cache
import logging
from time import perf_counter

from ..config import Settings
from ..observability import log_event
from ..security import safe_error
from .base import Embedder

logger = logging.getLogger(__name__)


@lru_cache(maxsize=1)
def _model(model_name: str):
    from sentence_transformers import SentenceTransformer  # heavy import, lazy
    started = perf_counter()
    log_event(logger, "embedding.model.load.started", model=model_name)
    try:
        model = SentenceTransformer(model_name)
    except Exception as exc:
        log_event(logger, "embedding.model.load.failed", level=logging.ERROR,
                  model=model_name, duration_ms=round((perf_counter() - started) * 1000, 1),
                  error=safe_error(exc))
        raise
    log_event(logger, "embedding.model.load.completed", model=model_name,
              device=str(model.device), duration_ms=round((perf_counter() - started) * 1000, 1))
    return model


class SentenceTransformerEmbedder(Embedder):
    def __init__(self, settings: Settings | None = None):
        settings = settings or Settings()
        self.model_name = settings.embedding_model
        self._loaded = _model(self.model_name)

    def embed(self, texts: list[str]) -> list[list[float]]:
        if not texts:
            return []
        vectors = self._loaded.encode(texts, normalize_embeddings=True, batch_size=16)
        return [v.tolist() for v in vectors]
