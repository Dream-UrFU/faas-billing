"""Подключение к NATS."""

import nats
from nats.aio.client import Client as NatsClient

from faas_billing.obs import get_logger

log = get_logger(__name__)


async def _log_error(error: Exception) -> None:
    log.warning("nats_error", error=repr(error))


async def connect_nats(url: str, name: str) -> NatsClient:
    """Подключается к NATS.

    max_reconnect_attempts=-1: клиент переподключается бесконечно, в том числе при
    первом подключении. Процесс ждёт, пока NATS поднимется, а не падает.
    """
    return await nats.connect(
        url,
        name=name,
        connect_timeout=2,
        reconnect_time_wait=1,
        max_reconnect_attempts=-1,
        error_cb=_log_error,
    )


async def ping_nats(nc: NatsClient) -> bool:
    """Проверка для /readyz: соединение есть и сервер отвечает на PING."""
    if not nc.is_connected:
        return False
    await nc.flush(timeout=1)
    return True
