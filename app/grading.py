"""The pass/fail decision.

The percentage is rounded to two decimals (ROUND_HALF_UP) and the verdict uses
that same rounded number, so the figure in the mail can never disagree with the
verdict. Exactly 40.00% at a 40% pass mark is a pass.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP

TWO_PLACES = Decimal("0.01")
HUNDRED = Decimal(100)


@dataclass(frozen=True)
class Grade:
    obtained_marks: Decimal
    total_marks: Decimal
    percentage: Decimal
    passed: bool

    @property
    def result(self) -> str:
        return "pass" if self.passed else "fail"


def _to_decimal(value: object, label: str) -> Decimal:
    if isinstance(value, Decimal):
        return value
    if isinstance(value, bool):
        raise ValueError(f"{label} must be a number")
    try:
        return Decimal(str(value))
    except (InvalidOperation, ValueError):
        raise ValueError(f"{label} must be a number") from None


def evaluate(
    obtained_marks: object, total_marks: object, pass_mark_percent: object
) -> Grade:
    """Grade one submission.

    Raises ValueError when the marks cannot describe a real result.
    """
    obtained = _to_decimal(obtained_marks, "obtained_marks")
    total = _to_decimal(total_marks, "total_marks")
    threshold = _to_decimal(pass_mark_percent, "pass_mark_percent")

    if not obtained.is_finite() or not total.is_finite() or not threshold.is_finite():
        raise ValueError("marks must be finite numbers")
    if total <= 0:
        raise ValueError("total_marks must be greater than zero")
    if obtained < 0:
        raise ValueError("obtained_marks cannot be negative")
    if obtained > total:
        raise ValueError("obtained_marks cannot be greater than total_marks")

    percentage = (obtained / total * HUNDRED).quantize(TWO_PLACES, rounding=ROUND_HALF_UP)
    return Grade(
        obtained_marks=obtained,
        total_marks=total,
        percentage=percentage,
        passed=percentage >= threshold,
    )


def format_marks(value: Decimal | float) -> str:
    """Format a mark the way the mail should show it: 78 not 78.00, 78.5 not 78.50."""
    number = Decimal(str(value))
    if number == number.to_integral_value():
        return f"{int(number)}"
    return f"{number.normalize():f}"
