"""Курсорная пагинация (контракт, раздел 1).

Курсор — base64url от JSON-списка с позицией последнего элемента страницы, например
[created_at, id]. Он непрозрачен для фронта. Фильтры в курсор не входят: при смене фильтра
фронт начинает без курсора. Испорченный курсор: 422 с field "cursor".

Хранилище возвращает до limit + 1 строк: лишняя строка значит, что есть следующая страница.
"""

import base64
import binascii
import json
from collections.abc import Callable, Sequence
from datetime import datetime
from typing import Annotated
from uuid import UUID

from fastapi import Query

from faas_billing.domain.errors import ValidationFailedError
from faas_billing.domain.timeutil import parse_iso

DEFAULT_LIMIT = 50
MAX_LIMIT = 200

LimitParam = Annotated[
    int, Query(ge=1, le=MAX_LIMIT, description="Размер страницы, по умолчанию 50, максимум 200")
]
CursorParam = Annotated[str | None, Query(description="next_cursor из предыдущей страницы")]

Position = Sequence[datetime | UUID | str | int]


def _to_json(value: datetime | UUID | str | int) -> str | int:
    if isinstance(value, datetime):
        return value.isoformat()  # полная точность: позиция должна совпадать с БД
    if isinstance(value, UUID):
        return str(value)
    return value


def encode_cursor(position: Position) -> str:
    raw = json.dumps([_to_json(value) for value in position]).encode("utf-8")
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _bad_cursor() -> ValidationFailedError:
    return ValidationFailedError("cursor испорчен, начните список без него", field="cursor")


def _decode(cursor: str) -> list[object]:
    try:
        raw = base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4))
        values = json.loads(raw)
    except (binascii.Error, ValueError) as exc:
        raise _bad_cursor() from exc
    if not isinstance(values, list) or len(values) != 2:
        raise _bad_cursor()
    return values


def _parse[T](parser: Callable[[str], T], value: object) -> T:
    if not isinstance(value, str):
        raise _bad_cursor()
    try:
        return parser(value)
    except ValueError as exc:
        raise _bad_cursor() from exc


def decode_time_uuid(cursor: str) -> tuple[datetime, UUID]:
    ts, item_id = _decode(cursor)
    return _parse(parse_iso, ts), _parse(UUID, item_id)


def decode_time_text(cursor: str) -> tuple[datetime, str]:
    ts, text = _decode(cursor)
    return _parse(parse_iso, ts), _parse(str, text)


def decode_time_int(cursor: str) -> tuple[datetime, int]:
    ts, number = _decode(cursor)
    if not isinstance(number, int) or isinstance(number, bool):
        raise _bad_cursor()
    return _parse(parse_iso, ts), number


def paginate[T](
    rows: Sequence[T], limit: int, position: Callable[[T], Position]
) -> tuple[list[T], str | None]:
    """Страница из limit строк и курсор следующей страницы (None в конце списка)."""
    if len(rows) <= limit:
        return list(rows), None
    page = list(rows[:limit])
    return page, encode_cursor(position(page[-1]))
