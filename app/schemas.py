"""Request and response models. These are what Swagger UI shows."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Literal

from pydantic import BaseModel, ConfigDict, EmailStr, Field, field_serializer, model_validator

JobStatus = Literal["pending", "processing", "done", "failed"]
Result = Literal["pass", "fail"]


def _as_utc_iso(value: datetime) -> str:
    # SQLite hands back naive datetimes; the value is always UTC.
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


class SubmissionCreate(BaseModel):
    """Marks posted from Swagger."""

    student_name: str | None = Field(
        default=None,
        max_length=120,
        description="Optional. Used to greet the student in the mail.",
        examples=["Rhea Sharma"],
    )
    student_email: EmailStr | None = Field(
        default=None,
        description=(
            "Where the result mail goes. When omitted, DEFAULT_RECIPIENT_EMAIL "
            "from the server configuration is used."
        ),
        examples=["rhea@example.com"],
    )
    obtained_marks: float = Field(
        ge=0, le=100_000, description="Marks the student scored.", examples=[78]
    )
    total_marks: float = Field(
        gt=0, le=100_000, description="Maximum marks for the assessment.", examples=[100]
    )

    model_config = ConfigDict(
        json_schema_extra={
            "examples": [
                {
                    "student_name": "Rhea Sharma",
                    "student_email": "rhea@example.com",
                    "obtained_marks": 78,
                    "total_marks": 100,
                },
                {
                    "student_name": "Arjun Mehta",
                    "student_email": "arjun@example.com",
                    "obtained_marks": 31,
                    "total_marks": 100,
                },
            ]
        }
    )

    @model_validator(mode="after")
    def _marks_make_sense(self) -> "SubmissionCreate":
        if self.obtained_marks > self.total_marks:
            raise ValueError("obtained_marks cannot be greater than total_marks")
        return self


class SubmissionRead(BaseModel):
    """A stored submission plus the verdict and the queue job it created."""

    model_config = ConfigDict(from_attributes=True)

    id: int
    job_id: str = Field(description="ID of the job written to queue.json.")
    student_name: str | None
    student_email: EmailStr
    obtained_marks: float
    total_marks: float
    percentage: float = Field(description="Percentage rounded to two decimals.")
    result: Result
    pass_mark_percent: float = Field(description="Threshold used for this verdict.")
    idempotency_key: str | None = Field(
        default=None, description="Key supplied on the request, if any."
    )
    created_at: datetime

    @field_serializer("created_at")
    def _serialize_created_at(self, value: datetime) -> str:
        return _as_utc_iso(value)


class QueueJobRead(BaseModel):
    """A job as it currently sits in queue.json."""

    id: str
    submission_id: int
    recipient: str
    student_name: str | None = None
    result: Result
    percentage: float
    status: JobStatus
    attempts: int
    created_at: str
    claimed_at: str | None = None
    completed_at: str | None = None
    next_attempt_at: str | None = Field(
        default=None, description="When a retry becomes eligible, after a backoff."
    )
    dead_lettered_at: str | None = None
    last_error: str | None = None
    notification_id: int | None = None


class QueueStatus(BaseModel):
    queue_file: str
    counts: dict[str, int]
    jobs: list[QueueJobRead]
    dead_letters: list[QueueJobRead]


class NotificationRead(BaseModel):
    """The mail attempt the worker recorded for a job."""

    model_config = ConfigDict(from_attributes=True)

    id: int
    recipient: str
    subject: str
    status: Literal["sent", "failed"]
    transport: Literal["smtp", "console"]
    error: str | None = None
    created_at: datetime

    @field_serializer("created_at")
    def _serialize_created_at(self, value: datetime) -> str:
        return _as_utc_iso(value)


class JobRead(BaseModel):
    """Everything known about one job: queue state, submission and mail."""

    job_id: str
    status: JobStatus
    attempts: int
    submission_id: int
    recipient: str
    student_name: str | None = None
    result: Result
    obtained_marks: float
    total_marks: float
    percentage: float
    created_at: str
    claimed_at: str | None = None
    completed_at: str | None = None
    next_attempt_at: str | None = None
    dead_lettered_at: str | None = None
    last_error: str | None = None
    notification: NotificationRead | None = None


class DeadLetterList(BaseModel):
    count: int
    jobs: list[QueueJobRead]


class HealthRead(BaseModel):
    status: Literal["ok"]
    database: Literal["ok"]
    queue_pending: int
    queue_dead_letters: int
    pass_mark_percent: float
    mailer: Literal["smtp", "console"]


class StatsRead(BaseModel):
    """What every stored submission adds up to."""

    total_submissions: int = Field(description="Submissions stored so far.")
    passes: int = Field(description="Submissions graded pass.")
    fails: int = Field(description="Submissions graded fail.")
    pass_rate_percent: float = Field(
        description="Share of submissions that passed, rounded to two decimals. 0 when there are none."
    )
    average_percentage: float = Field(
        description=(
            "Mean percentage across submissions, rounded to two decimals. "
            "0 when there are none."
        )
    )
    highest_percentage: float | None = Field(
        default=None, description="Best percentage seen, or null when there are no submissions."
    )
    lowest_percentage: float | None = Field(
        default=None, description="Worst percentage seen, or null when there are no submissions."
    )
    pass_mark_percent: float = Field(
        description="Threshold a new submission is graded against right now."
    )
