"""Object storage: MinIO/S3 in production, local filesystem for development."""
from __future__ import annotations

from abc import ABC, abstractmethod
from functools import lru_cache
import logging
from pathlib import Path
from time import perf_counter

from ..config import Settings
from ..observability import log_event

logger = logging.getLogger(__name__)


class AudioStorage(ABC):
    @abstractmethod
    def put(self, key: str, data: bytes) -> None: ...

    @abstractmethod
    def get(self, key: str) -> bytes: ...

class LocalStorage(AudioStorage):
    def __init__(self, root: Path):
        self.root = root
        self.root.mkdir(parents=True, exist_ok=True)

    def _path(self, key: str) -> Path:
        target = (self.root / key).resolve()
        if not target.is_relative_to(self.root.resolve()):
            raise ValueError("invalid storage key")
        return target

    def put(self, key: str, data: bytes) -> None:
        started = perf_counter()
        dest = self._path(key)
        dest.parent.mkdir(parents=True, exist_ok=True)
        created = not dest.exists()
        if created:       # originals are immutable
            dest.write_bytes(data)
        log_event(logger, "storage.object.put", backend="local", bytes=len(data),
                  created=created, duration_ms=round((perf_counter() - started) * 1000, 1))

    def get(self, key: str) -> bytes:
        started = perf_counter()
        data = self._path(key).read_bytes()
        log_event(logger, "storage.object.get", backend="local", bytes=len(data),
                  duration_ms=round((perf_counter() - started) * 1000, 1))
        return data

class MinioStorage(AudioStorage):
    def __init__(self, settings: Settings):
        from minio import Minio  # installed dependency, imported lazily

        self.bucket = settings.minio_bucket
        self.client = Minio(
            settings.minio_endpoint,
            access_key=settings.minio_access_key,
            secret_key=settings.minio_secret_key,
            secure=settings.minio_secure,
        )
        exists = self.client.bucket_exists(self.bucket)
        log_event(logger, "storage.bucket.checked", backend="s3", exists=exists)
        if not exists:
            self.client.make_bucket(self.bucket)
            log_event(logger, "storage.bucket.created", backend="s3")

    def put(self, key: str, data: bytes) -> None:
        import io
        started = perf_counter()
        self.client.put_object(self.bucket, key, io.BytesIO(data), len(data))
        log_event(logger, "storage.object.put", backend="s3", bytes=len(data),
                  duration_ms=round((perf_counter() - started) * 1000, 1))

    def get(self, key: str) -> bytes:
        started = perf_counter()
        response = self.client.get_object(self.bucket, key)
        try:
            data = response.read()
        finally:
            response.close()
            response.release_conn()
        log_event(logger, "storage.object.get", backend="s3", bytes=len(data),
                  duration_ms=round((perf_counter() - started) * 1000, 1))
        return data

# Cached: building MinioStorage checks the bucket over the network on every call.
@lru_cache(maxsize=4)
def get_storage(settings: Settings | None = None) -> AudioStorage:
    settings = settings or Settings()
    if settings.storage_backend == "minio":
        return MinioStorage(settings)
    if settings.storage_backend == "local":
        return LocalStorage(settings.local_audio_dir)
    raise ValueError(f"unknown STORAGE_BACKEND: {settings.storage_backend}")
