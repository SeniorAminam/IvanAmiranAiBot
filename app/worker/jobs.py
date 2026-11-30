"""Background pipeline: media -> transcript -> structured knowledge -> clarifying question."""
from __future__ import annotations

import tempfile
import logging
from datetime import datetime, timezone
from pathlib import Path
from time import perf_counter
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..ai import get_llm
from ..ai.extraction import extract_knowledge
from ..audio.storage import get_storage
from ..audio.text import make_versions
from ..security import ConsentKind, has_consent, redact_pii, safe_error
from ..audio.transcribe import transcribe
from ..config import Settings
from ..db import get_session_factory
from ..knowledge.service import (
    ask_clarification, create_experience, list_categories,
)
from ..messaging.registry import get_messenger
from ..models import Clarification, Experience, MediaFile, MediaKind, ProcessingJob, Transcript, User
from ..memory.service import set_state
from ..observability import log_event
from .queue import enqueue, make_job_id

logger = logging.getLogger(__name__)


def _mark(db: Session, job_id: str, status: str, error: str | None = None) -> None:
    job = db.get(ProcessingJob, job_id)
    if job:
        previous = job.status
        now = datetime.now(timezone.utc)
        job.status = status
        job.error = safe_error(error) if error else None
        if status == "running":
            job.attempts = (job.attempts or 0) + 1
            job.started_at = now
            job.finished_at = None
        elif status in {"done", "failed", "cancelled", "enqueue_failed"}:
            job.finished_at = now
        db.commit()
        log_event(logger, "job.state.changed", job_id=job_id, kind=job.kind,
                  ref_id=job.ref_id, previous_status=previous, status=status,
                  attempt=job.attempts,
                  duration_ms=round((now - job.started_at).total_seconds() * 1000, 1)
                  if status in {"done", "failed", "cancelled", "enqueue_failed"} and job.started_at else None,
                  error=safe_error(error) if error else None,
                  level=logging.ERROR if status in {"failed", "enqueue_failed"} else logging.INFO)


def save_text_media(db: Session, expert: User, text: str) -> MediaFile:
    """Typed experiences get the same provenance record as voice notes."""
    from hashlib import sha256
    started = perf_counter()
    storage = get_storage()
    digest = sha256(text.encode("utf-8")).hexdigest()
    key = f"text/{digest[:2]}/{digest}.txt"
    data = text.encode("utf-8")
    existing = db.execute(select(MediaFile).where(MediaFile.sha256 == digest)).scalar_one_or_none()
    if existing:
        log_event(logger, "knowledge.text.duplicate", user_id=str(expert.id),
                  media_id=str(existing.id), bytes=len(data),
                  duration_ms=round((perf_counter() - started) * 1000, 1))
        return existing
    storage.put(key, data)
    media = MediaFile(
        expert_id=expert.id, kind=MediaKind.document, storage_key=key, sha256=digest,
        mime_type="text/plain", size_bytes=len(data), original_name="metn.txt",
    )
    db.add(media)
    db.commit()
    db.refresh(media)
    log_event(logger, "knowledge.text.persisted", user_id=str(expert.id),
              media_id=str(media.id), bytes=len(data),
              duration_ms=round((perf_counter() - started) * 1000, 1))
    return media


def _notify_failure(db: Session, media_id: str, message: str) -> None:
    """Best-effort notice to the expert; a failed send must not mask the job error."""
    try:
        media = db.get(MediaFile, UUID(str(media_id)))
        expert = db.get(User, media.expert_id) if media else None
        if expert is None:
            return
        get_messenger().send_text(expert.bale_user_id, message)
    except Exception as exc:
        log_event(logger, "pipeline.notify_failed", level=logging.WARNING,
                  media_id=str(media_id), error=safe_error(exc))


def transcribe_media(media_id: str) -> None:
    settings = Settings()
    db = get_session_factory()()
    job_id = make_job_id("transcribe", media_id)
    started = perf_counter()
    stage = "load_media"
    try:
        _mark(db, job_id, "running")
        media = db.get(MediaFile, UUID(media_id))
        if media is None:
            raise ValueError(f"unknown media {media_id}")
        if not has_consent(db, media.expert_id, ConsentKind.knowledge_storage):
            _mark(db, job_id, "cancelled", "storage consent is not currently granted")
            return
        transcript = db.execute(
            select(Transcript).where(Transcript.media_id == media.id)
        ).scalar_one_or_none()
        if transcript is None:
            stage = "storage.read"
            stage_started = perf_counter()
            log_event(logger, "pipeline.stage.started", job_id=job_id, stage=stage,
                      media_id=str(media.id), storage_backend=settings.storage_backend)
            data = get_storage(settings).get(media.storage_key)
            log_event(logger, "pipeline.stage.completed", job_id=job_id, stage=stage,
                      bytes=len(data), duration_ms=round((perf_counter() - stage_started) * 1000, 1))
            with tempfile.NamedTemporaryFile(suffix=Path(media.original_name or "audio").suffix or ".ogg",
                                             delete=False) as tmp:
                tmp.write(data)
                path = tmp.name
            try:
                stage = "speech.transcription"
                stage_started = perf_counter()
                log_event(logger, "pipeline.stage.started", job_id=job_id, stage=stage,
                          model=settings.stt_model, device=settings.stt_device,
                          compute_type=settings.stt_compute_type, input_bytes=len(data))
                raw, language, model_name = transcribe(path, settings)
                log_event(logger, "pipeline.stage.completed", job_id=job_id, stage=stage,
                          language=language, model=model_name, output_chars=len(raw),
                          duration_ms=round((perf_counter() - stage_started) * 1000, 1))
            finally:
                Path(path).unlink(missing_ok=True)
            stage = "transcript.persist"
            persist_started = perf_counter()
            log_event(logger, "pipeline.stage.started", job_id=job_id, stage=stage,
                      media_id=str(media.id), input_chars=len(raw))
            corrected, final = make_versions(raw)
            transcript = Transcript(media_id=media.id, raw_text=raw, corrected_text=corrected,
                                    final_text=final, language=language, model=model_name)
            db.add(transcript)
            db.commit()
            log_event(logger, "pipeline.stage.completed", job_id=job_id, stage=stage,
                      transcript_id=str(transcript.id), raw_chars=len(raw),
                      final_chars=len(final), duration_ms=round((perf_counter() - persist_started) * 1000, 1))
        else:
            log_event(logger, "pipeline.transcript.reused", job_id=job_id,
                      media_id=str(media.id), transcript_id=str(transcript.id))
        _mark(db, job_id, "done")
        # If enqueueing analysis fails, a retry can safely reuse the transcript
        # and still submit the downstream job.
        enqueue(db, "analyze", media_id, analyze_media, media_id)
    except Exception as exc:
        log_event(logger, "pipeline.job.failed", level=logging.ERROR, job_id=job_id,
                  stage=stage, duration_ms=round((perf_counter() - started) * 1000, 1),
                  error=safe_error(exc))
        _mark(db, job_id, "failed", safe_error(exc))
        _notify_failure(db, media_id, "تبدیل ویس ناموفق بود. لطفاً دوباره ارسال کنید؛ اگر تکرار شد به مدیر اطلاع دهید.")
        raise
    finally:
        db.close()


def _final_text(db: Session, media: MediaFile) -> str:
    transcript = db.execute(
        select(Transcript).where(Transcript.media_id == media.id)
    ).scalar_one_or_none()
    if transcript:
        return transcript.final_text
    if media.kind == MediaKind.document:
        return redact_pii(get_storage().get(media.storage_key).decode("utf-8"))
    raise ValueError("no transcript available; run transcribe_media first")


def analyze_media(media_id: str) -> None:
    db = get_session_factory()()
    job_id = make_job_id("analyze", media_id)
    started = perf_counter()
    stage = "load_media"
    try:
        _mark(db, job_id, "running")
        media = db.get(MediaFile, UUID(media_id))
        if media is None:
            raise ValueError(f"unknown media {media_id}")
        expert = db.get(User, media.expert_id)
        if expert is None:
            raise ValueError(f"media {media_id} belongs to an unknown expert")
        if not has_consent(db, expert.id, ConsentKind.knowledge_storage):
            _mark(db, job_id, "cancelled", "storage consent is not currently granted")
            return
        existing_exp = db.execute(
            select(Experience).where(Experience.media_id == media.id)
            .order_by(Experience.created_at.desc())
        ).scalars().first()
        if existing_exp is not None:
            log_event(logger, "pipeline.experience.reused", job_id=job_id,
                      media_id=str(media.id), experience_id=str(existing_exp.id),
                      status=existing_exp.status.value)
            pending = db.execute(
                select(Clarification).where(
                    Clarification.experience_id == existing_exp.id,
                    Clarification.answer.is_(None),
                ).order_by(Clarification.seq)
            ).scalars().first()
            if pending:
                set_state(expert.bale_user_id, {
                    "step": "awaiting_clarification", "experience_id": str(existing_exp.id),
                })
                try:
                    get_messenger().send_text(
                        expert.bale_user_id,
                        f"برای تکمیل تجربه‌تان لطفاً پاسخ دهید:\n{pending.question}",
                    )
                except Exception as send_error:
                    log_event(logger, "knowledge.clarification.delivery_failed", level=logging.ERROR,
                              job_id=job_id, user_id=str(expert.id),
                              error=safe_error(send_error))
            _mark(db, job_id, "done")
            return
        stage = "read_transcript"
        stage_started = perf_counter()
        log_event(logger, "pipeline.stage.started", job_id=job_id, stage=stage,
                  media_id=str(media.id))
        text = _final_text(db, media)
        if not text.strip():
            raise ValueError("empty transcript; nothing to extract")
        log_event(logger, "pipeline.stage.completed", job_id=job_id, stage=stage,
                  input_chars=len(text), duration_ms=round((perf_counter() - stage_started) * 1000, 1))
        stage = "knowledge.extraction"
        stage_started = perf_counter()
        log_event(logger, "pipeline.stage.started", job_id=job_id, stage=stage,
                  input_chars=len(text), model=Settings().openai_model)
        extraction = extract_knowledge(get_llm(), text, [c.name for c in list_categories(db)])
        log_event(logger, "pipeline.stage.completed", job_id=job_id, stage=stage,
                  title_present=bool(extraction.title), needs_clarification=extraction.needs_clarification,
                  duration_ms=round((perf_counter() - stage_started) * 1000, 1))
        transcript = db.execute(
            select(Transcript).where(Transcript.media_id == media.id)
        ).scalar_one_or_none()
        stage = "knowledge.persist"
        stage_started = perf_counter()
        log_event(logger, "pipeline.stage.started", job_id=job_id, stage=stage,
                  user_id=str(expert.id))
        exp = create_experience(
            db, expert=expert, text=text, extraction=extraction,
            media_id=media.id, transcript_id=transcript.id if transcript else None,
        )
        log_event(logger, "pipeline.stage.completed", job_id=job_id, stage=stage,
                  experience_id=str(exp.id), status=exp.status.value,
                  duration_ms=round((perf_counter() - stage_started) * 1000, 1))
        log_event(logger, "knowledge.experience.created", job_id=job_id,
                  experience_id=str(exp.id), status=exp.status.value,
                  key_point_count=len(exp.key_points or []), tag_count=len(exp.tags or []))
        pending = db.execute(
            select(Clarification).where(Clarification.experience_id == exp.id)
        ).scalars().all()
        if extraction.needs_clarification and len(pending) < Settings().max_clarifications:
            question = extraction.clarification_question or "لطفاً توضیح بیشتری درباره این تجربه بدهید."
            ask_clarification(db, exp, question)
            # Without this state the expert's answer would be treated as a chat question.
            set_state(expert.bale_user_id, {"step": "awaiting_clarification",
                                            "experience_id": str(exp.id)})
            try:
                get_messenger().send_text(
                    expert.bale_user_id,
                    f"برای تکمیل تجربه‌تان لطفاً پاسخ دهید:\n{question}",
                )
            except Exception as send_error:  # never lose knowledge because of a send failure
                log_event(logger, "knowledge.clarification.delivery_failed", level=logging.ERROR,
                          job_id=job_id, user_id=str(expert.id), experience_id=str(exp.id),
                          error=safe_error(send_error))
        else:
            try:
                get_messenger().send_text(expert.bale_user_id, "تجربه ثبت شد و در انتظار بررسی مدیر است.")
            except Exception as send_error:
                log_event(logger, "knowledge.review_notification.failed", level=logging.ERROR,
                          job_id=job_id, user_id=str(expert.id), experience_id=str(exp.id),
                          error=safe_error(send_error))
        _mark(db, job_id, "done")
    except Exception as exc:
        log_event(logger, "pipeline.job.failed", level=logging.ERROR, job_id=job_id,
                  stage=stage, duration_ms=round((perf_counter() - started) * 1000, 1),
                  error=safe_error(exc))
        _mark(db, job_id, "failed", safe_error(exc))
        _notify_failure(db, media_id, "تحلیل تجربه ناموفق بود. لطفاً دوباره ارسال کنید؛ اگر تکرار شد به مدیر اطلاع دهید.")
        raise
    finally:
        db.close()
