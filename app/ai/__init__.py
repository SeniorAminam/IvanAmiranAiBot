from .base import Embedder, LLM, LLMError
from ..config import Settings  # re-exported for callers that only import app.ai
from .embeddings import SentenceTransformerEmbedder
from .openai_compatible import OpenAICompatibleChat


def get_llm() -> LLM:
    return OpenAICompatibleChat(Settings())


def get_embedder() -> Embedder:
    return SentenceTransformerEmbedder(Settings())


__all__ = ["LLM", "Embedder", "LLMError", "Settings", "get_llm", "get_embedder"]
