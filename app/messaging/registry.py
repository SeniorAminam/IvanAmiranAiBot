"""Single switch point for messengers. Adding Telegram later means adding one adapter."""
from __future__ import annotations

from ..config import Settings
from .base import MessagingPort


def get_messenger(settings: Settings | None = None) -> MessagingPort:
    settings = settings or Settings()
    if settings.messaging_adapter == "bale":
        from .bale import BaleMessenger
        return BaleMessenger(settings)
    raise ValueError(f"unknown MESSAGING_ADAPTER: {settings.messaging_adapter}")
