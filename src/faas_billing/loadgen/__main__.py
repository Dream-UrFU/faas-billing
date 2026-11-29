"""Генератор нагрузки: python -m faas_billing.loadgen --url http://localhost:8000 --events 1000

Создаёт свой план и функции через API, шлёт поток событий с холодными стартами, дублями,
конфликтами, опозданиями и невалидными событиями и печатает отчёт с эталоном: сколько
событий должно быть учтено и какой должна быть сумма счёта по месяцам.
"""

import argparse
import asyncio
import json
import sys

import httpx

from faas_billing.domain.timeutil import utc_now
from faas_billing.loadgen.generator import LoadConfig
from faas_billing.loadgen.runner import run


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Генератор нагрузки для FaaS-биллинга")
    parser.add_argument("--url", default="http://localhost:8000", help="адрес API")
    parser.add_argument("--events", type=int, default=1000, help="сколько событий отправить")
    parser.add_argument("--rps", type=float, default=100, help="событий в секунду, 0 — без паузы")
    parser.add_argument("--functions", type=int, default=3, help="сколько функций создать")
    parser.add_argument("--batch-size", type=int, default=50, help="событий в одном запросе")
    parser.add_argument("--cold-ratio", type=float, default=0.1, help="доля холодных стартов")
    parser.add_argument("--dup-ratio", type=float, default=0.1, help="доля повторов")
    parser.add_argument("--conflict-ratio", type=float, default=0.02,
                        help="доля повторов id с другими данными")  # fmt: skip
    parser.add_argument("--late-ratio", type=float, default=0.05,
                        help="доля опоздавших событий (до 29 дней)")  # fmt: skip
    parser.add_argument("--invalid-ratio", type=float, default=0.02, help="доля невалидных")
    parser.add_argument("--seed", type=int, default=42, help="seed: тот же seed — тот же поток")
    return parser


async def _main(args: argparse.Namespace) -> None:
    config = LoadConfig(
        events=args.events,
        functions=args.functions,
        cold_ratio=args.cold_ratio,
        dup_ratio=args.dup_ratio,
        conflict_ratio=args.conflict_ratio,
        late_ratio=args.late_ratio,
        invalid_ratio=args.invalid_ratio,
        seed=args.seed,
    )
    # trust_env=False: генератор ходит в API напрямую. Иначе httpx берёт системный прокси
    # (на Windows — из реестра) и отправляет через него даже запросы на localhost.
    async with httpx.AsyncClient(base_url=args.url, timeout=30, trust_env=False) as client:
        report = await run(client, config, utc_now(), args.batch_size, args.rps)
    sys.stdout.write(json.dumps(report.as_json(), ensure_ascii=False, indent=2) + "\n")


if __name__ == "__main__":
    asyncio.run(_main(_parser().parse_args()))
