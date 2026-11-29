"""Стрим JetStream, потребитель воркера и публикация сообщений.

| Параметр | Значение |
| --- | --- |
| Stream | EVENTS, subject events.usage, хранение на диске, MaxAge 7 дней |
| Consumer | durable rater, pull, AckExplicit, AckWait 30 с, повторы без ограничения |

Nats-Msg-Id не ставится: очередь дубли не отбрасывает, каждый дубль должен дойти до
воркера и попасть в журнал. Дедупликация только в БД.
"""

from datetime import timedelta

import nats.errors
from nats.js import JetStreamContext
from nats.js.api import AckPolicy, ConsumerConfig, RetentionPolicy, StorageType, StreamConfig
from nats.js.errors import NotFoundError

from faas_billing.domain.errors import PayloadTooLargeError, UnavailableError
from faas_billing.domain.models import IngestMessage
from faas_billing.queue.codec import encode

STREAM = "EVENTS"
SUBJECT = "events.usage"
DURABLE = "rater"
MAX_AGE = timedelta(days=7)
ACK_WAIT_SECONDS = 30.0
PUBLISH_TIMEOUT_SECONDS = 5.0


async def ensure_stream(js: JetStreamContext) -> None:
    """Создаёт стрим, если его нет. Повторный вызов ничего не меняет."""
    try:
        await js.stream_info(STREAM)
    except NotFoundError:
        await js.add_stream(
            StreamConfig(
                name=STREAM,
                subjects=[SUBJECT],
                storage=StorageType.FILE,
                retention=RetentionPolicy.LIMITS,
                max_age=MAX_AGE.total_seconds(),
            )
        )


def consumer_config() -> ConsumerConfig:
    return ConsumerConfig(
        durable_name=DURABLE,
        ack_policy=AckPolicy.EXPLICIT,
        ack_wait=ACK_WAIT_SECONDS,
        max_deliver=-1,
    )


class JetStreamPublisher:
    """Реализация ingest.service.Publisher поверх JetStream."""

    def __init__(self, js: JetStreamContext, max_payload: int) -> None:
        self._js = js
        self._max_payload = max_payload

    async def publish(self, message: IngestMessage) -> None:
        data = encode(message)
        if len(data) > self._max_payload:
            # Не должно случаться: размер ограничен построением, см. queue/codec.py.
            raise PayloadTooLargeError("Сообщение не помещается в очередь")
        try:
            await self._js.publish(SUBJECT, data, timeout=PUBLISH_TIMEOUT_SECONDS)
        except (TimeoutError, nats.errors.Error, OSError) as exc:
            raise UnavailableError("Очередь недоступна, повторите запрос") from exc
