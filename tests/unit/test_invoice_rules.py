import uuid
from datetime import UTC, datetime
from decimal import Decimal

import pytest

from faas_billing.domain.errors import ValidationFailedError
from faas_billing.domain.models import EventData
from faas_billing.reports.invoice import (
    Month,
    event_hash_line,
    line_id,
    parse_line_id,
    parse_period,
)

NOW = datetime(2026, 11, 29, 12, 0, tzinfo=UTC)
PLAN = uuid.UUID("0c9d7e11-6a2b-4c3d-8e4f-5a6b7c8d9e0f")


@pytest.mark.parametrize(
    ("period", "expected"),
    [("current", Month(2026, 11)), ("2026-10", Month(2026, 10)), ("2026-11", Month(2026, 11)),
     ("1999-01", Month(1999, 1))],
)  # fmt: skip
def test_parse_period(period: str, expected: Month) -> None:
    assert parse_period(period, NOW) == expected


@pytest.mark.parametrize("period", ["2026-13", "2026-1", "26-10", "2026/10", "", "now"])
def test_bad_period_format(period: str) -> None:
    with pytest.raises(ValidationFailedError, match="YYYY-MM") as caught:
        parse_period(period, NOW)
    assert caught.value.field == "period"


def test_future_month_is_rejected() -> None:
    with pytest.raises(ValidationFailedError, match="в будущем"):
        parse_period("2026-12", NOW)


def test_month_bounds() -> None:
    december = Month(2026, 12)

    assert december.label == "2026-12"
    assert december.start == datetime(2026, 12, 1, tzinfo=UTC)
    assert december.end == datetime(2027, 1, 1, tzinfo=UTC)


def test_line_id_roundtrip() -> None:
    value = line_id(PLAN, 3, "memory")

    assert value == "0c9d7e11-6a2b-4c3d-8e4f-5a6b7c8d9e0f-v3-memory"
    assert parse_line_id(value) == (PLAN, 3, "memory")


@pytest.mark.parametrize(
    "value",
    [
        "0c9d7e11-v3-memory",  # короткий префикс не принимается: id строки — полный UUID
        "0c9d7e11-6a2b-4c3d-8e4f-5a6b7c8d9e0f-v3-free_tier",
        "0c9d7e11-6a2b-4c3d-8e4f-5a6b7c8d9e0f-v0-calls",
        "0c9d7e11-6a2b-4c3d-8e4f-5a6b7c8d9e0f-calls",
        "",
    ],
)
def test_bad_line_id(value: str) -> None:
    assert parse_line_id(value) is None


def test_event_hash_line_format() -> None:
    event = EventData(
        invocation_id="b02c7e10",
        start_ts=datetime(2026, 10, 28, 13, 30, 1, 540000, tzinfo=UTC),
        duration_ms=455,
        init_ms=320,
        memory_mb=512,
        vcpu=Decimal("0.5"),
        status="ok",
    )

    assert event_hash_line(PLAN, event) == (
        b"0c9d7e11-6a2b-4c3d-8e4f-5a6b7c8d9e0f|b02c7e10|2026-10-28T13:30:01.540Z"
        b"|455|320|512|0.500|ok\n"
    )
