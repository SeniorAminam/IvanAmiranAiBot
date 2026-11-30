"""Redis/RQ queue with durable job ids and bounded retries."""
from __future__ import annotations

import string
import uuid
import logging
from datetime import datetime, timezone
from time import perf_counter

from redis import Redis
from rq import Queue, Retry
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from ..config import Settings
from ..models import ProcessingJob
from ..security import safe_error
from ..observability import log_event

logger = logging.getLogger(__name__)


def get_redis(settings: Settings | None = None) -> Redis:
    settings = settings or Settings()
    return Redis.from_url(settings.redis_url)


def get_queue(name: str = "ai", settings: Settings | None = None) -> Queue:
    return Queue(name, connection=get_redis(settings), default_retry_timeout=300)


_JOB_ID_CHARS = frozenset(string.ascii_letters + string.digits + "_-")


def make_job_id(kind: str, ref_id: str) -> str:
    """DQ job ids accept only letters, digits, underscores and dashes."""
    return "".join(ch if ch in _JOB_ID_CHARS else "-" for ch in f"{kind}-{ref_id}")


def enqueue(db: Session, kind: str, ref_id: str, func, *args, queue_name: str = "ai") -> str:
    """Idempotently enqueue, repairing DB-only and failed-job states on retry."""
    started = perf_counter()
    job_id = make_job_id(kind, ref_id)
    log_event(logger, "job.enqueue.requested", job_id=job_id, kind=kind,
              ref_id=ref_id, queue=queue_name)
    queue = get_queue(queue_name, Settings())
    row = db.get(ProcessingJob, job_id)
    if row is None:
        row = ProcessingJob(id=job_id, kind=kind, ref_id=ref_id, status="queued")
        db.add(row)
        try:
            db.commit()
        except IntegrityError:
            db.rollback()
            row = db.get(ProcessingJob, job_id)
            if row is None:
                raise
    elif row.status == "done":
        log_event(logger, "job.enqueue.skipped", job_id=job_id, kind=kind,
                  reason="database_already_done")
        return job_id

    try:
        existing = queue.fetch_job(job_id)
        if existing is not None:
            raw_status = existing.get_status(refresh=True)
            status = getattr(raw_status, "value", str(raw_status))
            if status in {"queued", "started", "deferred", "scheduled", "ready_to_enqueue"}:
                row.status, row.error = status, None
                db.commit()
                log_event(logger, "job.enqueue.reused", job_id=job_id, kind=kind,
                          queue_status=status, duration_ms=round((perf_counter() - started) * 1000, 1))
                return job_id
            if status == "finished":
                row.status = "done"
                row.error = None
                row.finished_at = datetime.now(timezone.utc)
                db.commit()
                log_event(logger, "job.enqueue.reconciled", job_id=job_id, kind=kind,
                          queue_status="finished", duration_ms=round((perf_counter() - started) * 1000, 1))
                return job_id
            if status == "failed":
                queue.failed_job_registry.requeue(job_id)
                row.status, row.error, row.finished_at = "queued", None, None
                db.commit()
                log_event(logger, "job.enqueue.requeued", job_id=job_id, kind=kind,
                          duration_ms=round((perf_counter() - started) * 1000, 1))
                return job_id

        row.status, row.error, row.finished_at = "queued", None, None
        db.commit()
        queue.enqueue(
            func, *args, job_id=job_id,
            retry=Retry(max=3, interval=[30, 120, 600]), job_timeout=900,
        )
        log_event(logger, "job.enqueue.succeeded", job_id=job_id, kind=kind,
                  queue=queue_name, duration_ms=round((perf_counter() - started) * 1000, 1))
    except Exception as exc:
        db.rollback()
        row = db.get(ProcessingJob, job_id)
        if row is not None:
            row.status = "enqueue_failed"
            row.error = safe_error(exc)
            db.commit()
        log_event(logger, "job.enqueue.failed", level=logging.ERROR, job_id=job_id, kind=kind,
                  queue=queue_name, duration_ms=round((perf_counter() - started) * 1000, 1),
                  error=safe_error(exc))
        raise
    return job_id
