"""Процесс воркера: python -m faas_billing.worker

Метрики Prometheus отдаются на отдельном порту (WORKER_METRICS_PORT, по умолчанию 9100).
SIGTERM и SIGINT: воркер дорабатывает текущую пачку, закрывает соединения и выходит.
"""

import asyncio
import signal
from functools import partial

from prometheus_client import start_http_server

from faas_billing.config import get_settings
from faas_billing.obs import configure_logging
from faas_billing.queue.connection import connect_nats
from faas_billing.queue.stream import ensure_stream
from faas_billing.rating.tariff_cache import TariffCache
from faas_billing.storage.db import create_engine
from faas_billing.storage.rating_store import load_tariff_snapshot
from faas_billing.worker.runner import Worker


def _install_stop_handlers(stop: asyncio.Event) -> None:
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            loop.add_signal_handler(sig, stop.set)
        except NotImplementedError:
            # На Windows add_signal_handler нет.
            signal.signal(sig, lambda *_: loop.call_soon_threadsafe(stop.set))


async def main() -> None:
    settings = get_settings()
    configure_logging(settings.log_level, settings.log_format)
    if settings.worker_metrics_port:
        start_http_server(settings.worker_metrics_port)
    engine = create_engine(settings.database_url, settings.db_pool_size)
    nc = await connect_nats(settings.nats_url, name="faas-billing-worker")
    js = nc.jetstream()
    await ensure_stream(js)
    cache = TariffCache(
        partial(load_tariff_snapshot, engine),
        refresh_interval_seconds=settings.tariff_cache_refresh_seconds,
    )
    stop = asyncio.Event()
    _install_stop_handlers(stop)
    worker = Worker(
        engine=engine,
        js=js,
        cache=cache,
        batch_events=settings.worker_batch_events,
        fetch_messages=settings.worker_fetch_messages,
        fetch_wait_seconds=settings.worker_fetch_wait_seconds,
    )
    try:
        await worker.run(stop)
    finally:
        await nc.drain()
        await engine.dispose()


if __name__ == "__main__":
    asyncio.run(main())
