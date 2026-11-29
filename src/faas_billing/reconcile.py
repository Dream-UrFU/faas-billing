"""Сверка из командной строки: python -m faas_billing.reconcile [--from ISO] [--to ISO]

Печатает расхождения между суммой по событиям и часовым агрегатом. Код выхода 0, если
расхождений нет, и 1, если есть.
"""

import argparse
import asyncio
import json
import sys

from sqlalchemy.ext.asyncio import create_async_engine

from faas_billing.config import DatabaseSettings
from faas_billing.domain.timeutil import isoformat_ms, parse_iso
from faas_billing.storage.reports_store import PgReportsStore


async def _main(args: argparse.Namespace) -> int:
    engine = create_async_engine(DatabaseSettings().database_url)
    try:
        mismatches = await PgReportsStore(engine).reconcile(
            parse_iso(args.from_ts) if args.from_ts else None,
            parse_iso(args.to_ts) if args.to_ts else None,
        )
    finally:
        await engine.dispose()
    report = [
        {
            "function_id": str(m.function_id),
            "tariff_version_id": str(m.tariff_version_id),
            "bucket": isoformat_ms(m.bucket),
            "events_calls": m.events_calls,
            "hourly_calls": m.hourly_calls,
            "events_cost": None if m.events_cost is None else format(m.events_cost, "f"),
            "hourly_cost": None if m.hourly_cost is None else format(m.hourly_cost, "f"),
        }
        for m in mismatches
    ]
    sys.stdout.write(json.dumps({"mismatches": report}, ensure_ascii=False, indent=2) + "\n")
    return 1 if mismatches else 0


def main() -> None:
    parser = argparse.ArgumentParser(description="Сверка событий с часовым агрегатом")
    parser.add_argument("--from", dest="from_ts", help="начало периода, ISO 8601 с часовым поясом")
    parser.add_argument("--to", dest="to_ts", help="конец периода, ISO 8601 с часовым поясом")
    sys.exit(asyncio.run(_main(parser.parse_args())))


if __name__ == "__main__":
    main()
