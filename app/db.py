"""SQLAlchemy engine, session factory and table creation.

SQLite by default. Any SQLAlchemy URL works if you point DATABASE_URL at
Postgres or MySQL instead; the only SQLite-specific bits are the pragmas and
the parent-directory creation below.
"""

from __future__ import annotations

from pathlib import Path

from sqlalchemy import create_engine, event
from sqlalchemy.engine import Engine
from sqlalchemy.orm import DeclarativeBase, sessionmaker

SQLITE_PREFIX = "sqlite:///"


class Base(DeclarativeBase):
    """Declarative base shared by every ORM model."""


def _sqlite_file(database_url: str) -> Path | None:
    """Return the file path behind a SQLite URL, or None for other databases."""
    if not database_url.startswith(SQLITE_PREFIX):
        return None
    raw = database_url[len(SQLITE_PREFIX) :]
    if raw in {"", ":memory:"}:
        return None
    return Path(raw).expanduser()


def make_engine(database_url: str, *, echo: bool = False) -> Engine:
    """Build an engine, creating the SQLite directory if it does not exist yet."""
    sqlite_file = _sqlite_file(database_url)
    if sqlite_file is not None:
        sqlite_file.parent.mkdir(parents=True, exist_ok=True)

    connect_args = {}
    if database_url.startswith("sqlite"):
        # FastAPI serves requests from a thread pool, and SQLite objects are
        # bound to the thread that made them by default.
        connect_args["check_same_thread"] = False

    engine = create_engine(database_url, echo=echo, future=True, connect_args=connect_args)

    if database_url.startswith("sqlite"):

        @event.listens_for(engine, "connect")
        def _sqlite_pragmas(dbapi_connection, _connection_record):  # type: ignore[no-untyped-def]
            cursor = dbapi_connection.cursor()
            # Enforce the notifications -> submissions foreign key.
            cursor.execute("PRAGMA foreign_keys=ON")
            # WAL lets the worker read while the web server writes.
            cursor.execute("PRAGMA journal_mode=WAL")
            cursor.close()

    return engine


def make_session_factory(engine: Engine) -> sessionmaker:
    """Session factory. Objects stay usable after commit (expire_on_commit=False)."""
    return sessionmaker(bind=engine, autoflush=False, expire_on_commit=False, future=True)


def init_db(engine: Engine) -> None:
    """Create tables that do not exist yet."""
    from app import models  # noqa: F401  (imported for the side effect of registering models)

    Base.metadata.create_all(engine)
