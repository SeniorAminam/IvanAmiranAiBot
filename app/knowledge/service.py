"""Knowledge lifecycle: create, version, review, relate, index."""
from __future__ import annotations

import uuid
import math
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import func, select, update
from sqlalchemy.orm import Session

from ..ai.base import Embedder
from ..ai.extraction import Extraction
from ..config import Settings
from ..models import (
    AuditLog, Category, Clarification, Experience, ExperienceRelation, ExperienceStatus,
    ExperienceVersion, KnowledgeChunk, MediaFile, RelationKind, Role, Transcript, User,
)

_EDITABLE = {
    "title", "topic", "summary", "category_id", "key_points", "methods", "examples",
    "conditions", "exceptions", "risks", "limitations", "tags", "structured",
}


def _snapshot(exp: Experience) -> dict:
    return {
        col: getattr(exp, col)
        for col in ("title", "topic", "summary", "category_id", "key_points", "methods",
                    "examples", "conditions", "exceptions", "risks", "limitations", "tags",
                    "structured", "status", "version")
    }


def _audit(db: Session, action: str, entity: str, entity_id: Any, actor_id: uuid.UUID | None,
           before: dict | None = None, after: dict | None = None) -> None:
    db.add(AuditLog(actor_id=actor_id, action=action, entity_type=entity,
                    entity_id=str(entity_id), before_json=before, after_json=after))


def get_or_create_user(db: Session, sender_id: str, name: str | None = None) -> User:
    user = db.execute(select(User).where(User.bale_user_id == sender_id)).scalar_one_or_none()
    if user is None:
        user = User(bale_user_id=sender_id, full_name=name)
        db.add(user)
        db.commit()
        db.refresh(user)
    return user


def create_category(db: Session, name: str, parent_id: uuid.UUID | None = None,
                    actor_id: uuid.UUID | None = None) -> Category:
    category = Category(name=name, parent_id=parent_id)
    db.add(category)
    _audit(db, "category.create", "category", name, actor_id, after={"name": name})
    db.commit()
    return category


def list_categories(db: Session) -> list[Category]:
    return list(db.execute(select(Category).where(Category.active.is_(True)).order_by(Category.name)).scalars())


def create_experience(
    db: Session, *, expert: User, text: str, extraction: Extraction,
    media_id: uuid.UUID | None = None, transcript_id: uuid.UUID | None = None,
) -> Experience:
    from ..security import ConsentKind, has_consent
    if not has_consent(db, expert.id, ConsentKind.knowledge_storage):
        raise PermissionError("knowledge storage consent is not currently granted")
    structured = extraction.model_dump(mode="json")
    structured["evidence_type"] = extraction.evidence_type
    exp = Experience(
        expert_id=expert.id, media_id=media_id, transcript_id=transcript_id,
        title=extraction.title[:300] or "تجربه ثبت‌شده",
        topic=extraction.topic[:300] or None,
        summary=extraction.summary,
        key_points=[p.text for p in extraction.key_points],
        structured=structured,
        methods=extraction.methods, examples=extraction.examples,
        conditions=extraction.conditions, exceptions=extraction.exceptions,
        risks=extraction.risks, limitations=extraction.limitations,
        tags=extraction.tags,
        needs_clarification=extraction.needs_clarification,
        status=ExperienceStatus.needs_clarification if extraction.needs_clarification
               else ExperienceStatus.pending_review,
        version=1,
    )
    db.add(exp)
    db.flush()
    db.add(ExperienceVersion(experience_id=exp.id, version=1, snapshot=_snapshot(exp),
                             change_note="ایجاد تجربه", changed_by=expert.id))
    _audit(db, "experience.create", "experience", exp.id, expert.id, after=_snapshot(exp))
    db.commit()
    db.refresh(exp)
    return exp


def ask_clarification(db: Session, exp: Experience, question: str) -> Clarification:
    # A ScalarResult has no __len__, so counting rows in SQL is the only safe way.
    seq = int(db.scalar(
        select(func.count()).select_from(Clarification)
        .where(Clarification.experience_id == exp.id)
    ) or 0) + 1
    item = Clarification(experience_id=exp.id, question=question, seq=seq)
    db.add(item)
    exp.needs_clarification = True
    exp.status = ExperienceStatus.needs_clarification
    db.commit()
    return item


def answer_clarification(db: Session, exp: Experience, answer: str) -> None:
    """Attach the answer to the ORIGINAL experience, never to a new record."""
    pending = db.execute(
        select(Clarification).where(
            Clarification.experience_id == exp.id, Clarification.answer.is_(None)
        ).order_by(Clarification.seq)
    ).scalars().first()
    if pending is None:
        return
    from ..security import redact_pii
    answer = redact_pii(answer)
    pending.answer = answer
    pending.answered_at = datetime.now(timezone.utc)
    structured = dict(exp.structured or {})
    structured["clarifications"] = [
        {"question": pending.question, "answer": answer},
        *(structured.get("clarifications", []) if isinstance(structured.get("clarifications"), list) else []),
    ]
    before = _snapshot(exp)
    exp.structured = structured
    exp.version += 1
    db.add(ExperienceVersion(experience_id=exp.id, version=exp.version,
                             snapshot=_snapshot(exp), change_note="پاسخ سؤال تکمیلی",
                             changed_by=exp.expert_id))
    exp.status = ExperienceStatus.pending_review
    exp.needs_clarification = False
    _audit(db, "experience.clarify", "experience", exp.id, exp.expert_id, before, _snapshot(exp))
    db.commit()


def update_experience(db: Session, exp: Experience, changes: dict, manager_id: uuid.UUID,
                      note: str = "", llm: Embedder | None = None) -> Experience:
    before = _snapshot(exp)
    for key, value in changes.items():
        if key in _EDITABLE:
            setattr(exp, key, value)
    exp.version += 1
    db.add(ExperienceVersion(experience_id=exp.id, version=exp.version,
                             snapshot=_snapshot(exp), change_note=note, changed_by=manager_id))
    _audit(db, "experience.update", "experience", exp.id, manager_id, before, _snapshot(exp))
    if exp.status == ExperienceStatus.approved:
        if llm is None:
            raise ValueError("an embedder is required when editing approved knowledge")
        index_experience(db, exp, llm, commit=False)
    db.commit()
    return exp


def review_experience(db: Session, exp: Experience, manager_id: uuid.UUID, *, approve: bool,
                      llm: Embedder | None = None, note: str = "") -> Experience:
    """Only the manager role may call this; callers enforce authorization."""
    from ..security import has_consent
    from ..models import ConsentKind

    if approve and llm is None:
        raise ValueError("llm is required to index approved knowledge")
    before = _snapshot(exp)
    exp.status = ExperienceStatus.approved if approve else ExperienceStatus.rejected
    exp.approved_by = manager_id if approve else None
    exp.approved_at = datetime.now(timezone.utc) if approve else None
    exp.training_consent = bool(
        approve and has_consent(db, exp.expert_id, ConsentKind.model_training)
    )
    exp.version += 1
    db.add(ExperienceVersion(experience_id=exp.id, version=exp.version,
                             snapshot=_snapshot(exp), change_note=note or ("تأیید" if approve else "رد"),
                             changed_by=manager_id))
    _audit(db, "experience.review", "experience", exp.id, manager_id, before, _snapshot(exp))
    # Keep the approval and its embeddings in one transaction. A failed
    # embedding leaves the experience pending its previous committed state.
    if approve and has_consent(db, exp.expert_id, ConsentKind.knowledge_storage):
        index_experience(db, exp, llm, commit=False)
    elif not approve:
        db.query(KnowledgeChunk).filter(KnowledgeChunk.experience_id == exp.id).delete(
            synchronize_session=False
        )
    db.commit()
    return exp


def _chunks(text: str, size: int = 900, overlap: int = 120) -> list[str]:
    text = " ".join(text.split())
    return [text[i:i + size] for i in range(0, len(text), size - overlap)] or [text]


def index_experience(db: Session, exp: Experience, llm: Embedder, *, commit: bool = True) -> int:
    """Approved knowledge only. Re-index is idempotent by (experience_id, chunk_index)."""
    from ..security import ConsentKind, has_consent, redact_pii

    if exp.status != ExperienceStatus.approved:
        return 0
    if not has_consent(db, exp.expert_id, ConsentKind.knowledge_storage):
        db.query(KnowledgeChunk).filter(KnowledgeChunk.experience_id == exp.id).delete(
            synchronize_session=False
        )
        if commit:
            db.commit()
        return 0

    clarification_text = "\n".join(
        f"پرسش تکمیلی: {item.get('question', '')}\nپاسخ کارشناس: {item.get('answer', '')}"
        for item in (exp.structured or {}).get("clarifications", [])
        if isinstance(item, dict)
    )

    parts = [
        exp.title,
        exp.summary,
        "\n".join(exp.key_points or []),
        "\n".join(exp.methods or []),
        "\n".join(exp.conditions or []),
        "\n".join(exp.exceptions or []),
        "\n".join(exp.risks or []),
        clarification_text,
        " ".join(f"{k}: {v}" for k, v in (exp.structured or {}).items() if isinstance(v, str)),
    ]
    content = redact_pii("\n".join(p for p in parts if p))
    if not content.strip():
        db.query(KnowledgeChunk).filter(KnowledgeChunk.experience_id == exp.id).delete(
            synchronize_session=False
        )
        if commit:
            db.commit()
        return 0
    pieces = _chunks(content)
    vectors = llm.embed(pieces)
    if len(vectors) != len(pieces):
        raise ValueError(f"embedder returned {len(vectors)} vectors for {len(pieces)} chunks")
    expected_dim = len(vectors[0]) if vectors else 0
    if expected_dim != Settings().embedding_dim:
        raise ValueError(
            f"embedding dimension mismatch: expected {Settings().embedding_dim}, got {expected_dim}"
        )
    if any(len(vector) != expected_dim or not all(math.isfinite(value) for value in vector)
           for vector in vectors):
        raise ValueError("embedder returned an invalid or non-finite vector")
    existing = {
        row.chunk_index: row for row in db.execute(
            select(KnowledgeChunk).where(KnowledgeChunk.experience_id == exp.id)
        ).scalars()
    }
    for i, (piece, vector) in enumerate(zip(pieces, vectors)):
        chunk = existing.get(i) or KnowledgeChunk(experience_id=exp.id, chunk_index=i)
        chunk.content = piece
        chunk.embedding = vector
        db.add(chunk)
    for old_index, old_chunk in existing.items():
        if old_index >= len(pieces):
            db.delete(old_chunk)
    if commit:
        db.commit()
    return len(pieces)


def find_similar(db: Session, exp: Experience, llm: Embedder, limit: int = 5) -> list[tuple[Experience, float]]:
    """Similarity is advisory. It never deletes or auto-merges an experience."""
    query = exp.summary or exp.title
    vector = llm.embed([query])[0]
    rows = db.execute(
        select(KnowledgeChunk.experience_id,
               (1 - KnowledgeChunk.embedding.cosine_distance(vector)).label("score"))
        .where(KnowledgeChunk.experience_id != exp.id)
        .order_by(KnowledgeChunk.embedding.cosine_distance(vector))
        .limit(limit)
    ).all()
    ids = [row[0] for row in rows]
    experiences = {e.id: e for e in db.execute(select(Experience).where(Experience.id.in_(ids))).scalars()}
    return [(experiences[uid], score) for uid, score in rows if uid in experiences]


def relate(db: Session, a_id: uuid.UUID, b_id: uuid.UUID, kind: RelationKind,
           manager_id: uuid.UUID, note: str = "") -> ExperienceRelation:
    relation = ExperienceRelation(a_id=a_id, b_id=b_id, kind=kind, note=note, created_by=manager_id)
    db.add(relation)
    _audit(db, "relation.create", "relation", f"{a_id}:{b_id}", manager_id, after={"kind": kind.value})
    db.commit()
    return relation
