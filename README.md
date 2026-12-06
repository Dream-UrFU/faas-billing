# FaaS-биллинг

Бэкенд MVP биллинга FaaS-функций. Платформа присылает события вызовов функций, бэкенд
считает стоимость каждого вызова по версии тарифа, хранит часовые агрегаты и отдаёт
дашборд, счёт за месяц с аудитом каждой строки и журнал приёма.

Документы:

- [docs/API_CONTRACT.md](docs/API_CONTRACT.md) — контракт с фронтендом, главный источник;
- [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) — устройство бэкенда (частично устарел,
  при расхождении прав контракт);
- [docs/DECISIONS.md](docs/DECISIONS.md) — принятые решения по неоднозначным местам.

## Запуск за три команды

Нужен только Docker.

```bash
docker compose --profile app up -d --build                      # PostgreSQL, NATS, миграции, API, воркер
docker compose --profile app run --rm api python -m faas_billing.seed   # план Standard и две функции, ключи печатаются один раз
docker compose --profile app run --rm api python -m faas_billing.loadgen --url http://api:8000 --events 1000
```

После этого:

- Swagger UI: http://localhost:8000/docs, спецификация: http://localhost:8000/openapi.json;
- дашборд: `GET http://localhost:8000/v1/usage/summary?from=...&to=...`;
- метрики воркера: http://localhost:9100.

Генератор нагрузки печатает эталон: сколько событий должно быть учтено и какой должна быть
сумма счёта по его плану. Сверка событий с агрегатом:
`docker compose --profile app run --rm api python -m faas_billing.reconcile`.

## Стек

Python 3.12, FastAPI, Pydantic v2, SQLAlchemy 2.0 (async, Core), asyncpg, Alembic,
PostgreSQL 16, NATS JetStream (nats-py), pydantic-settings, structlog, prometheus-client.
Тесты: pytest, pytest-asyncio, httpx, testcontainers. Качество: ruff, mypy (strict).
Зависимости: uv, `pyproject.toml`, `uv.lock`.

## Как устроено

```mermaid
flowchart LR
    P[платформа / loadgen] -->|POST /v1/events| API
    API -->|одно сообщение на запрос| Q[(JetStream EVENTS)]
    Q -->|pull, пачки до 2000 событий| W[worker]
    W -->|одна транзакция на пачку| DB[(PostgreSQL)]
    UI[фронтенд] -->|GET /v1/...| API
    API --> DB
```

| Процесс | Команда | Что делает |
| --- | --- | --- |
| api | `uvicorn --factory faas_billing.api.main:create_app` | Приём событий, дашборд, функции, тарифы, счёт, журналы |
| worker | `python -m faas_billing.worker` | Дедупликация, выбор версии тарифа, расчёт, агрегаты, журнал приёма |
| migrate | `alembic upgrade head` | Схема БД |
| loadgen | `python -m faas_billing.loadgen` | Поток событий с дублями, конфликтами и опозданиями |

Все процессы собираются в один Docker-образ, команда задаётся в compose.

## Структура

```
src/faas_billing/
  pricing/    формула тарификации: чистые функции без ввода-вывода, единственное место расчёта
  domain/     сущности, ошибки и правила (dataclass, без фреймворков)
  ingest/     приём пачки: окно времени, сборка сообщения для очереди
  rating/     сценарий воркера (processor.py) и кэш тарифов (tariff_cache.py)
  reports/    потребление, статистика функции, счёт и аудит строки, сверка
  catalog/    API-ключи функций
  storage/    SQLAlchemy Core: таблицы и запросы
  queue/      NATS JetStream: стрим, публикация, формат сообщения
  api/        FastAPI: роутеры, Pydantic-схемы, единый формат ошибок
  worker/     цикл воркера
  loadgen/    генератор нагрузки
migrations/   Alembic: схема на чистом SQL со всеми ограничениями
tests/        unit/, api/, integration/, e2e/
deploy/       docker-compose.prod.yml (бэкенд + фронтенд, Traefik в профиле), .env.example
```

## Модель тарификации

Формула из раздела 4 контракта живёт в [pricing/formula.py](src/faas_billing/pricing/formula.py),
её используют воркер, калькулятор (`POST /v1/plans/calculate`) и аудит строки счёта.

```
exec_ms  = max(min_duration_ms, round_up(duration_ms, rounding_ms))
init_bms = round_up(init_ms, rounding_ms)
gb       = memory_mb / 1024

calls      = price_per_call
duration   = exec_ms · price_per_ms
memory     = exec_ms / 1000 · gb   · price_per_gb_second
cpu        = exec_ms / 1000 · vcpu · price_per_vcpu_second
cold_start = 0                                              (free)
           | init_bms · price_per_ms
             + init_bms / 1000 · (gb · price_per_gb_second + vcpu · price_per_vcpu_second)  (as_duration)
           | init_bms / 1000 · cold_start_rate_per_second    (separate_rate)

cost = calls + duration + memory + cpu + cold_start
```

**Пример.** Событие 455 мс, инициализация 320 мс, 512 МБ, 0,5 vCPU по версии 3 плана
Standard (0.0000002 за вызов, 0.000000001 за мс, 0.0000166 за ГБ·с, 0.000018 за vCPU·с,
`as_duration`, шаг и минимум 1 мс):

| Часть | Расчёт | Стоимость |
| --- | --- | --- |
| calls | 0.0000002 | 0.0000002000 |
| duration | 455 · 0.000000001 | 0.0000004550 |
| memory | 0.455 · 0.5 · 0.0000166 | 0.0000037765 |
| cpu | 0.455 · 0.5 · 0.000018 | 0.0000040950 |
| cold_start | 320 · 0.000000001 + 0.32 · (0.5 · 0.0000166 + 0.5 · 0.000018) | 0.0000058560 |
| **итого** | | **0.0000143825** |

Правила точности:

- деньги только в `Decimal` (из `str` или `int`), в JSON — строки;
- расчёт внутри `pricing` точный: 60 значащих цифр и ловушка `Inexact` — потеря точности
  даёт исключение, а не тихое округление;
- каждая часть события округляется до 10 знаков half-up, стоимость события — сумма частей;
- в сводке, калькуляторе и счёте каждая часть округляется до 4 знаков, итог — сумма
  округлённых частей;
- событие считается по версии тарифа, действовавшей на его `start_ts`; новая версия
  начинает действовать не раньше чем через 60 секунд, версии неизменяемы.

## Как работает дедупликация

- **Ключ** — пара `(function_id, invocation_id)`. Это первичный ключ таблицы `usage_events`,
  то есть уникальный индекс в PostgreSQL. Очередь дубли не отбрасывает (`Nats-Msg-Id` не
  ставится): каждый повтор доходит до воркера и попадает в журнал.
- **Воркер** обрабатывает пачку в одной транзакции
  ([rating/processor.py](src/faas_billing/rating/processor.py)):
  1. `INSERT ... ON CONFLICT DO NOTHING RETURNING` — база сама говорит, какие события новые;
  2. новые события тарифицируются, их стоимость и часовой агрегат записываются, в журнал
     идёт `accepted`;
  3. невставленные события сравниваются с сохранённой строкой: те же данные — `duplicate`,
     другие — `duplicate` с причиной `conflict`; учтено всегда первое событие;
  4. COMMIT, и только потом ack сообщений в NATS.
- **Повторы внутри пачки и запроса**: первое вхождение ключа (по порядку сообщений, внутри
  запроса — по номеру события) идёт во вставку, остальные сравниваются после неё.
- **Повторная доставка** после падения воркера до ack ничего не меняет: события упираются в
  первичный ключ, строки журнала — в уникальный индекс `(request_id, item_index)`. Если воркер
  упал до COMMIT, транзакция откатилась, и сообщение просто обработается заново.
- **Сверка** (`python -m faas_billing.reconcile`) сравнивает суммы по сырым событиям с часовым
  агрегатом по каждому часу, функции и версии тарифа.

## Разработка

Python 3.12 и зависимости ставит uv. На Windows `make` обычно нет, поэтому рядом указаны
команды без него.

| Действие | make | Без make |
| --- | --- | --- |
| Установить зависимости | `make install` | `uv sync` |
| Поднять PostgreSQL и NATS | `make up` | `docker compose up -d --wait` |
| Остановить их | `make down` | `docker compose down` |
| Применить миграции | `make migrate` | `uv run alembic upgrade head` |
| Начальные данные | `make seed` | `uv run python -m faas_billing.seed` |
| Линтер и формат | `make lint` | `uv run ruff check .` и `uv run ruff format --check .` |
| Отформатировать | `make format` | `uv run ruff format .` и `uv run ruff check --fix .` |
| Типы | `make typecheck` | `uv run mypy` |
| Тесты | `make test` | `uv run pytest` |
| Всё перед коммитом | `make check` | три команды выше |
| Все проверки CI и сборка образа | `make ci` | проверки выше и `docker build -t faas-billing:ci .` |
| Запустить API | `make run-api` | `uv run uvicorn --factory faas_billing.api.main:create_app --reload --port 8000` |
| Запустить воркер | `make run-worker` | `uv run python -m faas_billing.worker` |
| Сверка событий с агрегатом | `make reconcile` | `uv run python -m faas_billing.reconcile` |
| Генератор нагрузки | `make loadgen` | `uv run python -m faas_billing.loadgen --events 1000 --rps 200` |

Для запуска через uv скопируйте `.env.example` в `.env`.

Тесты:

| Каталог | Что проверяет | Нужен Docker |
| --- | --- | --- |
| `tests/unit` | формула, правила, кэш тарифов, кодек сообщений, генератор, слои | нет |
| `tests/api` | формат ошибок, приём событий с заглушками БД и очереди | нет |
| `tests/integration` | схема и ограничения БД, воркер, все эндпоинты на настоящих PostgreSQL и NATS | да |
| `tests/e2e` | генератор → API → JetStream → воркер → счёт совпадает с эталоном, сверка пустая | да |

Один тест: `uv run pytest tests/api/test_errors.py -k validation`.

## Деплой

Один сервер с Docker: `docker compose` поднимает бэкенд и фронтенд. На боевом сервере
порты 80 и 443 держит общий Caddy из `/srv/edge`: он выпускает сертификат и проксирует
домен в контейнеры `faas-billing-prod-api-1` и `faas-billing-prod-ui-1` через сеть
`faas-billing-prod_default`. Если отдельного прокси нет, есть встроенный Traefik в профиле
`legacy-edge` (`--profile legacy-edge`): он настраивается флагами и `labels`, без файлов
конфигурации, и сам выпускает сертификат Let's Encrypt.

На `https://DOMAIN` пути `/v1`, `/docs` и `/openapi.json` идут в API, остальное — во фронтенд.
HTTP перенаправляется на HTTPS. `/healthz`, `/readyz` и `/metrics` наружу не публикуются.

Репозитории клонируются рядом (другой путь к фронтенду: `FRONTEND_DIR` в `deploy/.env`):

```
faas-billing/
faas-billing-frontend/
```

A-запись домена должна указывать на сервер, порты 80 и 443 открыты. Затем из корня
`faas-billing`:

```bash
cp deploy/.env.example deploy/.env    # DOMAIN, POSTGRES_PASSWORD, по желанию ACME_EMAIL
docker compose -f deploy/docker-compose.prod.yml --env-file deploy/.env up -d --build
docker compose -f deploy/docker-compose.prod.yml --env-file deploy/.env run --rm api python -m faas_billing.seed
```

Демо-данные для показа:
`docker compose -f deploy/docker-compose.prod.yml --env-file deploy/.env run --rm api python -m faas_billing.loadgen --url http://api:8000 --events 1000`.

Порядок старта: PostgreSQL и NATS → миграции → API (2 процесса uvicorn) и воркер →
фронтенд.

**CI/CD.** GitHub Actions (`.github/workflows/ci.yml`) на каждый pull request гоняет ruff,
mypy, тесты и сборку образа. Пуш в `main` после зелёных проверок выкатывается на сервер:
rsync кода в `DEPLOY_BACKEND_PATH` под пользователем `deploy`, затем
`docker compose up -d --build --wait` и проверка через внешний прокси. Фронтенд выкатывается так же
из своего репозитория. `deploy/.env` с паролями живёт только на сервере. Настройки — в
секретах (`DEPLOY_SSH_KEY`, `DEPLOY_KNOWN_HOSTS`) и переменных (`DEPLOY_HOST`, `DEPLOY_USER`,
`DEPLOY_DOMAIN`, `DEPLOY_BACKEND_PATH`, `DEPLOY_FRONTEND_PATH`) репозитория. Воркеров можно запустить несколько: `--scale worker=2`, корректность
сохраняется, потому что запись идемпотентна.

## Правила кода

- Деньги только в `Decimal`, созданном из `str` или `int`. Ни одного float в денежных
  расчётах, сравнениях и сериализации. В JSON суммы и ставки — строки.
- Стоимость считается только в модуле `pricing` (чистые функции без ввода-вывода). Воркер,
  калькулятор и аудит строки счёта вызывают его, формула больше нигде не повторяется.
- Запись события идемпотентна: пачка в одной транзакции, вставка с
  `ON CONFLICT DO NOTHING`, ack в NATS только после COMMIT. Дедупликация только в БД.
- `domain` и `pricing` не импортируют FastAPI, SQLAlchemy, NATS и Pydantic. Pydantic-модели
  живут только в `api`. Это проверяет `tests/unit/test_layers.py`.
- Время везде в UTC и с часовым поясом, наивные datetime запрещены.
- Делаем только то, что есть в контракте.
- Тесты не пропускаются и не помечаются skip. Типы не ослабляются ради mypy (`Any`,
  `type: ignore`) без комментария, почему иначе нельзя. Секреты и `.env` не коммитятся.
