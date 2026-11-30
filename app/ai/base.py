"""Swappable chat-model and embedding ports.

Chat and embeddings are separate: the deployed Gemma endpoint does chat, while
embeddings come from a local multilingual model on the server.
"""
from __future__ import annotations

from abc import ABC, abstractmethod


class LLM(ABC):
    @abstractmethod
    def chat(self, system: str, user: str, *, json_mode: bool = False) -> str:
        """Return raw model output. Treat it as untrusted data."""


class Embedder(ABC):
    @abstractmethod
    def embed(self, texts: list[str]) -> list[list[float]]:
        """Return one embedding per input text."""


class LLMError(RuntimeError):
    pass
