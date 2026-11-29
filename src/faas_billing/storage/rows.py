"""Преобразование строк БД в доменные объекты."""

from sqlalchemy import Row

from faas_billing.domain.models import EventData, TariffVersion
from faas_billing.pricing import ColdStartPolicy, Tariff


def tariff_version_from_row(row: Row[tuple[object, ...]]) -> TariffVersion:
    """Строка таблицы tariff_versions (все столбцы) → TariffVersion."""
    m = row._mapping
    return TariffVersion(
        id=m["id"],
        plan_id=m["plan_id"],
        version=m["version"],
        valid_from=m["valid_from"],
        tariff=Tariff(
            price_per_call=m["price_per_call"],
            price_per_ms=m["price_per_ms"],
            price_per_gb_second=m["price_per_gb_second"],
            price_per_vcpu_second=m["price_per_vcpu_second"],
            rounding_ms=m["rounding_ms"],
            min_duration_ms=m["min_duration_ms"],
            cold_start_policy=ColdStartPolicy(m["cold_start_policy"]),
            cold_start_rate_per_second=m["cold_start_rate_per_second"],
        ),
        created_at=m["created_at"],
        created_by=m["created_by"],
    )


def event_from_row(row: Row[tuple[object, ...]]) -> EventData:
    """Строка таблицы usage_events → EventData."""
    m = row._mapping
    return EventData(
        invocation_id=m["invocation_id"],
        start_ts=m["start_ts"],
        duration_ms=m["duration_ms"],
        init_ms=m["init_ms"],
        memory_mb=m["memory_mb"],
        vcpu=m["vcpu"],
        status=m["status"],
    )
