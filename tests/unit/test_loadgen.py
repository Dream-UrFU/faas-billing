from collections import Counter
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from faas_billing.domain.timeutil import parse_iso
from faas_billing.loadgen.generator import LoadConfig, expected_outcome, generate
from faas_billing.loadgen.runner import LOADGEN_TARIFF
from faas_billing.pricing import Usage, rate

NOW = datetime(2026, 11, 29, 12, 0, tzinfo=UTC)
CONFIG = LoadConfig(
    events=2000,
    functions=3,
    cold_ratio=0.2,
    dup_ratio=0.1,
    conflict_ratio=0.03,
    late_ratio=0.1,
    invalid_ratio=0.03,
    seed=7,
)


def test_same_seed_gives_same_stream() -> None:
    assert generate(CONFIG, NOW) == generate(CONFIG, NOW)


def test_other_seed_gives_other_stream() -> None:
    other = LoadConfig(events=CONFIG.events, seed=8)

    assert generate(other, NOW) != generate(CONFIG, NOW)


def test_shares_are_close_to_config() -> None:
    kinds = Counter(item.kind for item in generate(CONFIG, NOW))

    assert sum(kinds.values()) == CONFIG.events
    assert kinds["duplicate"] == pytest.approx(200, abs=50)
    assert kinds["conflict"] == pytest.approx(60, abs=30)
    assert kinds["invalid"] == pytest.approx(60, abs=30)


def test_repeats_refer_to_earlier_new_events() -> None:
    planned = generate(CONFIG, NOW)
    seen: dict[tuple[int, str], dict[str, object]] = {}
    for item in planned:
        key = (item.function_index, str(item.body["invocation_id"]))
        if item.kind == "new":
            assert key not in seen, "новое событие с уже занятым id"
            seen[key] = item.body
        elif item.kind == "duplicate":
            assert seen[key] == item.body
        elif item.kind == "conflict":
            assert seen[key]["duration_ms"] != item.body["duration_ms"]


def test_times_stay_inside_the_ingest_window() -> None:
    for item in generate(CONFIG, NOW):
        start = parse_iso(item.body["start_ts"])
        assert NOW - timedelta(days=29) <= start <= NOW


def test_expected_outcome_counts_and_costs() -> None:
    planned = generate(CONFIG, NOW)

    expected = expected_outcome(planned, LOADGEN_TARIFF)

    kinds = Counter(item.kind for item in planned)
    assert expected.accepted == kinds["new"]
    assert expected.duplicates == kinds["duplicate"] + kinds["conflict"]
    assert expected.rejected == kinds["invalid"]
    exact = sum(
        (
            rate(
                LOADGEN_TARIFF,
                Usage(
                    duration_ms=i.body["duration_ms"],
                    init_ms=i.body["init_ms"],
                    memory_mb=i.body["memory_mb"],
                    vcpu=Decimal(i.body["vcpu"]),
                ),
            ).total
            for i in planned
            if i.kind == "new"
        ),
        Decimal(0),
    )
    assert sum(c.total for c in expected.cost_by_month.values()) == exact
    for total in expected.invoice_totals().values():
        assert total == total.quantize(Decimal("0.0001"))


@pytest.mark.parametrize(
    "changes",
    [{"events": 0}, {"functions": 0}, {"dup_ratio": 1.5}, {"dup_ratio": 0.6, "invalid_ratio": 0.6}],
)
def test_config_validation(changes: dict[str, float]) -> None:
    with pytest.raises(ValueError, match=r"должн|доли|больше"):
        LoadConfig(**{"events": 10} | changes)  # type: ignore[arg-type]  # заведомо неверные значения
