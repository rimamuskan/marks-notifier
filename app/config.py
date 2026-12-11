"""Settings, read from environment variables.

Defaults are picked so a fresh clone runs with no configuration at all: SQLite
on disk, a 40% pass mark, and a mailer that prints to the console until SMTP
details are supplied.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Mapping

DEFAULT_DATABASE_URL = "sqlite:///./data/marks.db"
DEFAULT_QUEUE_FILE = "./data/queue.json"
DEFAULT_PASS_MARK_PERCENT = 40.0
DEFAULT_RECIPIENT_EMAIL = "student@example.com"
DEFAULT_MAIL_FROM = "no-reply@marks-notifier.local"
DEFAULT_WORKER_RETRY_BASE_SECONDS = 5.0
DEFAULT_WORKER_RETRY_MAX_SECONDS = 300.0


class ConfigError(ValueError):
    """An environment value is present but cannot be used."""


def _raw(env: Mapping[str, str], name: str) -> str | None:
    value = env.get(name)
    if value is None:
        return None
    value = value.strip()
    return value or None


def _as_str(env: Mapping[str, str], name: str, default: str) -> str:
    return _raw(env, name) or default


def _as_optional_str(env: Mapping[str, str], name: str) -> str | None:
    return _raw(env, name)


def _as_int(env: Mapping[str, str], name: str, default: int) -> int:
    raw = _raw(env, name)
    if raw is None:
        return default
    try:
        return int(raw)
    except ValueError:
        raise ConfigError(f"{name} must be a whole number, got {raw!r}") from None


def _as_float(env: Mapping[str, str], name: str, default: float) -> float:
    raw = _raw(env, name)
    if raw is None:
        return default
    try:
        return float(raw)
    except ValueError:
        raise ConfigError(f"{name} must be a number, got {raw!r}") from None


def _as_bool(env: Mapping[str, str], name: str, default: bool) -> bool:
    raw = _raw(env, name)
    if raw is None:
        return default
    lowered = raw.lower()
    if lowered in {"1", "true", "yes", "on"}:
        return True
    if lowered in {"0", "false", "no", "off"}:
        return False
    raise ConfigError(f"{name} must be true or false, got {raw!r}")


@dataclass(frozen=True)
class Settings:
    """Immutable settings shared by the web server and the worker."""

    database_url: str = DEFAULT_DATABASE_URL
    queue_file: Path = Path(DEFAULT_QUEUE_FILE)
    pass_mark_percent: float = DEFAULT_PASS_MARK_PERCENT
    worker_poll_seconds: float = 2.0
    worker_max_attempts: int = 3
    worker_stale_seconds: float = 300.0
    # A failed send goes back to the queue after base * 2**(attempts-1) seconds,
    # capped at the max. Attempts are counted per job.
    worker_retry_base_seconds: float = DEFAULT_WORKER_RETRY_BASE_SECONDS
    worker_retry_max_seconds: float = DEFAULT_WORKER_RETRY_MAX_SECONDS
    default_recipient_email: str = DEFAULT_RECIPIENT_EMAIL
    mail_from: str = DEFAULT_MAIL_FROM
    smtp_host: str | None = None
    smtp_port: int = 587
    smtp_username: str | None = None
    smtp_password: str | None = None
    smtp_use_tls: bool = True
    smtp_use_ssl: bool = False
    smtp_timeout_seconds: float = 10.0

    def __post_init__(self) -> None:
        if not 0 <= self.pass_mark_percent <= 100:
            raise ConfigError(
                f"PASS_MARK_PERCENT must be between 0 and 100, got {self.pass_mark_percent}"
            )
        if self.worker_max_attempts < 1:
            raise ConfigError("WORKER_MAX_ATTEMPTS must be at least 1")
        if self.worker_poll_seconds <= 0:
            raise ConfigError("WORKER_POLL_SECONDS must be greater than 0")
        if self.worker_stale_seconds < 0:
            raise ConfigError("WORKER_STALE_SECONDS cannot be negative")
        if self.worker_retry_base_seconds <= 0:
            raise ConfigError("WORKER_RETRY_BASE_SECONDS must be greater than 0")
        if self.worker_retry_max_seconds < self.worker_retry_base_seconds:
            raise ConfigError(
                "WORKER_RETRY_MAX_SECONDS cannot be smaller than WORKER_RETRY_BASE_SECONDS"
            )
        if self.smtp_use_ssl and self.smtp_use_tls:
            raise ConfigError(
                "SMTP_USE_SSL and SMTP_USE_TLS cannot both be true; "
                "port 465 uses SSL, port 587 uses STARTTLS"
            )
        if not 0 < self.smtp_port < 65536:
            raise ConfigError(f"SMTP_PORT must be a valid port, got {self.smtp_port}")

    @property
    def smtp_configured(self) -> bool:
        """True when mails should go out over SMTP instead of the console."""
        return bool(self.smtp_host)

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> "Settings":
        source = os.environ if env is None else env
        smtp_username = _as_optional_str(source, "SMTP_USERNAME")
        return cls(
            database_url=_as_str(source, "DATABASE_URL", DEFAULT_DATABASE_URL),
            queue_file=Path(_as_str(source, "QUEUE_FILE", DEFAULT_QUEUE_FILE)).expanduser(),
            pass_mark_percent=_as_float(
                source, "PASS_MARK_PERCENT", DEFAULT_PASS_MARK_PERCENT
            ),
            worker_poll_seconds=_as_float(source, "WORKER_POLL_SECONDS", 2.0),
            worker_max_attempts=_as_int(source, "WORKER_MAX_ATTEMPTS", 3),
            worker_stale_seconds=_as_float(source, "WORKER_STALE_SECONDS", 300.0),
            worker_retry_base_seconds=_as_float(
                source, "WORKER_RETRY_BASE_SECONDS", DEFAULT_WORKER_RETRY_BASE_SECONDS
            ),
            worker_retry_max_seconds=_as_float(
                source, "WORKER_RETRY_MAX_SECONDS", DEFAULT_WORKER_RETRY_MAX_SECONDS
            ),
            default_recipient_email=_as_str(
                source, "DEFAULT_RECIPIENT_EMAIL", DEFAULT_RECIPIENT_EMAIL
            ),
            mail_from=_raw(source, "MAIL_FROM") or smtp_username or DEFAULT_MAIL_FROM,
            smtp_host=_as_optional_str(source, "SMTP_HOST"),
            smtp_port=_as_int(source, "SMTP_PORT", 587),
            smtp_username=smtp_username,
            smtp_password=_as_optional_str(source, "SMTP_PASSWORD"),
            smtp_use_tls=_as_bool(source, "SMTP_USE_TLS", True),
            smtp_use_ssl=_as_bool(source, "SMTP_USE_SSL", False),
            smtp_timeout_seconds=_as_float(source, "SMTP_TIMEOUT_SECONDS", 10.0),
        )
