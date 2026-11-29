"""Время: всё в UTC, с часовым поясом, с точностью до миллисекунды. Наивные datetime запрещены."""

from datetime import UTC, datetime, timedelta

HOUR = timedelta(hours=1)
DAY = timedelta(days=1)


def require_aware(value: datetime) -> datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("datetime без часового пояса запрещён")
    return value


def utc_now() -> datetime:
    return datetime.now(UTC)


def to_utc_ms(value: datetime) -> datetime:
    """Переводит в UTC и отбрасывает микросекунды: в API время видно с миллисекундами."""
    value = require_aware(value).astimezone(UTC)
    return value.replace(microsecond=value.microsecond // 1000 * 1000)


def isoformat_ms(value: datetime) -> str:
    """Формат контракта: 2026-10-28T13:30:01.114Z."""
    value = require_aware(value).astimezone(UTC)
    return value.strftime("%Y-%m-%dT%H:%M:%S.") + f"{value.microsecond // 1000:03d}Z"


def parse_iso(value: str) -> datetime:
    """Обратное к isoformat_ms. Строка обязана содержать часовой пояс."""
    return require_aware(datetime.fromisoformat(value)).astimezone(UTC)


def floor_hour(value: datetime) -> datetime:
    return require_aware(value).astimezone(UTC).replace(minute=0, second=0, microsecond=0)


def ceil_hour(value: datetime) -> datetime:
    floored = floor_hour(value)
    return floored if floored == value else floored + HOUR


def floor_day(value: datetime) -> datetime:
    return floor_hour(value).replace(hour=0)


def month_start(year: int, month: int) -> datetime:
    return datetime(year, month, 1, tzinfo=UTC)


def next_month_start(year: int, month: int) -> datetime:
    return month_start(year + 1, 1) if month == 12 else month_start(year, month + 1)
