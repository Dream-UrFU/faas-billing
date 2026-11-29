"""Кэш версий тарифа в воркере.

Версии неизменяемы, поэтому кэш не может устареть по содержимому. Он может только не знать
о новой версии. Отсюда правило (подробно в docs/DECISIONS.md, раздел 5):

- loaded_at — now() PostgreSQL в момент загрузки снимка;
- новая версия начинает действовать не раньше чем через 60 с после своего now() и
  становится видна не позже чем через 5 с после него (таймаут транзакции создания);
- значит, для start_ts < loaded_at + 50 с снимок выбирает правильную версию, и никакая
  версия, созданная позже, на такое событие уже не повлияет.

Событие со start_ts дальше этой границы нельзя посчитать сейчас: воркер сначала перечитывает
снимок, а если и это не помогло, откладывает сообщение (см. worker/runner.py).
"""

import time
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from uuid import UUID

from faas_billing.domain.models import TariffVersion

# 60 с до начала действия минус 5 с на видимость новой версии минус 5 с запаса на COMMIT.
TRUST_WINDOW = timedelta(seconds=50)


@dataclass(frozen=True, slots=True)
class TariffSnapshot:
    loaded_at: datetime
    # Версии каждого плана по возрастанию valid_from.
    versions: Mapping[UUID, Sequence[TariffVersion]]

    def version_at(self, plan_id: UUID, ts: datetime) -> TariffVersion | None:
        """Действующая на ts версия: с наибольшим valid_from <= ts."""
        found = None
        for version in self.versions.get(plan_id, ()):
            if version.valid_from > ts:
                break
            found = version
        return found

    @property
    def safe_until(self) -> datetime:
        """Для событий раньше этого момента снимок даёт окончательный ответ."""
        return self.loaded_at + TRUST_WINDOW


SnapshotLoader = Callable[[], Awaitable[TariffSnapshot]]


class TariffCache:
    def __init__(
        self,
        loader: SnapshotLoader,
        refresh_interval_seconds: float,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._loader = loader
        self._interval = refresh_interval_seconds
        self._clock = clock
        self._snapshot: TariffSnapshot | None = None
        self._loaded_clock = 0.0
        self._refreshed_in_batch = False
        self.refresh_count = 0

    async def refresh(self) -> TariffSnapshot:
        self._snapshot = await self._loader()
        self._loaded_clock = self._clock()
        self._refreshed_in_batch = True
        self.refresh_count += 1
        return self._snapshot

    async def snapshot(self) -> TariffSnapshot:
        if self._snapshot is None:
            return await self.refresh()
        return self._snapshot

    async def start_batch(self) -> None:
        """Перед каждой пачкой: плановое обновление раз в refresh_interval секунд.

        Плановое обновление не тратит право на одно дополнительное перечитывание в пачке
        (при промахе или событии из будущего), поэтому флаг сбрасывается после него.
        """
        if self._snapshot is None or self._clock() - self._loaded_clock >= self._interval:
            await self.refresh()
        self._refreshed_in_batch = False

    async def _refresh_once_per_batch(self) -> TariffSnapshot:
        if self._refreshed_in_batch:
            return await self.snapshot()
        return await self.refresh()

    async def can_rate_now(self, start_ts: datetime) -> bool:
        """Можно ли окончательно выбрать версию для события с таким start_ts прямо сейчас."""
        snapshot = await self.snapshot()
        if start_ts < snapshot.safe_until:
            return True
        snapshot = await self._refresh_once_per_batch()
        return start_ts < snapshot.safe_until

    async def version_at(self, plan_id: UUID, start_ts: datetime) -> TariffVersion | None:
        """Версия на start_ts. Промах (новый план) — перечитать снимок, не чаще раза на пачку."""
        version = (await self.snapshot()).version_at(plan_id, start_ts)
        if version is None:
            version = (await self._refresh_once_per_batch()).version_at(plan_id, start_ts)
        return version
