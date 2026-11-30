"""Long-polling ingress. Webhook mode uses POST /webhook/bale instead."""
from __future__ import annotations

import time
import logging
from time import perf_counter

from ..ai import get_embedder
from ..config import Settings
from ..db import get_session_factory, init_schema
from ..messaging.registry import get_messenger
from ..observability import bind_log_context, configure_logging, log_event
from ..security import safe_error
from .handlers import handle_message

MAX_UPDATE_FAILURES = 3


def run_poller() -> None:
    configure_logging("poller")
    logger = logging.getLogger(__name__)
    settings = Settings()
    messenger = get_messenger(settings)
    factory = get_session_factory()
    # compose only waits for the api container to start, not for its schema bootstrap,
    # so a poller launched alongside it can receive an update before the tables exist.
    init_schema()
    log_event(logger, "poller.started", poll_interval_seconds=settings.bale_poll_interval,
              update_timeout_seconds=10)
    warmup_started = perf_counter()
    log_event(logger, "poller.embedding_warmup.started")
    try:
        get_embedder()
    except Exception as exc:
        # Keep polling available if the model is unavailable. The failure is
        # explicit in logs; a later question can retry after an operator fixes
        # the cache or model access.
        log_event(logger, "poller.embedding_warmup.failed", level=logging.ERROR,
                  duration_ms=round((perf_counter() - warmup_started) * 1000, 1),
                  error=safe_error(exc))
    else:
        log_event(logger, "poller.embedding_warmup.completed",
                  duration_ms=round((perf_counter() - warmup_started) * 1000, 1))
    failed_attempts: dict[int, int] = {}
    while True:
        db = factory()
        try:
            updates = messenger.get_updates(timeout_sec=10)
            if updates:
                log_event(logger, "poller.batch.received", update_count=len(updates),
                          first_update_id=updates[0].get("update_id"),
                          last_update_id=updates[-1].get("update_id"))
            else:
                log_event(logger, "poller.batch.empty", level=logging.DEBUG)
            for update in updates:
                update_id = update.get("update_id")
                started = perf_counter()
                try:
                    message = messenger.parse_update(update)
                    if message:
                        with bind_log_context(update_id=update_id, user_id=message.sender_id,
                                              message_id=message.message_id):
                            log_event(logger, "bot.update.received", kind=message.kind.value,
                                      text_chars=len(message.text or message.caption or ""),
                                      file_bytes=message.file_size)
                            handle_message(db, message, messenger)
                            log_event(logger, "bot.update.processed",
                                      duration_ms=round((perf_counter() - started) * 1000, 1))
                    else:
                        log_event(logger, "bot.update.ignored", update_id=update_id)
                except Exception as exc:
                    # A failed statement leaves the session unusable for the next update.
                    db.rollback()
                    key = int(update_id) if update_id is not None else -1
                    attempts = failed_attempts.get(key, 0) + 1
                    if attempts >= MAX_UPDATE_FAILURES:
                        failed_attempts.pop(key, None)
                        log_event(logger, "bot.update.dropped", level=logging.ERROR,
                                  update_id=update_id, attempts=attempts,
                                  duration_ms=round((perf_counter() - started) * 1000, 1),
                                  error=safe_error(exc))
                        if key >= 0:
                            messenger.confirm_update(key)
                        continue
                    failed_attempts[key] = attempts
                    log_event(logger, "bot.update.retrying", level=logging.WARNING,
                              update_id=update_id, attempt=attempts,
                              attempts_remaining=MAX_UPDATE_FAILURES - attempts,
                              duration_ms=round((perf_counter() - started) * 1000, 1),
                              error=safe_error(exc))
                    # Hold the offset for transient failures, but never let a
                    # permanently invalid update block every message behind it.
                    break
                else:
                    failed_attempts.pop(int(update_id) if update_id is not None else -1, None)
                    messenger.confirm_update(int(update_id or 0))
                    log_event(logger, "bot.update.acknowledged", update_id=update_id)
        except Exception as exc:
            backoff = min(30, settings.bale_poll_interval * 10)
            log_event(logger, "poller.poll_failed", level=logging.ERROR,
                      backoff_seconds=backoff, error=safe_error(exc))
            time.sleep(backoff)
        finally:
            db.close()
        time.sleep(settings.bale_poll_interval)


if __name__ == "__main__":
    run_poller()
