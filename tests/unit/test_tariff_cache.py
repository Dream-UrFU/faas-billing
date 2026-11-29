import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal

from faas_billing.domain.models import TariffVersion
from faas_billing.pricing import ColdStartPolicy, Tariff
from faas_billing.rating.tariff_cache import TariffCache, TariffSnapshot

PLAN = uuid.uuid4()
NOW = datetime(2026, 10, 28, 13, 0, tzinfo=UTC)
TARIFF = Tariff(
    price_per_call=Decimal("0.0000002"),
    price_per_ms=Decimal("0"),
    price_per_gb_second=Decimal("0"),
    price_per_vcpu_second=Decimal("0"),
    rounding_ms=1,
    min_duration_ms=0,
    cold_start_policy=ColdStartPolicy.FREE,
)


def version(number: int, valid_from: datetime, plan: uuid.UUID = PLAN) -> TariffVersion:
    return TariffVersion(
        id=uuid.uuid4(),
        plan_id=plan,
        version=number,
        valid_from=valid_from,
        tariff=TARIFF,
        created_at=valid_from,
        created_by="test",
    )


V1 = version(1, NOW - timedelta(days=30))
V2 = version(2, NOW - timedelta(days=1))


class FakeLoader:
    """Отдаёт снимки по очереди и считает загрузки."""

    def __init__(self, *snapshots: TariffSnapshot) -> None:
        self.snapshots = list(snapshots)
        self.calls = 0

    async def __call__(self) -> TariffSnapshot:
        self.calls += 1
        return self.snapshots[min(self.calls, len(self.snapshots)) - 1]


class FakeClock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now


def snapshot(*versions: TariffVersion, loaded_at: datetime = NOW) -> TariffSnapshot:
    by_plan: dict[uuid.UUID, list[TariffVersion]] = {}
    for item in versions:
        by_plan.setdefault(item.plan_id, []).append(item)
    return TariffSnapshot(loaded_at=loaded_at, versions=by_plan)


def test_version_at_picks_latest_valid_from_not_after_ts() -> None:
    snap = snapshot(V1, V2)

    assert snap.version_at(PLAN, V2.valid_from - timedelta(milliseconds=1)) == V1
    assert snap.version_at(PLAN, V2.valid_from) == V2
    assert snap.version_at(PLAN, NOW) == V2
    assert snap.version_at(PLAN, V1.valid_from - timedelta(milliseconds=1)) is None
    assert snap.version_at(uuid.uuid4(), NOW) is None


async def test_cache_refreshes_every_interval() -> None:
    loader, clock = FakeLoader(snapshot(V1)), FakeClock()
    cache = TariffCache(loader, refresh_interval_seconds=10, clock=clock)

    await cache.start_batch()
    clock.now = 9.9
    await cache.start_batch()
    assert loader.calls == 1
    clock.now = 10.0
    await cache.start_batch()
    assert loader.calls == 2


async def test_miss_reloads_once_per_batch() -> None:
    new_plan = uuid.uuid4()
    loader = FakeLoader(snapshot(V1), snapshot(V1, version(1, NOW - timedelta(hours=1), new_plan)))
    cache = TariffCache(loader, refresh_interval_seconds=10, clock=FakeClock())
    await cache.start_batch()

    found = await cache.version_at(new_plan, NOW)
    missing = await cache.version_at(uuid.uuid4(), NOW)

    assert found is not None
    assert found.plan_id == new_plan
    assert missing is None
    assert loader.calls == 2  # первая загрузка и одно перечитывание на пачку


async def test_events_within_trust_window_need_no_reload() -> None:
    loader = FakeLoader(snapshot(V1, V2))
    cache = TariffCache(loader, refresh_interval_seconds=10, clock=FakeClock())
    await cache.start_batch()

    assert await cache.can_rate_now(NOW + timedelta(seconds=49, milliseconds=999))
    assert loader.calls == 1


async def test_event_from_the_future_reloads_then_waits() -> None:
    later = NOW + timedelta(seconds=30)
    loader = FakeLoader(snapshot(V1), snapshot(V1, loaded_at=later))
    cache = TariffCache(loader, refresh_interval_seconds=10, clock=FakeClock())
    await cache.start_batch()

    # После перечитывания граница сдвинулась на later + 50 с = NOW + 80 с.
    assert await cache.can_rate_now(NOW + timedelta(seconds=70))
    assert not await cache.can_rate_now(NOW + timedelta(seconds=90))
    assert loader.calls == 2
