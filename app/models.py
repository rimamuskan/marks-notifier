"""Database tables: one row per graded submission, one row per mail attempt."""

from __future__ import annotations

from datetime import datetime, timezone

from sqlalchemy import DateTime, ForeignKey, Numeric, String, Text
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db import Base


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


class Submission(Base):
    """A graded submission: the marks, the verdict, and the queued job id."""

    __tablename__ = "submissions"

    id: Mapped[int] = mapped_column(primary_key=True)
    # The queue job this submission created. Kept here so a row can be traced
    # from the API to queue.json to the mail that went out.
    job_id: Mapped[str] = mapped_column(String(36), unique=True, index=True)
    student_name: Mapped[str | None] = mapped_column(String(120))
    student_email: Mapped[str] = mapped_column(String(254), index=True)
    # Optional Idempotency-Key from the request. Unique, so a double submit
    # with the same key cannot create a second submission or a second mail.
    idempotency_key: Mapped[str | None] = mapped_column(String(255), unique=True, index=True)
    # sha256 of the request body, to catch the same key reused with new marks.
    request_hash: Mapped[str | None] = mapped_column(String(64))
    obtained_marks: Mapped[float] = mapped_column(Numeric(7, 2, asdecimal=False))
    total_marks: Mapped[float] = mapped_column(Numeric(7, 2, asdecimal=False))
    percentage: Mapped[float] = mapped_column(Numeric(5, 2, asdecimal=False))
    result: Mapped[str] = mapped_column(String(4), index=True)  # "pass" | "fail"
    # Snapshot of the threshold in force at grading time, so an old verdict
    # still makes sense after PASS_MARK_PERCENT changes.
    pass_mark_percent: Mapped[float] = mapped_column(Numeric(5, 2, asdecimal=False))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, index=True
    )

    notifications: Mapped[list["Notification"]] = relationship(
        back_populates="submission", cascade="all, delete-orphan"
    )

    @property
    def passed(self) -> bool:
        return self.result == "pass"

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return (
            f"Submission(id={self.id!r}, email={self.student_email!r}, "
            f"result={self.result!r}, percentage={self.percentage!r})"
        )


class Notification(Base):
    """One mail attempt for one job, written by the worker."""

    __tablename__ = "notifications"

    id: Mapped[int] = mapped_column(primary_key=True)
    submission_id: Mapped[int] = mapped_column(
        ForeignKey("submissions.id", ondelete="CASCADE"), index=True
    )
    job_id: Mapped[str] = mapped_column(String(36), unique=True, index=True)
    recipient: Mapped[str] = mapped_column(String(254))
    subject: Mapped[str] = mapped_column(String(255))
    body: Mapped[str] = mapped_column(Text)
    transport: Mapped[str] = mapped_column(String(16))  # "smtp" | "console"
    status: Mapped[str] = mapped_column(String(16), index=True)  # "sent" | "failed"
    error: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, index=True
    )

    submission: Mapped[Submission] = relationship(back_populates="notifications")

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return (
            f"Notification(id={self.id!r}, job_id={self.job_id!r}, "
            f"status={self.status!r}, transport={self.transport!r})"
        )
