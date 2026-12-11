"""Composing and sending the result mail.

If SMTP_HOST is set the mail goes out over SMTP (STARTTLS by default, SSL for
port 465). Otherwise it is printed to the console, which keeps the project
runnable with zero credentials and is the path the demo uses. Both transports
return the same DeliveryResult, so the worker does not care which one ran.
"""

from __future__ import annotations

import logging
import smtplib
from dataclasses import dataclass
from email.message import EmailMessage

from app.config import Settings
from app.grading import format_marks
from app.queue_store import Job

logger = logging.getLogger(__name__)

SEPARATOR = "-" * 72


@dataclass(frozen=True)
class DeliveryResult:
    transport: str  # "smtp" | "console"
    status: str  # "sent" | "failed"
    error: str | None = None

    @property
    def ok(self) -> bool:
        return self.status == "sent"


def display_name(job: Job) -> str:
    """What to call the student: their name, else the part before the @."""
    if job.student_name:
        return job.student_name.strip()
    local_part = job.recipient.split("@", 1)[0]
    return local_part or "there"


def build_message(job: Job, settings: Settings) -> tuple[str, str]:
    """Return (subject, body) for a job."""
    name = display_name(job)
    score = f"{format_marks(job.obtained_marks)} / {format_marks(job.total_marks)}"
    percentage = f"{job.percentage:.2f}%"
    pass_mark = f"{settings.pass_mark_percent:.2f}%"
    marks_block = (
        f"  Score:      {score}\n"
        f"  Percentage: {percentage}\n"
        f"  Pass mark:  {pass_mark}\n"
    )

    if job.result == "pass":
        subject = f"Congratulations, {name}! You passed"
        body = (
            f"Hi {name},\n\n"
            "Congratulations! You passed.\n\n"
            f"{marks_block}\n"
            "Your result has been recorded. Well done.\n\n"
            "- Marks Notifier\n"
        )
        return subject, body

    subject = f"Unfortunately, {name}, you did not pass"
    shortfall = settings.pass_mark_percent - job.percentage
    shortfall_line = ""
    if shortfall > 0:
        shortfall_line = (
            f"You were {shortfall:.2f} percentage points short of the pass mark.\n\n"
        )
    body = (
        f"Hi {name},\n\n"
        "Unfortunately, you did not pass this time.\n\n"
        f"{marks_block}\n"
        f"{shortfall_line}"
        "Your result has been recorded. Please talk to your instructor about "
        "the next attempt.\n\n"
        "- Marks Notifier\n"
    )
    return subject, body


class Mailer:
    """Sends one mail, over SMTP when configured, otherwise to the console."""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings

    @property
    def transport(self) -> str:
        return "smtp" if self.settings.smtp_configured else "console"

    def send(self, *, to: str, subject: str, body: str) -> DeliveryResult:
        if self.settings.smtp_configured:
            return self._send_smtp(to=to, subject=subject, body=body)
        return self._send_console(to=to, subject=subject, body=body)

    def _send_console(self, *, to: str, subject: str, body: str) -> DeliveryResult:
        print(
            "\n".join(
                [
                    SEPARATOR,
                    f"[console mailer] to: {to}",
                    f"Subject: {subject}",
                    "",
                    body.rstrip("\n"),
                    SEPARATOR,
                ]
            ),
            flush=True,
        )
        logger.info("mail printed to the console for %s: %s", to, subject)
        return DeliveryResult(transport="console", status="sent")

    def _send_smtp(self, *, to: str, subject: str, body: str) -> DeliveryResult:
        settings = self.settings
        message = EmailMessage()
        message["From"] = settings.mail_from
        message["To"] = to
        message["Subject"] = subject
        message.set_content(body)

        try:
            if settings.smtp_use_ssl:
                client: smtplib.SMTP = smtplib.SMTP_SSL(
                    settings.smtp_host,
                    settings.smtp_port,
                    timeout=settings.smtp_timeout_seconds,
                )
            else:
                client = smtplib.SMTP(
                    settings.smtp_host,
                    settings.smtp_port,
                    timeout=settings.smtp_timeout_seconds,
                )
            with client:
                client.ehlo()
                if settings.smtp_use_tls and not settings.smtp_use_ssl:
                    client.starttls()
                    client.ehlo()
                if settings.smtp_username:
                    client.login(settings.smtp_username, settings.smtp_password or "")
                client.send_message(message)
        except (smtplib.SMTPException, OSError) as exc:
            error = f"{type(exc).__name__}: {exc}"
            logger.error("SMTP send to %s failed: %s", to, error)
            return DeliveryResult(transport="smtp", status="failed", error=error)

        logger.info("mail sent over SMTP to %s: %s", to, subject)
        return DeliveryResult(transport="smtp", status="sent")
