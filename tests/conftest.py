"""Shared fixtures: every test gets its own database and queue file."""

from __future__ import annotations

from pathlib import Path

import pytest

from app.config import Settings


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    return Settings(
        database_url=f"sqlite:///{tmp_path / 'test.db'}",
        queue_file=tmp_path / "queue.json",
        pass_mark_percent=40.0,
        worker_poll_seconds=0.01,
        worker_max_attempts=3,
        worker_stale_seconds=300.0,
        worker_retry_base_seconds=0.05,
        worker_retry_max_seconds=0.2,
        default_recipient_email="student@example.com",
        mail_from="no-reply@example.com",
    )


@pytest.fixture
def client(settings: Settings):
    from fastapi.testclient import TestClient

    from app.web import create_app

    with TestClient(create_app(settings)) as test_client:
        yield test_client


@pytest.fixture
def queue(settings: Settings):
    from app.queue_store import QueueStore

    return QueueStore(
        settings.queue_file,
        max_attempts=settings.worker_max_attempts,
        retry_base_seconds=settings.worker_retry_base_seconds,
        retry_max_seconds=settings.worker_retry_max_seconds,
    )
