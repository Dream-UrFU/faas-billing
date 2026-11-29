"""Начальные данные для разработки и показа: план Standard (версии 1–3) и две функции.

Запуск: uv run python -m faas_billing.seed
Версии вставляются напрямую, в обход правила «не раньше чем через 60 секунд»: сиду нужна
история в прошлом. Версия 3 — из контракта (раздел 4). API-ключи функций печатаются
один раз: в БД хранится только их хэш. Повторный запуск ничего не меняет.
"""

import asyncio
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal

from sqlalchemy import insert, select
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from faas_billing.catalog.keys import hash_api_key, new_api_key
from faas_billing.config import DatabaseSettings
from faas_billing.storage.tables import audit_log, functions, tariff_plans, tariff_versions

PLAN_NAME = "Standard"
FUNCTION_NAMES = ("resize-image", "send-email")
ACTOR = "seed"


@dataclass(frozen=True)
class SeedVersion:
    valid_from: datetime
    created_at: datetime
    price_per_call: str
    price_per_ms: str
    price_per_gb_second: str
    price_per_vcpu_second: str
    rounding_ms: int
    min_duration_ms: int
    cold_start_policy: str


VERSIONS = (
    SeedVersion(
        valid_from=datetime(2026, 8, 1, tzinfo=UTC),
        created_at=datetime(2026, 7, 31, 9, 0, tzinfo=UTC),
        price_per_call="0.0000002",
        price_per_ms="0",
        price_per_gb_second="0.0000166",
        price_per_vcpu_second="0.000018",
        rounding_ms=100,
        min_duration_ms=100,
        cold_start_policy="free",
    ),
    SeedVersion(
        valid_from=datetime(2026, 9, 1, tzinfo=UTC),
        created_at=datetime(2026, 8, 31, 9, 0, tzinfo=UTC),
        price_per_call="0.0000002",
        price_per_ms="0.000000001",
        price_per_gb_second="0.0000166",
        price_per_vcpu_second="0.000018",
        rounding_ms=1,
        min_duration_ms=1,
        cold_start_policy="free",
    ),
    # Версия 3 плана Standard из контракта.
    SeedVersion(
        valid_from=datetime(2026, 10, 1, tzinfo=UTC),
        created_at=datetime(2026, 9, 30, 9, 12, tzinfo=UTC),
        price_per_call="0.0000002",
        price_per_ms="0.000000001",
        price_per_gb_second="0.0000166",
        price_per_vcpu_second="0.000018",
        rounding_ms=1,
        min_duration_ms=1,
        cold_start_policy="as_duration",
    ),
)


async def seed(engine: AsyncEngine) -> dict[str, str] | None:
    """Создаёт план и функции. Возвращает {имя функции: API-ключ} или None, если сид уже был."""
    async with engine.begin() as conn:
        existing = await conn.scalar(
            select(tariff_plans.c.id).where(tariff_plans.c.name == PLAN_NAME)
        )
        if existing is not None:
            return None

        plan_id = uuid.uuid4()
        await conn.execute(
            insert(tariff_plans).values(
                id=plan_id, name=PLAN_NAME, created_at=datetime(2026, 7, 31, 8, 0, tzinfo=UTC)
            )
        )
        for number, version in enumerate(VERSIONS, start=1):
            await conn.execute(
                insert(tariff_versions).values(
                    id=uuid.uuid4(),
                    plan_id=plan_id,
                    version=number,
                    valid_from=version.valid_from,
                    price_per_call=Decimal(version.price_per_call),
                    price_per_ms=Decimal(version.price_per_ms),
                    price_per_gb_second=Decimal(version.price_per_gb_second),
                    price_per_vcpu_second=Decimal(version.price_per_vcpu_second),
                    rounding_ms=version.rounding_ms,
                    min_duration_ms=version.min_duration_ms,
                    cold_start_policy=version.cold_start_policy,
                    cold_start_rate_per_second=None,
                    created_at=version.created_at,
                    created_by=ACTOR,
                )
            )
            await conn.execute(
                insert(audit_log).values(
                    ts=version.created_at,
                    actor=ACTOR,
                    action="plan_version_created",
                    plan_id=plan_id,
                    from_version=number - 1 if number > 1 else None,
                    to_version=number,
                )
            )

        keys: dict[str, str] = {}
        for name in FUNCTION_NAMES:
            api_key = new_api_key()
            await conn.execute(
                insert(functions).values(
                    id=uuid.uuid4(), name=name, plan_id=plan_id, api_key_hash=hash_api_key(api_key)
                )
            )
            keys[name] = api_key
        return keys


async def _main() -> None:
    engine = create_async_engine(DatabaseSettings().database_url)
    try:
        keys = await seed(engine)
    finally:
        await engine.dispose()
    if keys is None:
        print(f"План {PLAN_NAME} уже есть, сид не нужен.")  # noqa: T201 - вывод CLI
        return
    print(f"Создан план {PLAN_NAME} (версии 1–3) и функции. Ключи показываются один раз:")  # noqa: T201
    for name, api_key in keys.items():
        print(f"  {name}: {api_key}")  # noqa: T201


if __name__ == "__main__":
    asyncio.run(_main())
