"""RQ worker entrypoint: `python worker.py`."""
from rq import Worker

from app.worker import jobs  # noqa: F401  (registers job functions by import)
from app.worker.queue import get_redis
from app.observability import configure_logging, log_event
import logging


if __name__ == "__main__":
    configure_logging("worker")
    log_event(logging.getLogger(__name__), "worker.started", queues=["audio", "ai"], scheduler=True)
    Worker(["audio", "ai"], connection=get_redis()).work(with_scheduler=True)
