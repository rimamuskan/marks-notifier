"""The worker: claim, send, record, retry with backoff, dead-letter."""

from __future__ import annotations

import time
from dataclasses import replace

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from app.config import Settings
from app.mailer import DeliveryResult, build_message
from app.models import Notification
from app.queue_store import Job, QueueStore
from app.web import create_app
from app.worker import Worker


def post(client, obtained, total, **extra):
    return client.post(
        "/api/v1/submissions",
        json={"obtained_marks": obtained, "total_marks": total, **extra},
    ).json()


def make_worker(settings: Settings, **kwargs) -> Worker:
    queue = kwargs.pop("queue", None) or QueueStore(
        settings.queue_file,
        max_attempts=settings.worker_max_attempts,
        retry_base_seconds=settings.worker_retry_base_seconds,
        retry_max_seconds=settings.worker_retry_max_seconds,
    )
    return Worker(settings, queue=queue, sleep=lambda _seconds: None, **kwargs)


class BrokenMailer:
    def send(self, **_kwargs):
        return DeliveryResult(transport="smtp", status="failed", error="smtp is down")


def test_worker_sends_both_mails_end_to_end(client, settings, capsys):
    post(client, 78, 100, student_name="Rhea Sharma", student_email="rhea@example.com")
    post(client, 31, 100, student_name="Arjun Mehta", student_email="arjun@example.com")

    worker = make_worker(settings)
    assert worker.run(once=True) == 2

    printed = capsys.readouterr().out
    assert "Congratulations, Rhea Sharma! You passed" in printed
    assert "Unfortunately, Arjun Mehta, you did not pass" in printed
    assert "78 / 100" in printed
    assert "31 / 100" in printed
    assert "9.00 percentage points short" in printed

    counts = worker.queue.counts()
    assert counts["done"] == 2
    assert counts["pending"] == 0
    assert counts["dead_letters"] == 0

    with worker.session_factory() as session:
        notes = session.scalars(select(Notification).order_by(Notification.id)).all()
    assert [note.status for note in notes] == ["sent", "sent"]
    assert [note.transport for note in notes] == ["console", "console"]
    assert "Congratulations" in notes[0].subject
    assert "Unfortunately" in notes[1].subject
    assert notes[0].recipient == "rhea@example.com"


def test_job_status_endpoint_after_the_worker(client, settings):
    created = post(client, 78, 100, student_email="rhea@example.com")
    assert make_worker(settings).run(once=True) == 1

    job = client.get(f"/api/v1/jobs/{created['job_id']}").json()
    assert job["status"] == "done"
    assert job["attempts"] == 1
    assert job["completed_at"] is not None
    assert job["notification"]["status"] == "sent"
    assert job["notification"]["transport"] == "console"
    assert "Congratulations" in job["notification"]["subject"]


def test_empty_queue_processes_nothing(settings):
    assert make_worker(settings).run(once=True) == 0


class FakeSMTP:
    """Records what the mailer does, without a network."""

    instances: list["FakeSMTP"] = []
    fail_with: Exception | None = None

    def __init__(self, host, port, timeout=None):
        self.host = host
        self.port = port
        self.timeout = timeout
        self.started_tls = False
        self.credentials: tuple[str, str] | None = None
        self.sent: list = []
        FakeSMTP.instances.append(self)

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        return False

    def ehlo(self):
        return None

    def starttls(self):
        self.started_tls = True

    def login(self, username, password):
        self.credentials = (username, password)

    def send_message(self, message):
        if FakeSMTP.fail_with is not None:
            raise FakeSMTP.fail_with
        self.sent.append(message)


@pytest.fixture
def smtp_settings(settings: Settings) -> Settings:
    FakeSMTP.instances = []
    FakeSMTP.fail_with = None
    return replace(
        settings,
        smtp_host="smtp.example.com",
        smtp_port=587,
        smtp_username="mailer@example.com",
        smtp_password="secret",
    )


def test_smtp_transport_is_used_when_configured(client, smtp_settings, monkeypatch):
    monkeypatch.setattr("app.mailer.smtplib.SMTP", FakeSMTP)
    post(client, 78, 100, student_email="rhea@example.com")

    worker = make_worker(smtp_settings)
    assert worker.run(once=True) == 1

    assert len(FakeSMTP.instances) == 1
    smtp = FakeSMTP.instances[0]
    assert (smtp.host, smtp.port) == ("smtp.example.com", 587)
    assert smtp.started_tls is True
    assert smtp.credentials == ("mailer@example.com", "secret")
    assert len(smtp.sent) == 1
    message = smtp.sent[0]
    assert message["To"] == "rhea@example.com"
    assert "Congratulations" in message["Subject"]

    with worker.session_factory() as session:
        note = session.scalars(select(Notification)).one()
    assert note.transport == "smtp"
    assert note.status == "sent"
    assert worker.queue.counts()["done"] == 1


def test_failed_send_is_retried_after_the_backoff(client, settings, monkeypatch):
    monkeypatch.setattr("app.mailer.smtplib.SMTP", FakeSMTP)
    settings = replace(
        settings,
        smtp_host="smtp.example.com",
        smtp_username=None,
        worker_retry_base_seconds=0.05,
        worker_retry_max_seconds=0.05,
    )
    FakeSMTP.fail_with = OSError("connection refused")
    post(client, 78, 100)

    worker = make_worker(settings)
    assert worker.run(once=True) == 1

    job = worker.queue.list_jobs()[0]
    assert job.status == "pending"  # back in the queue
    assert job.attempts == 1
    assert job.next_attempt_at is not None
    assert "connection refused" in (job.last_error or "")

    # Not eligible again until the backoff passes.
    assert worker.run(once=True) == 0
    time.sleep(0.08)

    FakeSMTP.fail_with = None
    assert worker.run(once=True) == 1
    assert worker.queue.list_jobs()[0].status == "done"

    with worker.session_factory() as session:
        notes = session.scalars(select(Notification)).all()
    assert len(notes) == 1  # updated in place, not duplicated
    assert notes[0].status == "sent"
    assert notes[0].error is None


def test_job_that_keeps_failing_lands_in_the_dead_letter_queue(
    settings, client, monkeypatch
):
    monkeypatch.setattr("app.mailer.smtplib.SMTP", FakeSMTP)
    settings = replace(
        settings,
        smtp_host="smtp.example.com",
        smtp_username=None,
        worker_max_attempts=2,
        worker_retry_base_seconds=0.01,
        worker_retry_max_seconds=0.01,
    )
    FakeSMTP.fail_with = OSError("connection refused")
    created = post(client, 78, 100, student_email="rhea@example.com")

    worker = make_worker(settings)
    for _ in range(2):
        worker.run(once=True)
        time.sleep(0.02)

    assert worker.queue.counts()["dead_letters"] == 1
    job = client.get(f"/api/v1/jobs/{created['job_id']}").json()
    assert job["status"] == "failed"
    assert job["attempts"] == 2
    assert job["dead_lettered_at"] is not None
    assert "connection refused" in job["last_error"]

    dead_letters = client.get("/api/v1/queue/dead-letters").json()
    assert dead_letters["count"] == 1
    assert dead_letters["jobs"][0]["id"] == created["job_id"]
    assert client.get("/health").json()["queue_dead_letters"] == 1

    # An operator can put it back in the queue once the mail server is healthy.
    FakeSMTP.fail_with = None
    requeued = client.post(f"/api/v1/queue/dead-letters/{created['job_id']}/requeue")
    assert requeued.status_code == 200
    assert requeued.json()["status"] == "pending"
    assert requeued.json()["attempts"] == 0

    assert worker.run(once=True) == 1
    assert client.get(f"/api/v1/jobs/{created['job_id']}").json()["status"] == "done"


def test_requeue_unknown_job_is_404(client):
    assert client.post("/api/v1/queue/dead-letters/nope/requeue").status_code == 404


def test_build_message_wording(settings):
    pass_job = Job(
        id="1",
        submission_id=1,
        recipient="rhea@example.com",
        student_name="Rhea",
        result="pass",
        obtained_marks=90,
        total_marks=100,
        percentage=90.0,
    )
    subject, body = build_message(pass_job, settings)
    assert subject == "Congratulations, Rhea! You passed"
    assert "90 / 100" in body
    assert "90.00%" in body
    assert "40.00%" in body

    fail_job = replace(pass_job, result="fail", percentage=20.0, obtained_marks=20)
    subject, body = build_message(fail_job, settings)
    assert subject == "Unfortunately, Rhea, you did not pass"
    assert "20.00 percentage points short" in body


def test_greeting_falls_back_to_the_email_local_part(settings):
    job = Job(
        id="2",
        submission_id=2,
        recipient="priya.k@example.com",
        student_name=None,
        result="pass",
        obtained_marks=90,
        total_marks=100,
        percentage=90.0,
    )
    subject, _body = build_message(job, settings)
    assert subject == "Congratulations, priya.k! You passed"
