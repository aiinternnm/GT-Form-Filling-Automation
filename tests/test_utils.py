from __future__ import annotations

import pytest

from processing.utils import (
    normalize_gt,
    parse_money,
    parse_number,
    parse_percent,
    stable_hash,
    status_normalize,
)


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("3,499", 3499),
        ("₹ 3,499.00", 3499),
        ("Rs. 1,550", 1550),
        ("INR 948,750", 948750),
        ("", None),
        (None, None),
    ],
)
def test_parse_money(raw, expected):
    assert parse_money(raw) == expected


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("35%", 35),
        ("35.0 %", 35.0),
        ("0", 0),
        ("", None),
    ],
)
def test_parse_percent(raw, expected):
    assert parse_percent(raw) == expected


def test_parse_number_handles_indian_grouping():
    assert parse_number("1,00,000") == 100000
    assert parse_number("1,000.5") == 1000.5


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("gt161026a2r", "GT161026A2R"),
        ("GT161026A2T", "GT161026A2T"),
        ("not-a-gt", "NOT-A-GT"),
        (None, None),
    ],
)
def test_normalize_gt(raw, expected):
    assert normalize_gt(raw) == expected


def test_status_normalize():
    assert status_normalize("auto-approved") == "Auto-approved"
    assert status_normalize("PENDING APPROVAL") == "Pending approval"
    assert status_normalize("unknown-status") == "Unknown"


def test_stable_hash_is_deterministic():
    first = stable_hash("sri globus|GT161026A2R")
    assert first == stable_hash("sri globus|GT161026A2R")
    assert len(first) == 64
    assert first != stable_hash("sri globus|GT161026A2T")
