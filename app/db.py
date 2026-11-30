"""Database engine/session helpers."""
from __future__ import annotations

from collections.abc import Generator
from functools import lru_cache
from pathlib import Path

from sqlalchemy import create_engine, event, text
from sqlalchemy.orm import DeclarativeBase, Mapped, sessionmaker

from .config import Settings


class Base(DeclarativeBase):
    pass


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()


@lru_cache(maxsize=1)
def get_engine(database_url: str | None = None):
    url = database_url or get_settings().database_url
    engine = create_engine(url, pool_pre_ping=True, pool_recycle=1800)

    if url.startswith("sqlite"):
        @event.listens_for(engine, "connect")
        def _sqlite_pragmas(dbapi_conn, _):  # pragma: no cover - test-only backend
            cur = dbapi_conn.cursor()
            cur.execute("PRAGMA foreign_keys=ON")
            cur.close()

    return engine


def get_session_factory(database_url: str | None = None) -> sessionmaker:
    return sessionmaker(bind=get_engine(database_url), expire_on_commit=False)


def get_db() -> Generator:
    session = get_session_factory()()
    try:
        yield session
    finally:
        session.close()


def init_extensions() -> None:
    """Extensions and generated columns that SQLAlchemy cannot portably declare."""
    with get_engine().begin() as conn:
        conn.execute(text("CREATE EXTENSION IF NOT EXISTS vector"))
        conn.execute(text("CREATE EXTENSION IF NOT EXISTS pg_trgm"))


def init_schema() -> None:
    """Create the base schema and apply versioned, additive Postgres migrations."""
    from . import models  # noqa: F401  (registers tables)
    engine = get_engine()
    if engine.dialect.name != "postgresql":
        Base.metadata.create_all(engine)
        return

    # API and poller may start together. Serialize schema creation and the
    # additive migrations so both processes do not race on first deployment.
    with engine.begin() as conn:
        conn.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": 8419032026})
        conn.execute(text("CREATE EXTENSION IF NOT EXISTS vector"))
        conn.execute(text("CREATE EXTENSION IF NOT EXISTS pg_trgm"))
        Base.metadata.create_all(conn)
        conn.execute(text("""
            CREATE TABLE IF NOT EXISTS app_schema_migrations (
                version VARCHAR(120) PRIMARY KEY,
                applied_at TIMESTAMPTZ NOT NULL DEFAULT now()
            )
        """))
        applied = set(conn.execute(text("SELECT version FROM app_schema_migrations")).scalars())
        migration_dir = Path(__file__).resolve().parent / "migrations"
        for migration in sorted(migration_dir.glob("[0-9]*.sql")):
            if migration.name.endswith(".down.sql"):
                continue
            version = migration.name.split("_", 1)[0]
            if version in applied:
                continue
            sql = migration.read_text(encoding="utf-8")
            # These migrations intentionally contain only simple DDL statements.
            # Splitting lets psycopg execute each statement in the same transaction.
            for statement in sql.split(";"):
                statement = "\n".join(
                    line for line in statement.splitlines()
                    if not line.lstrip().startswith("--")
                ).strip()
                if statement:
                    conn.exec_driver_sql(statement)
            conn.execute(
                text("INSERT INTO app_schema_migrations (version) VALUES (:version)"),
                {"version": version},
            )
