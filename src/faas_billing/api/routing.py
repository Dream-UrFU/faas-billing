"""Разбор JSON-тела без float.

Стандартный json.loads превращает 0.5 во float. Здесь дробные числа сразу становятся
Decimal, созданным из текста числа, так что float не появляется ни на одном шаге.
Целые числа остаются int. NaN и Infinity отклоняются (их нет в стандарте JSON).

Все роутеры создаются с route_class=DecimalJSONRoute.
"""

import json
from collections.abc import Callable, Coroutine
from decimal import Decimal
from typing import Any, NoReturn

from fastapi import Request, Response
from fastapi.routing import APIRoute


def _reject_constant(name: str) -> NoReturn:
    raise ValueError(f"{name} не допускается в JSON")


# Any: в JSON может лежать значение любого типа, проверяет его уже Pydantic-модель.
def parse_json(body: bytes) -> Any:
    """bytes → значение JSON. Дробные числа становятся Decimal(str) по их тексту."""
    return json.loads(body, parse_float=Decimal, parse_constant=_reject_constant)


class DecimalJSONRequest(Request):
    # Any повторяет сигнатуру Request.json из Starlette.
    async def json(self) -> Any:
        if not hasattr(self, "_json"):
            self._json = parse_json(await self.body())
        return self._json


class DecimalJSONRoute(APIRoute):
    """Маршрут, который отдаёт FastAPI запрос с разбором JSON через parse_json."""

    def get_route_handler(self) -> Callable[[Request], Coroutine[Any, Any, Response]]:
        handler = super().get_route_handler()

        async def decimal_json_handler(request: Request) -> Response:
            return await handler(DecimalJSONRequest(request.scope, request.receive))

        return decimal_json_handler
