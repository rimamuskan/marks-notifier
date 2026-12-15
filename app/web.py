"""Web server: Swagger UI plus the endpoint that grades a submission.

    python -m app.web            # http://127.0.0.1:8000/docs

POST /api/v1/submissions takes the marks, decides pass or fail, stores the
submission in SQL, and writes the mail job into queue.json. The worker process
does the sending, so the HTTP response never waits on SMTP.

Sending an ``Idempotency-Key`` header makes the POST safe to retry: the first
call wins, a repeat with the same body returns that same submission and does
not queue a second mail, and the same key with different marks is a 409.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import uuid
from contextlib import asynccontextmanager
from typing import Iterator

from fastapi import Depends, FastAPI, Header, HTTPException, Query, Response, status
from fastapi.responses import RedirectResponse
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app import __version__
from app.config import ConfigError, Settings
from app.db import init_db, make_engine, make_session_factory
from app.grading import evaluate
from app.models import Notification, Submission
from app.queue_store import Job, QueueError, QueueStore
from app.stats import summarise
from app.schemas import (
    DeadLetterList,
    HealthRead,
    JobRead,
    NotificationRead,
    QueueJobRead,
    QueueStatus,
    StatsRead,
    SubmissionCreate,
    SubmissionRead,
)

logger = logging.getLogger("app.web")

DESCRIPTION = """
Post a student's marks and the server grades the submission, stores it, and
queues a result mail.

* **pass** when `percentage >= PASS_MARK_PERCENT` (40% by default)
* the job lands in `queue.json`, and the worker process sends the
  *congratulations* or *unfortunately* mail
* the response returns the verdict immediately; the mail goes out
  asynchronously
* send an `Idempotency-Key` header to make a retried POST safe
* `GET /api/v1/jobs/{job_id}` reports where that mail got to
* `GET /api/v1/stats` adds up every submission: passes, fails, pass rate and
average percentage
"""

TAGS_METADATA = [
    {"name": "submissions", "description": "Post marks, read graded submissions."},
    {"name": "jobs", "description": "Follow a queued mail from pending to sent."},
    {"name": "ops", "description": "Health, queue and dead-letter inspection."},
]

IDEMPOTENCY_HEADER = "Idempotency-Key"


def payload_hash(payload: SubmissionCreate) -> str:
    """Stable hash of the request body, used to detect a reused key."""
    canonical = json.dumps(
        payload.model_dump(mode="json"), sort_keys=True, separators=(",", ":")
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def create_app(settings: Settings | None = None) -> FastAPI:
    """Build the app. Tests call this with their own Settings."""
    settings = settings or Settings.from_env()

    engine = make_engine(settings.database_url)
    session_factory = make_session_factory(engine)
    queue = QueueStore(
        settings.queue_file,
        max_attempts=settings.worker_max_attempts,
        retry_base_seconds=settings.worker_retry_base_seconds,
        retry_max_seconds=settings.worker_retry_max_seconds,
    )

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        init_db(engine)
        logger.info("database ready: %s", settings.database_url)
        logger.info("queue file: %s", settings.queue_file)
        logger.info(
            "pass mark: %.2f%%, mailer: %s",
            settings.pass_mark_percent,
            "smtp" if settings.smtp_configured else "console",
        )
        yield
        engine.dispose()

    app = FastAPI(
        title="Marks Notifier",
        version=__version__,
        description=DESCRIPTION,
        openapi_tags=TAGS_METADATA,
        lifespan=lifespan,
    )
    app.state.settings = settings
    app.state.engine = engine
    app.state.session_factory = session_factory
    app.state.queue = queue

    def get_session() -> Iterator[Session]:
        with session_factory() as session:
            yield session

    def get_queue() -> QueueStore:
        return queue

    def job_read(job: Job, session: Session) -> JobRead:
        note = session.scalar(select(Notification).where(Notification.job_id == job.id))
        return JobRead(
            job_id=job.id,
            status=job.status,  # type: ignore[arg-type]
            attempts=job.attempts,
            submission_id=job.submission_id,
            recipient=job.recipient,
            student_name=job.student_name,
            result=job.result,  # type: ignore[arg-type]
            obtained_marks=job.obtained_marks,
            total_marks=job.total_marks,
            percentage=job.percentage,
            created_at=job.created_at,
            claimed_at=job.claimed_at,
            completed_at=job.completed_at,
            next_attempt_at=job.next_attempt_at,
            dead_lettered_at=job.dead_lettered_at,
            last_error=job.last_error,
            notification=NotificationRead.model_validate(note) if note else None,
        )

    @app.get("/", include_in_schema=False)
    def root() -> RedirectResponse:
        return RedirectResponse(url="/docs")

    @app.post(
        "/api/v1/submissions",
        response_model=SubmissionRead,
        status_code=status.HTTP_201_CREATED,
        tags=["submissions"],
        summary="Grade a submission and queue the result mail",
        responses={
            200: {"description": "Replay of an earlier request with the same Idempotency-Key."},
            409: {"description": "Idempotency-Key already used with different marks."},
            500: {"description": "The submission was graded but could not be queued."},
        },
    )
    def create_submission(
        payload: SubmissionCreate,
        response: Response,
        idempotency_key: str | None = Header(
            default=None,
            alias=IDEMPOTENCY_HEADER,
            max_length=255,
            description=(
                "Optional. Retrying with the same key returns the original "
                "submission instead of grading it again and sending a second mail."
            ),
        ),
        session: Session = Depends(get_session),
        job_queue: QueueStore = Depends(get_queue),
    ) -> SubmissionRead:
        key = idempotency_key.strip() if idempotency_key else None
        if idempotency_key is not None and not key:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"{IDEMPOTENCY_HEADER} cannot be blank",
            )

        request_hash = payload_hash(payload)

        if key is not None:
            existing = session.scalar(
                select(Submission).where(Submission.idempotency_key == key)
            )
            if existing is not None:
                return _replay(existing, request_hash, response)

        recipient = (
            str(payload.student_email)
            if payload.student_email
            else settings.default_recipient_email
        )
        grade = evaluate(
            payload.obtained_marks, payload.total_marks, settings.pass_mark_percent
        )

        submission = Submission(
            job_id=str(uuid.uuid4()),
            student_name=payload.student_name.strip() if payload.student_name else None,
            student_email=recipient,
            idempotency_key=key,
            request_hash=request_hash if key is not None else None,
            obtained_marks=float(grade.obtained_marks),
            total_marks=float(grade.total_marks),
            percentage=float(grade.percentage),
            result=grade.result,
            pass_mark_percent=settings.pass_mark_percent,
        )
        session.add(submission)
        try:
            session.commit()
        except IntegrityError:
            # Two identical requests raced on the same key; the other one won.
            session.rollback()
            existing = (
                session.scalar(select(Submission).where(Submission.idempotency_key == key))
                if key is not None
                else None
            )
            if existing is None:
                logger.exception("could not store the submission")
                raise HTTPException(
                    status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                    detail="The submission could not be stored. Nothing was queued; retry.",
                ) from None
            return _replay(existing, request_hash, response)

        session.refresh(submission)

        job = Job(
            id=submission.job_id,
            submission_id=submission.id,
            recipient=recipient,
            student_name=submission.student_name,
            result=submission.result,
            obtained_marks=submission.obtained_marks,
            total_marks=submission.total_marks,
            percentage=submission.percentage,
        )
        try:
            job_queue.enqueue(job)
        except (QueueError, OSError) as exc:
            # Do not leave a graded row that will never be mailed.
            session.delete(submission)
            session.commit()
            logger.error("could not enqueue job for submission %s: %s", submission.id, exc)
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail="The submission could not be queued for mailing. Nothing was saved; retry.",
            ) from exc

        logger.info(
            "submission %s graded %s (%.2f%%) for %s, job %s queued",
            submission.id,
            submission.result,
            submission.percentage,
            recipient,
            submission.job_id,
        )
        return SubmissionRead.model_validate(submission)

    def _replay(existing: Submission, request_hash: str, response: Response) -> SubmissionRead:
        if existing.request_hash != request_hash:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=(
                    f"{IDEMPOTENCY_HEADER} was already used for a different submission. "
                    "Use a new key for a new set of marks."
                ),
            )
        logger.info(
            "idempotent replay of key %s -> submission %s (no new job)",
            existing.idempotency_key,
            existing.id,
        )
        response.status_code = status.HTTP_200_OK
        response.headers["Idempotent-Replay"] = "true"
        return SubmissionRead.model_validate(existing)

    @app.get(
        "/api/v1/submissions",
        response_model=list[SubmissionRead],
        tags=["submissions"],
        summary="List graded submissions, newest first",
    )
    def list_submissions(
        limit: int = Query(default=50, ge=1, le=500),
        offset: int = Query(default=0, ge=0),
        result: str | None = Query(default=None, pattern="^(pass|fail)$"),
        session: Session = Depends(get_session),
    ) -> list[SubmissionRead]:
        statement = select(Submission).order_by(
            Submission.created_at.desc(), Submission.id.desc()
        )
        if result:
            statement = statement.where(Submission.result == result)
        statement = statement.offset(offset).limit(limit)
        return [SubmissionRead.model_validate(row) for row in session.scalars(statement)]

    @app.get(
        "/api/v1/submissions/{submission_id}",
        response_model=SubmissionRead,
        tags=["submissions"],
        summary="Read one graded submission",
        responses={404: {"description": "No submission with that id."}},
    )
    def get_submission(
        submission_id: int, session: Session = Depends(get_session)
    ) -> SubmissionRead:
        submission = session.get(Submission, submission_id)
        if submission is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"submission {submission_id} does not exist",
            )
        return SubmissionRead.model_validate(submission)

    @app.get(
        "/api/v1/jobs/{job_id}",
        response_model=JobRead,
        tags=["jobs"],
        summary="Where did this result mail get to?",
        responses={404: {"description": "No job with that id."}},
    )
    def get_job(
        job_id: str,
        session: Session = Depends(get_session),
        job_queue: QueueStore = Depends(get_queue),
    ) -> JobRead:
        job = job_queue.get(job_id)
        if job is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"job {job_id} does not exist",
            )
        return job_read(job, session)

    @app.get(
        "/api/v1/queue",
        response_model=QueueStatus,
        tags=["ops"],
        summary="Inspect queue.json",
    )
    def read_queue(job_queue: QueueStore = Depends(get_queue)) -> QueueStatus:
        jobs = job_queue.list_jobs()
        dead_letters = job_queue.dead_letters()
        return QueueStatus(
            queue_file=str(job_queue.path),
            counts=job_queue.counts(),
            jobs=[QueueJobRead(**job.to_dict()) for job in jobs[-50:]],
            dead_letters=[QueueJobRead(**job.to_dict()) for job in dead_letters[-50:]],
        )

    @app.get(
        "/api/v1/queue/dead-letters",
        response_model=DeadLetterList,
        tags=["ops"],
        summary="Jobs that ran out of retries",
    )
    def list_dead_letters(job_queue: QueueStore = Depends(get_queue)) -> DeadLetterList:
        dead_letters = job_queue.dead_letters()
        return DeadLetterList(
            count=len(dead_letters),
            jobs=[QueueJobRead(**job.to_dict()) for job in dead_letters],
        )

    @app.post(
        "/api/v1/queue/dead-letters/{job_id}/requeue",
        response_model=QueueJobRead,
        tags=["ops"],
        summary="Put a dead-lettered job back in the queue",
        responses={404: {"description": "That job is not in the dead-letter queue."}},
    )
    def requeue_dead_letter(
        job_id: str, job_queue: QueueStore = Depends(get_queue)
    ) -> QueueJobRead:
        try:
            job = job_queue.requeue_dead_letter(job_id)
        except QueueError as exc:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)
            ) from exc
        logger.info("job %s requeued from the dead-letter queue", job_id)
        return QueueJobRead(**job.to_dict())

    @app.get(
        "/api/v1/stats",
        response_model=StatsRead,
        tags=["ops"],
        summary="Pass/fail statistics across every submission",
    )
    def read_stats(session: Session = Depends(get_session)) -> StatsRead:
        summary = summarise(session)
        return StatsRead(
            total_submissions=summary.total_submissions,
            passes=summary.passes,
            fails=summary.fails,
            pass_rate_percent=summary.pass_rate_percent,
            average_percentage=summary.average_percentage,
            highest_percentage=summary.highest_percentage,
            lowest_percentage=summary.lowest_percentage,
            pass_mark_percent=settings.pass_mark_percent,
        )

    @app.get(
        "/health",
        response_model=HealthRead,
        tags=["ops"],
        summary="Liveness probe",
    )
    def health(
        session: Session = Depends(get_session), job_queue: QueueStore = Depends(get_queue)
    ) -> HealthRead:
        session.execute(select(1))
        counts = job_queue.counts()
        return HealthRead(
            status="ok",
            database="ok",
            queue_pending=counts["pending"],
            queue_dead_letters=counts["dead_letters"],
            pass_mark_percent=settings.pass_mark_percent,
            mailer="smtp" if settings.smtp_configured else "console",
        )

    return app


def main() -> int:
    import uvicorn

    logging.basicConfig(
        level=os.getenv("LOG_LEVEL", "INFO").upper(),
        format="%(asctime)s %(levelname)-8s %(name)s: %(message)s",
    )
    try:
        settings = Settings.from_env()
    except ConfigError as exc:
        logger.error("configuration problem: %s", exc)
        return 2

    host = os.getenv("HOST", "127.0.0.1")
    port = int(os.getenv("PORT", "8000"))
    logger.info("Swagger UI on http://%s:%d/docs", host, port)
    uvicorn.run(create_app(settings), host=host, port=port, log_level="info")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
