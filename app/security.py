"""Consent, PII redaction and safe error handling.

Redaction is deliberately conservative: it must never leak a phone number,
national id, IBAN, card number, e-mail or street address into a public answer
or a training dataset. False positives are preferable to leaks.
"""
from __future__ import annotations

import os
import re
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session

from .models import Consent, ConsentKind, Experience, User

_PATTERNS = [
    re.compile(r"(?<![0-9۰-۹٠-٩])(?:(?:\+98|0098|0|۰|٠)\s*)?[9۹٩](?:[\s-]?[0-9۰-۹٠-٩]){9}(?![0-9۰-۹٠-٩])"),  # mobile
    re.compile(r"(?<![0-9۰-۹٠-٩])[0۰٠][1-9۱-۹١-٩](?:[\s-]?[0-9۰-۹٠-٩]){8,9}(?![0-9۰-۹٠-٩])"),  # landline
    re.compile(r"\bIR[0-9۰-۹٠-٩]{24}\b", re.I),                            # IBAN
    re.compile(r"\b(?:[0-9۰-۹٠-٩][ -]?){16}\b"),                           # card number
    re.compile(r"\b[0-9۰-۹٠-٩]{10}\b"),                                    # national id
    re.compile(r"\b[\w.+-]+@[\w-]+\.[\w.-]+\b"),                  # email
    re.compile(
        r"(?:خیابان|خيابان|کوچه|كوچه|پلاک|پلاك|آدرس|ادرس|بازار|مجتمع|برج)\s+"
        r"[^.؛،\n]{2,80}",
    ),
]

_REDACTED = "[اطلاعات شخصی]"


def redact_pii(text: str | None) -> str:
    if not text:
        return ""
    out = text
    for pattern in _PATTERNS:
        out = pattern.sub(_REDACTED, out)
    return out


def detect_pii(text: str | None) -> bool:
    return text != redact_pii(text)


def safe_error(error: BaseException | str | None) -> str:
    """Return bounded diagnostic text without credentials or obvious PII."""
    if error is None:
        return ""
    message = str(error)
    message = re.sub(
        r"(?i)(authorization\s*[:=]\s*bearer\s+)[^\s,;]+",
        r"\1[REDACTED]", message,
    )
    message = re.sub(r"(?i)(/bot)[^/\s]+", r"\1[REDACTED]", message)
    message = re.sub(
        r"(?i)([?&](?:secret|token|api[_-]?key|password)=)[^&\s]+",
        r"\1[REDACTED]", message,
    )
    message = re.sub(r"(?i)(://)[^/@\s]+:[^/@\s]+@", r"\1[REDACTED]@", message)
    for name in (
        "BALE_TOKEN", "BALE_WEBHOOK_SECRET", "OPENAI_API_KEY", "HF_TOKEN",
        "MINIO_SECRET_KEY", "POSTGRES_PASSWORD", "PROXY_PASS",
    ):
        secret = os.getenv(name, "")
        if secret:
            message = message.replace(secret, "[REDACTED]")
    return redact_pii(message)[:1000]


def has_consent(db: Session, user_id: UUID, kind: ConsentKind) -> bool:
    row = db.execute(
        select(Consent)
        .where(Consent.user_id == user_id, Consent.kind == kind)
        .order_by(Consent.created_at.desc(), Consent.id.desc())
        .limit(1)
    ).scalar_one_or_none()
    return bool(row and row.granted)


def can_train_on(experience: Experience, db: Session) -> bool:
    """Training needs three independent gates: storage consent, training consent, manager approval."""
    return (
        experience.status.value == "approved"
        and experience.training_consent
        and has_consent(db, experience.expert_id, ConsentKind.model_training)
        and has_consent(db, experience.expert_id, ConsentKind.knowledge_storage)
    )


def grant_consent(db: Session, user: User, kind: ConsentKind, granted: bool, source: str = "bot") -> Consent:
    row = Consent(user_id=user.id, kind=kind, granted=granted, source=source)
    db.add(row)
    db.commit()
    return row


