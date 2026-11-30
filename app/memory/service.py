"""Short-term state (Redis) + durable conversation turns (Postgres)."""
from __future__ import annotations

import json
import uuid
from datetime import datetime, timezone

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..config import Settings
from ..models import Conversation, Message, User
from ..worker.queue import get_redis


def get_state(sender_id: str) -> dict:
    raw = get_redis().get(f"bot:state:{sender_id}")
    return json.loads(raw) if raw else {}


def set_state(sender_id: str, state: dict, *, ttl_sec: int = 3600) -> None:
    get_redis().setex(f"bot:state:{sender_id}", ttl_sec, json.dumps(state, ensure_ascii=False))


def clear_state(sender_id: str) -> None:
    get_redis().delete(f"bot:state:{sender_id}")


def get_topic(sender_id: str) -> str | None:
    value = get_redis().get(f"bot:topic:{sender_id}")
    return value.decode("utf-8") if value else None


def set_topic(sender_id: str, topic: str) -> None:
    get_redis().setex(f"bot:topic:{sender_id}", 86400, topic)


def active_conversation(db: Session, user: User) -> Conversation:
    convo = db.execute(
        select(Conversation).where(Conversation.user_id == user.id)
        .order_by(Conversation.updated_at.desc())
    ).scalars().first()
    if convo is None:
        convo = Conversation(user_id=user.id)
        db.add(convo)
        db.commit()
        db.refresh(convo)
    return convo


def append_turn(db: Session, conversation: Conversation, role: str, content: str,
                source_ids: list[str] | None = None) -> None:
    db.add(Message(conversation_id=conversation.id, role=role, content=content,
                   source_ids=source_ids or []))
    conversation.updated_at = datetime.now(timezone.utc)
    db.commit()


def recent_turns(db: Session, conversation: Conversation, limit: int | None = None) -> list[Message]:
    limit = limit or Settings().max_history_turns * 2
    rows = db.execute(
        select(Message).where(Message.conversation_id == conversation.id)
        .order_by(Message.created_at.desc(), Message.id.desc()).limit(limit)
    ).scalars().all()
    return list(reversed(rows))
