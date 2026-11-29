"""Цикл воркера: забрать сообщения из JetStream, обработать пачками, подтвердить после COMMIT.

- Пачка набирается целыми сообщениями, пока сумма событий не превысит worker_batch_events
  (ориентир 2000). Сообщение никогда не делится между транзакциями.
- Ack каждого сообщения — только после COMMIT транзакции, в которую оно вошло.
- Сбой БД или сети: ROLLBACK и nak с задержкой 1 с, 5 с, 30 с. Сообщения придут снова,
  а повторная обработка ничего не задвоит.
- Событие со start_ts дальше «время БД + 50 с» пока нельзя посчитать (см. tariff_cache.py):
  его сообщение возвращается в очередь с задержкой до того момента, когда станет можно.
"""

import asyncio
import time
from collections.abc import Sequence
from dataclasses import dataclass

import nats.errors
from nats.aio.msg import Msg
from nats.js import JetStreamContext
from prometheus_client import Counter, Gauge, Histogram
from sqlalchemy.ext.asyncio import AsyncEngine

from faas_billing.domain.models import AcceptedItem, IngestMessage
from faas_billing.domain.timeutil import utc_now
from faas_billing.obs import get_logger
from faas_billing.queue.codec import decode
from faas_billing.queue.stream import DURABLE, STREAM, SUBJECT, consumer_config
from faas_billing.rating.processor import process_batch
from faas_billing.rating.tariff_cache import TariffCache
from faas_billing.storage.rating_store import PgRatingStore

log = get_logger(__name__)

RATER_EVENTS = Counter("rater_events_total", "События, обработанные воркером", ["result"])
RATER_BATCH = Histogram("rater_batch_duration_seconds", "Время обработки пачки")
RATER_LAG = Gauge("rater_lag_seconds", "Отставание: сейчас минус время приёма последнего события")
RATER_DEFERRED = Counter("rater_deferred_messages_total", "Сообщения, отложенные до start_ts")
RATER_FAILED = Counter("rater_failed_batches_total", "Пачки, откатанные из-за ошибки")

RETRY_DELAYS = (1.0, 5.0, 30.0)


@dataclass(frozen=True, slots=True)
class Fetched:
    msg: Msg
    message: IngestMessage


def split_by_events(items: Sequence[Fetched], limit: int) -> list[list[Fetched]]:
    """Делит сообщения на группы по транзакциям: не больше limit событий, если только одно
    сообщение само не больше limit. Сообщение целиком попадает в одну группу."""
    groups: list[list[Fetched]] = []
    current: list[Fetched] = []
    count = 0
    for item in items:
        size = len(item.message.items)
        if current and count + size > limit:
            groups.append(current)
            current, count = [], 0
        current.append(item)
        count += size
    if current:
        groups.append(current)
    return groups


def retry_delay(num_delivered: int) -> float:
    return RETRY_DELAYS[min(max(num_delivered, 1), len(RETRY_DELAYS)) - 1]


class Worker:
    def __init__(
        self,
        *,
        engine: AsyncEngine,
        js: JetStreamContext,
        cache: TariffCache,
        batch_events: int,
        fetch_messages: int,
        fetch_wait_seconds: float,
    ) -> None:
        self._engine = engine
        self._js = js
        self._cache = cache
        self._batch_events = batch_events
        self._fetch_messages = fetch_messages
        self._fetch_wait = fetch_wait_seconds

    async def run(self, stop: asyncio.Event) -> None:
        subscription = await self._js.pull_subscribe(
            SUBJECT, durable=DURABLE, stream=STREAM, config=consumer_config()
        )
        log.info("worker_started")
        try:
            while not stop.is_set():
                try:
                    msgs = await subscription.fetch(self._fetch_messages, timeout=self._fetch_wait)
                except nats.errors.TimeoutError:
                    continue
                await self.handle(msgs)
        finally:
            # Без отписки drain соединения ждал бы подписку до своего таймаута.
            await subscription.unsubscribe()
            log.info("worker_stopped")

    async def handle(self, msgs: Sequence[Msg]) -> None:
        await self._cache.start_batch()
        ready: list[Fetched] = []
        for msg in msgs:
            try:
                message = decode(msg.data)
            except (ValueError, KeyError, TypeError):
                # Сообщения пишет только наш Ingest, испорченное — это ошибка в коде.
                log.error("undecodable_message", subject=msg.subject)
                await msg.term()
                continue
            delay = await self._deferral_seconds(message)
            if delay is not None:
                RATER_DEFERRED.inc()
                await msg.nak(delay=delay)
                continue
            ready.append(Fetched(msg, message))
        for group in split_by_events(ready, self._batch_events):
            await self._process_group(group)

    async def _deferral_seconds(self, message: IngestMessage) -> float | None:
        """None — можно считать сейчас. Иначе через сколько секунд вернуть сообщение."""
        latest = max(
            (item.event.start_ts for item in message.items if isinstance(item, AcceptedItem)),
            default=None,
        )
        if latest is None or await self._cache.can_rate_now(latest):
            return None
        snapshot = await self._cache.snapshot()
        return max(1.0, (latest - snapshot.safe_until).total_seconds() + 1.0)

    async def _process_group(self, group: Sequence[Fetched]) -> None:
        started = time.perf_counter()
        try:
            async with self._engine.begin() as conn:
                outcome = await process_batch(
                    [item.message for item in group], self._cache, PgRatingStore(conn)
                )
        except Exception:
            # Транзакция откатилась. Сообщения вернутся и будут обработаны заново.
            RATER_FAILED.inc()
            log.exception("batch_failed", messages=len(group))
            for item in group:
                await item.msg.nak(delay=retry_delay(item.msg.metadata.num_delivered or 1))
            return
        # COMMIT прошёл, только теперь подтверждаем сообщения.
        for item in group:
            try:
                await item.msg.ack()
            except (TimeoutError, nats.errors.Error):
                # Сообщение придёт снова, повторная обработка ничего не изменит.
                log.warning("ack_failed", request_id=str(item.message.request_id))
        RATER_BATCH.observe(time.perf_counter() - started)
        RATER_EVENTS.labels("accepted").inc(outcome.accepted)
        RATER_EVENTS.labels("duplicate").inc(outcome.duplicates)
        RATER_EVENTS.labels("conflict").inc(outcome.conflicts)
        RATER_EVENTS.labels("rejected").inc(outcome.rejected)
        latest = max(item.message.received_at for item in group)
        RATER_LAG.set((utc_now() - latest).total_seconds())
        log.info(
            "batch_processed",
            messages=len(group),
            accepted=outcome.accepted,
            duplicates=outcome.duplicates,
            conflicts=outcome.conflicts,
            rejected=outcome.rejected,
        )
