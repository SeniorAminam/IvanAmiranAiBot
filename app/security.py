"""Consent, PII redaction and safe error handling.

Redaction is deliberately conservative: it must never leak a phone number,
national id, IBAN, card number, e-mail or street address into a public answer
or a training dataset. False positives are preferable to leaks.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import os
import re
import secrets
import time
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session

from .config import Settings
from .models import Consent, ConsentKind, Experience, Role, User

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


# --- manager web panel: password hashing and signed session cookies ----------

# Stored format: pbkdf2_sha256.<iterations>.<b64 salt>.<b64 digest>
_ALGORITHM = "pbkdf2_sha256"
_DEFAULT_ITERATIONS = 240_000


def _b64(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii")


def _unb64(value: str) -> bytes:
    return base64.b64decode(value.encode("ascii"), validate=True)


def hash_password(password: str, *, iterations: int = _DEFAULT_ITERATIONS) -> str:
    """Produce a salted PBKDF2-SHA256 hash suitable for ADMIN_PASSWORD_HASH."""
    if not password:
        raise ValueError("password must not be empty")
    salt = secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, iterations)
    return f"{_ALGORITHM}.{iterations}.{_b64(salt)}.{_b64(digest)}"


def verify_password(password: str, stored: str | None) -> bool:
    """Constant-time check against a stored ADMIN_PASSWORD_HASH."""
    if not password or not stored:
        return False
    try:
        algorithm, raw_iterations, raw_salt, raw_digest = stored.split(".")
        if algorithm != _ALGORITHM:
            return False
        iterations = int(raw_iterations)
        if iterations <= 0 or iterations > 10_000_000:
            return False
        salt = _unb64(raw_salt)
        expected = _unb64(raw_digest)
    except (AttributeError, ValueError):
        return False
    digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, iterations)
    return hmac.compare_digest(digest, expected)


def make_session(user_id: UUID, *, ttl_sec: int | None = None) -> str:
    """Sign a short-lived session token: <user id>.<expiry epoch>.<hmac>."""
    secret = Settings().admin_session_secret
    if not secret:
        raise ValueError("ADMIN_SESSION_SECRET is not configured")
    ttl = ttl_sec if ttl_sec is not None else Settings().admin_session_ttl_sec
    payload = f"{user_id}.{int(time.time()) + int(ttl)}"
    signature = hmac.new(secret.encode("utf-8"), payload.encode("ascii"), hashlib.sha256).hexdigest()
    return f"{payload}.{signature}"


def read_session(token: str | None) -> UUID | None:
    """Return the signed-in user id, or None for a missing/expired/forged token."""
    secret = Settings().admin_session_secret
    if not token or not secret:
        return None
    parts = token.split(".")
    if len(parts) != 3:
        return None
    raw_user_id, raw_expiry, signature = parts
    expected = hmac.new(secret.encode("utf-8"), f"{raw_user_id}.{raw_expiry}".encode("ascii"),
                        hashlib.sha256).hexdigest()
    if not hmac.compare_digest(signature, expected):
        return None
    try:
        if int(raw_expiry) < int(time.time()):
            return None
        return UUID(raw_user_id)
    except ValueError:
        return None


def is_manager(db: Session, user_id: UUID) -> bool:
    user = db.get(User, user_id)
    return bool(user and user.is_active and user.role == Role.manager)


