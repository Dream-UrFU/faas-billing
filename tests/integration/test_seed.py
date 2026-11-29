from decimal import Decimal

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncEngine

from faas_billing.catalog.keys import hash_api_key
from faas_billing.seed import seed
from faas_billing.storage.tables import audit_log, functions, tariff_plans, tariff_versions

pytestmark = pytest.mark.integration


async def test_seed_creates_standard_plan_and_two_functions(engine: AsyncEngine) -> None:
    keys = await seed(engine)

    assert keys is not None
    assert set(keys) == {"resize-image", "send-email"}
    async with engine.connect() as conn:
        plan_names = (await conn.scalars(select(tariff_plans.c.name))).all()
        versions = (
            await conn.execute(select(tariff_versions).order_by(tariff_versions.c.version))
        ).all()
        stored = dict(
            (await conn.execute(select(functions.c.name, functions.c.api_key_hash))).all()
        )
        audit = (
            await conn.execute(
                select(audit_log.c.from_version, audit_log.c.to_version).order_by(audit_log.c.id)
            )
        ).all()

    assert plan_names == ["Standard"]
    assert [v.version for v in versions] == [1, 2, 3]
    assert [v.valid_from for v in versions] == sorted(v.valid_from for v in versions)
    v3 = versions[2]
    assert (
        v3.price_per_call,
        v3.price_per_ms,
        v3.price_per_gb_second,
        v3.price_per_vcpu_second,
    ) == (
        Decimal("0.0000002"),
        Decimal("0.000000001"),
        Decimal("0.0000166"),
        Decimal("0.000018"),
    )
    assert (v3.rounding_ms, v3.min_duration_ms, v3.cold_start_policy) == (1, 1, "as_duration")
    assert v3.valid_from.isoformat() == "2026-10-01T00:00:00+00:00"
    for name, api_key in keys.items():
        assert api_key.startswith("fb_live_")
        assert stored[name] == hash_api_key(api_key)
    assert [tuple(row) for row in audit] == [(None, 1), (1, 2), (2, 3)]


async def test_seed_twice_changes_nothing(engine: AsyncEngine) -> None:
    await seed(engine)

    again = await seed(engine)

    assert again is None
    async with engine.connect() as conn:
        assert await conn.scalar(select(func.count()).select_from(tariff_versions)) == 3
        assert await conn.scalar(select(func.count()).select_from(functions)) == 2
