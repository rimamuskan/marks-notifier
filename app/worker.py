"""Worker server: drains queue.json and sends the result mails.

Run it as its own process, next to the web server:

    python -m app.worker              # loop forever, poll every WORKER_POLL_SECONDS
    python -m app.worker --once       # drain what is queued, then exit
    python -m app.worker --idle-timeout 60

One loop is: claim the oldest pending job (which flips it to "processing" in
queue.json), build the mail, send it, record the attempt in the database, then
mark the job done, or requeue it if the send failed.
"""

from __future__ import annotations

import argparse
import logging
import signal
import time
from dataclasses import replace
from typing import Callable

from sqlalchemy import select

from app.config import ConfigError, Settings
from app.db import init_db, make_engine, make_session_factory
from app.mailer import DeliveryResult, Mailer, build_message
from app.models import Notification
from app.queue_store import Job, QueueError, QueueStore

logger = logging.getLogger("app.worker")


class Worker:
    """Claims jobs from the queue and sends one mail per job."""

    def __init__(
        self,
        settings: Settings,
        *,
        queue: QueueStore | None = None,
        mailer: Mailer | None = None,
        session_factory=None,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self.settings = settings
        self.queue = queue or QueueStore(
            settings.queue_file,
            max_attempts=settings.worker_max_attempts,
            retry_base_seconds=settings.worker_retry_base_seconds,
            retry_max_seconds=settings.worker_retry_max_seconds,
        )
        self.mailer = mailer or Mailer(settings)
        self._sleep = sleep
        self._stop = False
        if session_factory is None:
            engine = make_engine(settings.database_url)
            init_db(engine)
            session_factory = make_session_factory(engine)
        self.session_factory = session_factory

    # -- one job ---------------------------------------------------------

    def process_one(self) -> bool:
        """Claim and handle a single job. False when the queue had nothing pending."""
        job = self.queue.claim_next()
        if job is None:
            return False

        subject, body = build_message(job, self.settings)
        logger.info(
            "job %s: %s (%s/%s, %.2f%%) -> %s",
            job.id,
            job.result,
            job.obtained_marks,
            job.total_marks,
            job.percentage,
            job.recipient,
        )
        delivery = self.mailer.send(to=job.recipient, subject=subject, body=body)
        notification_id = self._record_attempt(job, subject, body, delivery)

        if delivery.ok:
            self.queue.complete(job.id, notification_id=notification_id)
            logger.info("job %s done via %s", job.id, delivery.transport)
        else:
            updated = self.queue.fail(job.id, delivery.error or "send failed")
            if updated.status == "failed":
                logger.error(
                    "job %s moved to the dead-letter queue after %d attempt(s): %s",
                    job.id,
                    updated.attempts,
                    updated.last_error,
                )
            else:
                logger.warning(
                    "job %s failed (%s); retry %d of %d in %.1fs",
                    job.id,
                    updated.last_error,
                    updated.attempts + 1,
                    self.queue.max_attempts,
                    self.queue.backoff_seconds(updated.attempts),
                )
        return True

    def _record_attempt(
        self, job: Job, subject: str, body: str, delivery: DeliveryResult
    ) -> int | None:
        """Write the attempt to the notifications table. Returns its row id."""
        try:
            with self.session_factory() as session:
                note = session.scalar(select(Notification).where(Notification.job_id == job.id))
                if note is None:
                    note = Notification(
                        job_id=job.id,
                        submission_id=job.submission_id,
                        recipient=job.recipient,
                        subject=subject,
                        body=body,
                        transport=delivery.transport,
                        status=delivery.status,
                        error=delivery.error,
                    )
                    session.add(note)
                else:
                    note.recipient = job.recipient
                    note.subject = subject
                    note.body = body
                    note.transport = delivery.transport
                    note.status = delivery.status
                    note.error = delivery.error
                session.commit()
                return note.id
        except Exception:  # noqa: BLE001 - the mail already went out; never lose the job over bookkeeping
            logger.exception("could not record the notification for job %s", job.id)
            return None

    # -- the loop --------------------------------------------------------

    def stop(self) -> None:
        self._stop = True

    def run(
        self,
        *,
        once: bool = False,
        max_jobs: int | None = None,
        poll_seconds: float | None = None,
        idle_timeout: float | None = None,
    ) -> int:
        """Process jobs until the queue is empty (once), max_jobs, or stopped."""
        poll = self.settings.worker_poll_seconds if poll_seconds is None else poll_seconds
        if poll <= 0:
            raise ValueError("poll_seconds must be greater than zero")

        reclaimed = self.queue.reclaim_stale(self.settings.worker_stale_seconds)
        if reclaimed:
            logger.info("reclaimed %d stale job(s) from an earlier worker", reclaimed)

        processed = 0
        idle_since: float | None = None
        while not self._stop:
            if self.process_one():
                processed += 1
                idle_since = None
                if max_jobs is not None and processed >= max_jobs:
                    break
                continue
            if once:
                break
            if idle_timeout is not None:
                now = time.monotonic()
                idle_since = now if idle_since is None else idle_since
                if now - idle_since >= idle_timeout:
                    logger.info("no jobs for %.0fs, exiting", idle_timeout)
                    break
            # If the only pending jobs are waiting out a retry backoff, sleep
            # no longer than needed instead of spinning.
            ready_in = self.queue.seconds_until_next_job()
            self._sleep(poll if ready_in is None else min(poll, max(ready_in, 0.05)))
        return processed


def build_worker(settings: Settings) -> Worker:
    """Worker wired to the configured database and queue file."""
    engine = make_engine(settings.database_url)
    init_db(engine)
    return Worker(
        settings,
        queue=QueueStore(
            settings.queue_file,
            max_attempts=settings.worker_max_attempts,
            retry_base_seconds=settings.worker_retry_base_seconds,
            retry_max_seconds=settings.worker_retry_max_seconds,
        ),
        session_factory=make_session_factory(engine),
    )


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="python -m app.worker",
        description="Send the result mails queued by the web server.",
    )
    parser.add_argument(
        "--once",
        action="store_true",
        help="drain the queue and exit (used by the demo and by cron)",
    )
    parser.add_argument(
        "--max-jobs", type=int, default=None, help="stop after this many jobs"
    )
    parser.add_argument(
        "--poll", type=float, default=None, help="seconds between polls when idle"
    )
    parser.add_argument(
        "--idle-timeout",
        type=float,
        default=None,
        help="exit after this many idle seconds",
    )
    parser.add_argument(
        "--reclaim-after",
        type=float,
        default=None,
        help="hand back jobs stuck in 'processing' for this many seconds (0 disables)",
    )
    parser.add_argument("--log-level", default="INFO", help="DEBUG, INFO, WARNING, ...")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    logging.basicConfig(
        level=getattr(logging, str(args.log_level).upper(), logging.INFO),
        format="%(asctime)s %(levelname)-8s %(name)s: %(message)s",
    )
    try:
        settings = Settings.from_env()
    except ConfigError as exc:
        logger.error("configuration problem: %s", exc)
        return 2
    if args.reclaim_after is not None:
        settings = replace(settings, worker_stale_seconds=args.reclaim_after)

    worker = build_worker(settings)

    def _handle_signal(signum, _frame):  # type: ignore[no-untyped-def]
        logger.info("received signal %s, finishing the current job then exiting", signum)
        worker.stop()

    signal.signal(signal.SIGINT, _handle_signal)
    signal.signal(signal.SIGTERM, _handle_signal)

    logger.info(
        "worker started: queue=%s database=%s mailer=%s",
        settings.queue_file,
        settings.database_url,
        worker.mailer.transport,
    )
    try:
        processed = worker.run(
            once=args.once,
            max_jobs=args.max_jobs,
            poll_seconds=args.poll,
            idle_timeout=args.idle_timeout,
        )
    except QueueError as exc:
        logger.error("queue problem: %s", exc)
        return 1
    logger.info("worker finished: %d job(s) processed", processed)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
