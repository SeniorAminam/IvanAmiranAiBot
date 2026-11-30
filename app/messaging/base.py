"""Messaging port. The core never imports a concrete messenger."""
from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass
from enum import Enum


class MessageKind(str, Enum):
    text = "text"
    voice = "voice"
    audio = "audio"
    document = "document"
    callback = "callback"
    unknown = "unknown"


@dataclass(frozen=True)
class IncomingMessage:
    message_id: str
    sender_id: str
    sender_name: str | None
    kind: MessageKind
    text: str = ""
    file_id: str | None = None
    file_size: int | None = None
    mime_type: str | None = None
    duration_sec: int | None = None
    caption: str = ""
    callback_data: str | None = None
    callback_id: str | None = None
    raw: dict | None = None


class MessagingPort(ABC):
    @abstractmethod
    def get_updates(self, offset: int | None = None, timeout_sec: int = 10) -> list[dict]: ...

    @abstractmethod
    def parse_update(self, update: dict) -> IncomingMessage | None: ...

    @abstractmethod
    def send_text(self, chat_id: str, text: str, keyboard: list[list[str]] | None = None,
                  *, inline_keyboard: list[list[dict[str, str]]] | None = None) -> None: ...

    @abstractmethod
    def answer_callback_query(self, callback_id: str, text: str = "") -> None: ...

    @abstractmethod
    def download_file(self, file_id: str) -> tuple[bytes, str]: ...

    @abstractmethod
    def confirm_update(self, update_id: int) -> None: ...
