"""Aggregate statistics over the graded submissions.

The numbers come from SQL aggregates, not from loading every row into Python, so
the endpoint stays cheap as the `submissions` table grows. An empty table is a
valid answer: zeros, and no average to report.

Percentages are rounded to two decimals with ROUND_HALF_UP, the same rule
`app/grading.py` uses, so the figures here always agree with the verdicts.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.models import Submission

TWO_PLACES = Decimal("0.01")
HUNDRED = Decimal(100)
PASS = "pass"


@dataclass(frozen=True)
class StatsSummary:
    """What the whole table adds up to."""

    total_submissions: int
    passes: int
    fails: int
    pass_rate_percent: float
    average_percentage: float
    highest_percentage: float | None
    lowest_percentage: float | None


def _two_places(value: Decimal) -> float:
    return float(value.quantize(TWO_PLACES, rounding=ROUND_HALF_UP))


def summarise(session: Session) -> StatsSummary:
    """Count the submissions and summarise their percentages."""
    total = session.scalar(select(func.count(Submission.id))) or 0
    passes = (
        session.scalar(
            select(func.count(Submission.id)).where(Submission.result == PASS)
        )
        or 0
    )
    average, highest, lowest = session.execute(
        select(
            func.avg(Submission.percentage),
            func.max(Submission.percentage),
            func.min(Submission.percentage),
        )
    ).one()

    pass_rate = (
        _two_places(Decimal(passes) / Decimal(total) * HUNDRED) if total else 0.0
    )
    return StatsSummary(
        total_submissions=total,
        passes=passes,
        fails=total - passes,
        pass_rate_percent=pass_rate,
        average_percentage=(
            _two_places(Decimal(str(average))) if average is not None else 0.0
        ),
        highest_percentage=float(highest) if highest is not None else None,
        lowest_percentage=float(lowest) if lowest is not None else None,
    )
