"""Доменные объекты → схемы ответов."""

from collections.abc import Sequence
from datetime import datetime

from faas_billing.api.schemas import FunctionOut, PlanRefOut, VersionOut, VersionRefOut
from faas_billing.domain.models import FunctionView, PlanRef, TariffVersion
from faas_billing.domain.tariffs import version_status


def plan_ref_out(plan: PlanRef) -> PlanRefOut:
    return PlanRefOut(id=plan.id, name=plan.name, version=plan.version)


def function_out(function: FunctionView) -> FunctionOut:
    return FunctionOut(
        id=function.id,
        name=function.name,
        plan=plan_ref_out(function.plan),
        created_at=function.created_at,
    )


def version_out(
    version: TariffVersion, all_versions: Sequence[TariffVersion], now: datetime
) -> VersionOut:
    tariff = version.tariff
    return VersionOut(
        version=version.version,
        status=version_status(version, all_versions, now).value,
        valid_from=version.valid_from,
        price_per_call=tariff.price_per_call,
        price_per_ms=tariff.price_per_ms,
        price_per_gb_second=tariff.price_per_gb_second,
        price_per_vcpu_second=tariff.price_per_vcpu_second,
        rounding_ms=tariff.rounding_ms,
        min_duration_ms=tariff.min_duration_ms,
        cold_start_policy=tariff.cold_start_policy.value,
        cold_start_rate_per_second=tariff.cold_start_rate_per_second,
        created_at=version.created_at,
        created_by=version.created_by,
    )


def version_ref_out(version: TariffVersion | None) -> VersionRefOut | None:
    if version is None:
        return None
    return VersionRefOut(version=version.version, valid_from=version.valid_from)
