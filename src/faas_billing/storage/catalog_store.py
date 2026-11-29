"""Запросы справочников: функции, планы и версии тарифов."""

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine

from faas_billing.domain.models import FunctionAuth
from faas_billing.storage.tables import functions


class PgCatalogStore:
    def __init__(self, engine: AsyncEngine) -> None:
        self._engine = engine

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
