"""The pass/fail rule."""

from __future__ import annotations

from decimal import Decimal

import pytest

from app.grading import evaluate, format_marks


@pytest.mark.parametrize(
    ("obtained", "total", "percentage", "passed"),
    [
        (78, 100, "78.00", True),
        (40, 100, "40.00", True),  # exactly on the pass mark passes
        (39.99, 100, "39.99", False),
        (0, 100, "0.00", False),
        (100, 100, "100.00", True),
        (12, 30, "40.00", True),
        (11, 30, "36.67", False),
        (1, 3, "33.33", False),
        (2, 3, "66.67", True),
    ],
)
def test_grades(obtained, total, percentage, passed):
    grade = evaluate(obtained, total, 40)
    assert grade.percentage == Decimal(percentage)
    assert grade.passed is passed
    assert grade.result == ("pass" if passed else "fail")


def test_percentage_is_rounded_before_the_verdict():
    # 39.995% rounds to 40.00%, so the student passes and the mail agrees.
    grade = evaluate(Decimal("39.995"), 100, 40)
    assert grade.percentage == Decimal("40.00")
    assert grade.passed is True


def test_custom_pass_mark():
    assert evaluate(50, 100, 60).passed is False
    assert evaluate(60, 100, 60).passed is True
    assert evaluate(0, 100, 0).passed is True


@pytest.mark.parametrize(
    ("obtained", "total"),
    [(-1, 100), (101, 100), (5, 0), (5, -10)],
)
def test_impossible_marks_are_rejected(obtained, total):
    with pytest.raises(ValueError):
        evaluate(obtained, total, 40)


def test_non_numeric_marks_are_rejected():
    with pytest.raises(ValueError):
        evaluate("eighty", 100, 40)


def test_format_marks():
    assert format_marks(78.0) == "78"
    assert format_marks(Decimal("78.50")) == "78.5"
    assert format_marks(Decimal("100")) == "100"
