"""Правила версий тарифа (контракт, раздел 3, ответ 5, и раздел 9).

Время «сейчас» сюда передаётся снаружи: это now() PostgreSQL, обрезанное до миллисекунд.
"""

from collections.abc import Sequence
from datetime import datetime, timedelta

from faas_billing.domain.errors import ValidationFailedError
from faas_billing.domain.models import TariffVersion, VersionStatus
from faas_billing.domain.timeutil import isoformat_ms, to_utc_ms

MIN_LEAD = timedelta(seconds=60)


def first_version_valid_from(requested: datetime | None, now: datetime) -> datetime:
    """Первая версия нового плана: любая дата, по умолчанию «сейчас»."""
    return to_utc_ms(requested) if requested is not None else now


def new_version_valid_from(
    requested: datetime | None, now: datetime, latest_valid_from: datetime
) -> datetime:
    """Новая версия существующего плана: не раньше «сейчас + 60 с» и позже всех прежних версий
    (включая запланированную). Без значения — ровно «сейчас + 60 с»."""
    valid_from = to_utc_ms(requested) if requested is not None else now + MIN_LEAD
    if valid_from < now + MIN_LEAD:
        raise ValidationFailedError(
            "valid_from должен быть не раньше чем через 60 секунд", field="valid_from"
        )
    if valid_from <= latest_valid_from:
        raise ValidationFailedError(
            "valid_from должен быть позже valid_from предыдущей версии "
            f"({isoformat_ms(latest_valid_from)})",
            field="valid_from",
        )
    return valid_from


def active_version(versions: Sequence[TariffVersion], now: datetime) -> TariffVersion | None:
    """Действующая версия: с наибольшим valid_from не позже now."""
    started = [v for v in versions if v.valid_from <= now]
    return max(started, key=lambda v: v.valid_from) if started else None


def scheduled_version(versions: Sequence[TariffVersion], now: datetime) -> TariffVersion | None:
    """Ближайшая версия, которая ещё не начала действовать."""
    future = [v for v in versions if v.valid_from > now]
    return min(future, key=lambda v: v.valid_from) if future else None


def version_status(
    version: TariffVersion, versions: Sequence[TariffVersion], now: datetime
) -> VersionStatus:
    if version.valid_from > now:
        return VersionStatus.SCHEDULED
    active = active_version(versions, now)
    return (
        VersionStatus.ACTIVE
        if active is not None and active.id == version.id
        else VersionStatus.ARCHIVED
    )
