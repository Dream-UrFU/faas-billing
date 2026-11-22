"""Зависимости FastAPI. Ресурсы процесса создаются в lifespan и лежат в app.state."""

from collections.abc import Awaitable, Callable, Mapping

from fastapi import Request

# Проверка готовности для /readyz: True, если зависимость отвечает.
Probe = Callable[[], Awaitable[bool]]


def get_probes(request: Request) -> Mapping[str, Probe]:
    probes: Mapping[str, Probe] = request.app.state.probes
    return probes
