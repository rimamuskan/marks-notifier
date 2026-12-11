"""queue.json: a small, crash-safe job queue backed by one JSON file.

Why a file instead of Redis or Celery? Because the brief says the worker picks
the job out of queue.json. The file is still safe with one web server and one
or more workers running at the same time:

* every read-modify-write happens while holding an exclusive ``flock`` on
  ``queue.json.lock``, so two workers cannot claim the same job;
* writes go to a temp file in the same directory and are moved into place with
  ``os.replace``, which is atomic on POSIX, so a crash never leaves a
  half-written queue;
* a claimed job keeps its whole payload, so a worker that dies mid-send leaves
  a ``processing`` job that ``reclaim_stale`` hands back to the queue;
* a failed send is retried with exponential backoff (``next_attempt_at``), and
  a job that runs out of attempts moves to the dead-letter list inside the same
  file, where an operator can look at it and requeue it.

Delivery is at-least-once: if the process dies after SMTP accepted the mail but
before the job was marked done, that mail can go out twice. For a marks
notification a duplicate is better than a student never hearing back.

``flock`` is POSIX only. On Windows this module would need ``msvcrt.locking``.
"""

from __future__ import annotations

import fcntl
import json
import os
import time
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterator

QUEUE_VERSION = 2
JOB_STATUSES = ("pending", "processing", "done", "failed")


class QueueError(RuntimeError):
    """The queue file is missing a job, malformed, or cannot be written."""


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _iso(timestamp: float) -> str:
    return (
        datetime.fromtimestamp(timestamp, tz=timezone.utc)
        .isoformat()
        .replace("+00:00", "Z")
    )


def _epoch(iso_timestamp: str | None) -> float | None:
    if not iso_timestamp:
        return None
    try:
        return datetime.fromisoformat(iso_timestamp.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


@dataclass
class Job:
    """One mail to send. Self-contained: the worker needs nothing else."""

    id: str
    submission_id: int
    recipient: str
    result: str
    obtained_marks: float
    total_marks: float
    percentage: float
    student_name: str | None = None
    status: str = "pending"
    attempts: int = 0
    created_at: str = field(default_factory=now_iso)
    claimed_at: str | None = None
    completed_at: str | None = None
    next_attempt_at: str | None = None
    dead_lettered_at: str | None = None
    last_error: str | None = None
    notification_id: int | None = None

    @property
    def is_dead_letter(self) -> bool:
        return self.dead_lettered_at is not None

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, raw: dict) -> "Job":
        try:
            return cls(
                id=str(raw["id"]),
                submission_id=int(raw["submission_id"]),
                recipient=str(raw["recipient"]),
                result=str(raw["result"]),
                obtained_marks=float(raw["obtained_marks"]),
                total_marks=float(raw["total_marks"]),
                percentage=float(raw["percentage"]),
                student_name=raw.get("student_name"),
                status=str(raw.get("status") or "pending"),
                attempts=int(raw.get("attempts") or 0),
                created_at=str(raw.get("created_at") or now_iso()),
                claimed_at=raw.get("claimed_at"),
                completed_at=raw.get("completed_at"),
                next_attempt_at=raw.get("next_attempt_at"),
                dead_lettered_at=raw.get("dead_lettered_at"),
                last_error=raw.get("last_error"),
                notification_id=raw.get("notification_id"),
            )
        except (KeyError, TypeError, ValueError) as exc:
            raise QueueError(f"malformed job entry in the queue file: {raw!r}") from exc


class QueueStore:
    """Read and write queue.json under an exclusive lock."""

    def __init__(
        self,
        path: str | Path,
        *,
        max_attempts: int = 3,
        retry_base_seconds: float = 5.0,
        retry_max_seconds: float = 300.0,
    ) -> None:
        self.path = Path(path).expanduser()
        self.lock_path = self.path.with_name(self.path.name + ".lock")
        self.max_attempts = max(1, int(max_attempts))
        self.retry_base_seconds = max(0.0, float(retry_base_seconds))
        self.retry_max_seconds = max(self.retry_base_seconds, float(retry_max_seconds))

    # -- retry policy ----------------------------------------------------

    def backoff_seconds(self, attempts: int) -> float:
        """Delay before the next try: base, 2x base, 4x base, ... capped."""
        if attempts <= 0:
            return 0.0
        delay = self.retry_base_seconds * (2 ** (attempts - 1))
        return min(delay, self.retry_max_seconds)

    # -- public API ------------------------------------------------------

    def enqueue(self, job: Job) -> Job:
        """Append a pending job. Raises if that job id is already queued."""
        with self._locked():
            data = self._read()
            if any(entry.get("id") == job.id for entry in data["jobs"]) or any(
                entry.get("id") == job.id for entry in data["dead_letters"]
            ):
                raise QueueError(f"job {job.id} is already in the queue")
            data["jobs"].append(job.to_dict())
            self._write(data)
        return job

    def claim_next(self, *, now: float | None = None) -> Job | None:
        """Mark the oldest ready pending job as processing and return it.

        Jobs waiting out a retry backoff are skipped until ``next_attempt_at``.
        """
        current = time.time() if now is None else now
        with self._locked():
            data = self._read()
            for entry in data["jobs"]:
                if entry.get("status") != "pending":
                    continue
                ready_at = _epoch(entry.get("next_attempt_at"))
                if ready_at is not None and ready_at > current:
                    continue
                entry["status"] = "processing"
                entry["attempts"] = int(entry.get("attempts") or 0) + 1
                entry["claimed_at"] = now_iso()
                entry["last_error"] = None
                entry["next_attempt_at"] = None
                self._write(data)
                return Job.from_dict(entry)
        return None

    def complete(self, job_id: str, *, notification_id: int | None = None) -> Job:
        """Mark a job done."""
        with self._locked():
            data = self._read()
            entry = self._find(data, job_id)
            entry["status"] = "done"
            entry["completed_at"] = now_iso()
            entry["last_error"] = None
            entry["next_attempt_at"] = None
            if notification_id is not None:
                entry["notification_id"] = notification_id
            self._write(data)
            return Job.from_dict(entry)

    def fail(self, job_id: str, error: str, *, now: float | None = None) -> Job:
        """Record a failed attempt.

        Back to pending with a backoff delay while attempts remain, otherwise
        into the dead-letter list.
        """
        current = time.time() if now is None else now
        with self._locked():
            data = self._read()
            entry = self._find(data, job_id)
            attempts = int(entry.get("attempts") or 0)
            entry["last_error"] = error
            if attempts >= self.max_attempts:
                entry["status"] = "failed"
                entry["completed_at"] = now_iso()
                entry["next_attempt_at"] = None
                entry["dead_lettered_at"] = now_iso()
                data["jobs"].remove(entry)
                data["dead_letters"].append(entry)
            else:
                entry["status"] = "pending"
                entry["claimed_at"] = None
                entry["next_attempt_at"] = _iso(current + self.backoff_seconds(attempts))
            self._write(data)
            return Job.from_dict(entry)

    def reclaim_stale(self, older_than_seconds: float) -> int:
        """Return jobs stuck in 'processing' to the queue. Returns how many."""
        if older_than_seconds <= 0:
            return 0
        cutoff = time.time() - older_than_seconds
        reclaimed = 0
        with self._locked():
            data = self._read()
            changed = False
            for entry in data["jobs"]:
                if entry.get("status") != "processing":
                    continue
                claimed = _epoch(entry.get("claimed_at"))
                if claimed is None or claimed <= cutoff:
                    entry["status"] = "pending"
                    entry["claimed_at"] = None
                    entry["next_attempt_at"] = None
                    entry["last_error"] = "reclaimed after the worker went quiet"
                    reclaimed += 1
                    changed = True
            if changed:
                self._write(data)
        return reclaimed

    def requeue_dead_letter(self, job_id: str) -> Job:
        """Move a dead-lettered job back to pending with a fresh attempt budget."""
        with self._locked():
            data = self._read()
            entry = self._find(data, job_id, include_dead_letters=True)
            if entry not in data["dead_letters"]:
                raise QueueError(f"job {job_id} is not in the dead-letter queue")
            data["dead_letters"].remove(entry)
            entry["status"] = "pending"
            entry["attempts"] = 0
            entry["claimed_at"] = None
            entry["completed_at"] = None
            entry["next_attempt_at"] = None
            entry["dead_lettered_at"] = None
            data["jobs"].append(entry)
            self._write(data)
            return Job.from_dict(entry)

    def get(self, job_id: str) -> Job | None:
        with self._locked():
            data = self._read()
            for entry in list(data["jobs"]) + list(data["dead_letters"]):
                if entry.get("id") == job_id:
                    return Job.from_dict(entry)
        return None

    def list_jobs(self, *, status: str | None = None) -> list[Job]:
        with self._locked():
            data = self._read()
            jobs = [Job.from_dict(entry) for entry in data["jobs"]]
        if status is None:
            return jobs
        return [job for job in jobs if job.status == status]

    def dead_letters(self) -> list[Job]:
        with self._locked():
            data = self._read()
            return [Job.from_dict(entry) for entry in data["dead_letters"]]

    def counts(self) -> dict[str, int]:
        with self._locked():
            data = self._read()
            counts = {status: 0 for status in JOB_STATUSES}
            for entry in data["jobs"]:
                status = entry.get("status")
                if status in counts:
                    counts[status] += 1
            counts["dead_letters"] = len(data["dead_letters"])
            counts["total"] = len(data["jobs"])
        return counts

    def seconds_until_next_job(self, *, now: float | None = None) -> float | None:
        """How long until a pending job is ready, or None when none are waiting."""
        current = time.time() if now is None else now
        with self._locked():
            data = self._read()
            delays = []
            for entry in data["jobs"]:
                if entry.get("status") != "pending":
                    continue
                ready_at = _epoch(entry.get("next_attempt_at"))
                delays.append(0.0 if ready_at is None else max(0.0, ready_at - current))
        return min(delays) if delays else None

    # -- internals -------------------------------------------------------

    @contextmanager
    def _locked(self) -> Iterator[None]:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with open(self.lock_path, "a+", encoding="utf-8") as lock_handle:
            fcntl.flock(lock_handle.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(lock_handle.fileno(), fcntl.LOCK_UN)

    def _read(self) -> dict:
        if not self.path.exists():
            return {"version": QUEUE_VERSION, "jobs": [], "dead_letters": []}
        text = self.path.read_text(encoding="utf-8").strip()
        if not text:
            return {"version": QUEUE_VERSION, "jobs": [], "dead_letters": []}
        try:
            data = json.loads(text)
        except json.JSONDecodeError as exc:
            raise QueueError(f"{self.path} is not valid JSON: {exc}") from exc
        if not isinstance(data, dict) or not isinstance(data.get("jobs"), list):
            raise QueueError(
                f"{self.path} is not a queue file (expected an object with a 'jobs' list)"
            )
        data.setdefault("version", QUEUE_VERSION)
        data.setdefault("dead_letters", [])
        if not isinstance(data["dead_letters"], list):
            raise QueueError(f"{self.path}: 'dead_letters' must be a list")
        return data

    def _write(self, data: dict) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temp_path = self.path.with_name(f".{self.path.name}.{os.getpid()}.tmp")
        payload = json.dumps(data, indent=2) + "\n"
        with open(temp_path, "w", encoding="utf-8") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp_path, self.path)

    def _find(self, data: dict, job_id: str, *, include_dead_letters: bool = False) -> dict:
        for entry in data["jobs"]:
            if entry.get("id") == job_id:
                return entry
        if include_dead_letters:
            for entry in data["dead_letters"]:
                if entry.get("id") == job_id:
                    return entry
        raise QueueError(f"job {job_id} is not in the queue")
