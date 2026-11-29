"""Запросы справочников: функции, планы и версии тарифов.

Время «сейчас» для правил тарифа берётся из PostgreSQL (now(), обрезанное до миллисекунд),
а не из часов приложения: по тем же часам воркер загружает кэш тарифов.
"""

import uuid
from collections import defaultdict
from datetime import datetime
from typing import Any

from sqlalchemy import Select, func, insert, select, text, tuple_
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from faas_billing.domain.errors import (
    ConflictError,
    NotFoundError,
    UnavailableError,
    ValidationFailedError,
)
from faas_billing.domain.models import (
    FunctionAuth,
    FunctionView,
    Plan,
    PlanRef,
    PlanWithVersions,
    TariffVersion,
)
from faas_billing.domain.tariffs import first_version_valid_from, new_version_valid_from
from faas_billing.pricing import Tariff
from faas_billing.storage.rows import tariff_version_from_row
from faas_billing.storage.tables import audit_log, functions, tariff_plans, tariff_versions

# Транзакция создания версии ограничена 5 секундами: тогда новая версия становится видна
# воркеру не позже чем через 5 с после своего now() (docs/DECISIONS.md, раздел 5).
VERSION_TX_LIMIT = "5s"


def _violates(exc: IntegrityError, constraint: str) -> bool:
    return constraint in str(exc.orig)


async def _db_now(conn: AsyncConnection) -> datetime:
    now: datetime | None = await conn.scalar(select(func.date_trunc("milliseconds", func.now())))
    assert now is not None
    return now


def _version_values(
    plan_id: uuid.UUID, number: int, valid_from: datetime, tariff: Tariff, actor: str
) -> dict[str, Any]:
    return {
        "id": uuid.uuid4(),
        "plan_id": plan_id,
        "version": number,
        "valid_from": valid_from,
        "price_per_call": tariff.price_per_call,
        "price_per_ms": tariff.price_per_ms,
        "price_per_gb_second": tariff.price_per_gb_second,
        "price_per_vcpu_second": tariff.price_per_vcpu_second,
        "rounding_ms": tariff.rounding_ms,
        "min_duration_ms": tariff.min_duration_ms,
        "cold_start_policy": tariff.cold_start_policy.value,
        "cold_start_rate_per_second": tariff.cold_start_rate_per_second,
        "created_by": actor,
    }


async def _insert_version(
    conn: AsyncConnection,
    plan_id: uuid.UUID,
    number: int,
    valid_from: datetime,
    tariff: Tariff,
    actor: str,
) -> TariffVersion:
    """Версия и запись аудита в одной транзакции."""
    row = (
        await conn.execute(
            insert(tariff_versions)
            .values(_version_values(plan_id, number, valid_from, tariff, actor))
            .returning(*tariff_versions.c)
        )
    ).one()
    await conn.execute(
        insert(audit_log).values(
            actor=actor,
            action="plan_version_created",
            plan_id=plan_id,
            from_version=number - 1 if number > 1 else None,
            to_version=number,
        )
    )
    return tariff_version_from_row(row)


def _functions_query() -> Select[Any]:
    """Функции с планом и номером версии, действующей сейчас (по часам БД)."""
    current_version = (
        select(func.max(tariff_versions.c.version))
        .where(tariff_versions.c.plan_id == tariff_plans.c.id)
        .where(tariff_versions.c.valid_from <= func.now())
        .scalar_subquery()
    )
    return select(
        functions.c.id,
        functions.c.name,
        functions.c.created_at,
        tariff_plans.c.id.label("plan_id"),
        tariff_plans.c.name.label("plan_name"),
        current_version.label("plan_version"),
    ).join(tariff_plans, tariff_plans.c.id == functions.c.plan_id)


def _function_view(row: Any) -> FunctionView:
    return FunctionView(
        id=row.id,
        name=row.name,
        plan=PlanRef(id=row.plan_id, name=row.plan_name, version=row.plan_version),
        created_at=row.created_at,
    )


class PgCatalogStore:
    def __init__(self, engine: AsyncEngine) -> None:
        self._engine = engine

    # --- Функции ----------------------------------------------------------------------

    async def find_function_by_key_hash(self, key_hash: bytes) -> FunctionAuth | None:
        async with self._engine.connect() as conn:
            row = (
                await conn.execute(
                    select(functions.c.id, functions.c.plan_id).where(
                        functions.c.api_key_hash == key_hash
                    )
                )
            ).first()
        return FunctionAuth(id=row.id, plan_id=row.plan_id) if row else None

    async def create_function(
        self, name: str, plan_id: uuid.UUID, api_key_hash: bytes
    ) -> FunctionView:
        function_id = uuid.uuid4()
        try:
            async with self._engine.begin() as conn:
                plan_exists = await conn.scalar(
                    select(tariff_plans.c.id).where(tariff_plans.c.id == plan_id)
                )
                if plan_exists is None:
                    raise ValidationFailedError("План не найден", field="plan_id")
                await conn.execute(
                    insert(functions).values(
                        id=function_id, name=name, plan_id=plan_id, api_key_hash=api_key_hash
                    )
                )
                row = (
                    await conn.execute(_functions_query().where(functions.c.id == function_id))
                ).one()
        except IntegrityError as exc:
            if _violates(exc, "functions_name_key"):
                raise ConflictError("Функция с таким именем уже есть", field="name") from exc
            raise
        return _function_view(row)

    async def get_function(self, function_id: uuid.UUID) -> FunctionView | None:
        async with self._engine.connect() as conn:
            row = (
                await conn.execute(_functions_query().where(functions.c.id == function_id))
            ).first()
        return _function_view(row) if row else None

    async def list_functions(
        self, limit: int, after: tuple[datetime, uuid.UUID] | None
    ) -> list[FunctionView]:
        """От новых к старым по created_at. Возвращает до limit + 1 строк: лишняя строка
        означает, что есть следующая страница."""
        query = _functions_query().order_by(functions.c.created_at.desc(), functions.c.id.desc())
        if after is not None:
            query = query.where(tuple_(functions.c.created_at, functions.c.id) < tuple_(*after))
        async with self._engine.connect() as conn:
            rows = (await conn.execute(query.limit(limit + 1))).all()
        return [_function_view(row) for row in rows]

    # --- Планы и версии ---------------------------------------------------------------

    async def create_plan(
        self, name: str, tariff: Tariff, valid_from: datetime | None, actor: str
    ) -> tuple[PlanWithVersions, datetime]:
        """План и его первая версия. Возвращает и «сейчас» БД для статуса версии."""
        plan_id = uuid.uuid4()
        try:
            async with self._engine.begin() as conn:
                now = await _db_now(conn)
                plan_row = (
                    await conn.execute(
                        insert(tariff_plans)
                        .values(id=plan_id, name=name)
                        .returning(*tariff_plans.c)
                    )
                ).one()
                version = await _insert_version(
                    conn, plan_id, 1, first_version_valid_from(valid_from, now), tariff, actor
                )
        except IntegrityError as exc:
            if _violates(exc, "tariff_plans_name_key"):
                raise ConflictError("План с таким именем уже есть", field="name") from exc
            raise
        plan = Plan(id=plan_row.id, name=plan_row.name, created_at=plan_row.created_at)
        return PlanWithVersions(plan=plan, versions=(version,)), now

    async def create_version(
        self, plan_id: uuid.UUID, tariff: Tariff, valid_from: datetime | None, actor: str
    ) -> tuple[TariffVersion, datetime]:
        """Новая версия существующего плана.

        Строка плана блокируется (FOR UPDATE), поэтому две одновременные версии одного плана
        не получат один номер. Транзакция ограничена 5 секундами: таймауты на каждый запрос и
        на паузы, плюс проверка общей длительности перед COMMIT.
        """
        async with self._engine.begin() as conn:
            await conn.execute(text(f"SET LOCAL statement_timeout = '{VERSION_TX_LIMIT}'"))
            await conn.execute(
                text(f"SET LOCAL idle_in_transaction_session_timeout = '{VERSION_TX_LIMIT}'")
            )
            locked = await conn.scalar(
                select(tariff_plans.c.id).where(tariff_plans.c.id == plan_id).with_for_update()
            )
            if locked is None:
                raise NotFoundError("План не найден")
            now = await _db_now(conn)
            latest = (
                await conn.execute(
                    select(
                        func.max(tariff_versions.c.version),
                        func.max(tariff_versions.c.valid_from),
                    ).where(tariff_versions.c.plan_id == plan_id)
                )
            ).one()
            number, latest_valid_from = latest
            version = await _insert_version(
                conn,
                plan_id,
                number + 1,
                new_version_valid_from(valid_from, now, latest_valid_from),
                tariff,
                actor,
            )
            in_time = await conn.scalar(
                text(f"SELECT clock_timestamp() - now() < interval '{VERSION_TX_LIMIT}'")
            )
            if not in_time:
                raise UnavailableError("Создание версии заняло слишком много времени, повторите")
        return version, now

    async def list_plans(self) -> tuple[list[PlanWithVersions], datetime]:
        async with self._engine.connect() as conn:
            now = await _db_now(conn)
            plan_rows = (
                await conn.execute(select(tariff_plans).order_by(tariff_plans.c.name))
            ).all()
            version_rows = (
                await conn.execute(select(tariff_versions).order_by(tariff_versions.c.version))
            ).all()
        versions: dict[uuid.UUID, list[TariffVersion]] = defaultdict(list)
        for row in version_rows:
            version = tariff_version_from_row(row)
            versions[version.plan_id].append(version)
        plans = [
            PlanWithVersions(
                plan=Plan(id=row.id, name=row.name, created_at=row.created_at),
                versions=tuple(versions[row.id]),
            )
            for row in plan_rows
        ]
        return plans, now

    async def get_plan(self, plan_id: uuid.UUID) -> tuple[PlanWithVersions, datetime]:
        async with self._engine.connect() as conn:
            now = await _db_now(conn)
            plan_row = (
                await conn.execute(select(tariff_plans).where(tariff_plans.c.id == plan_id))
            ).first()
            if plan_row is None:
                raise NotFoundError("План не найден")
            version_rows = (
                await conn.execute(
                    select(tariff_versions)
                    .where(tariff_versions.c.plan_id == plan_id)
                    .order_by(tariff_versions.c.version)
                )
            ).all()
        plan = Plan(id=plan_row.id, name=plan_row.name, created_at=plan_row.created_at)
        versions = tuple(tariff_version_from_row(row) for row in version_rows)
        return PlanWithVersions(plan=plan, versions=versions), now
