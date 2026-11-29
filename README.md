# FaaS-биллинг

Бэкенд MVP биллинга FaaS-функций: приём событий, тарификация, отчёты. Полное описание
(стек, модель тарификации, дедупликация, деплой) появится на этапе 7.

Документы:

- [docs/API_CONTRACT.md](docs/API_CONTRACT.md) — контракт с фронтендом, главный источник;
- [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) — устройство бэкенда (частично устарел,
  при расхождении прав контракт);
- [docs/DECISIONS.md](docs/DECISIONS.md) — принятые решения по неоднозначным местам.

## Команды разработки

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
| Запустить API | `make run-api` | `uv run uvicorn --factory faas_billing.api.main:create_app --reload --port 8000` |
| Запустить воркер | `make run-worker` | `uv run python -m faas_billing.worker` |
| Сверка событий с агрегатом | `make reconcile` | `uv run python -m faas_billing.reconcile` |
| Генератор нагрузки | `make loadgen` | `uv run python -m faas_billing.loadgen --events 1000 --rps 200` |

Один тест: `uv run pytest tests/api/test_errors.py -k validation`.
Для локального запуска скопируйте `.env.example` в `.env`. Swagger: http://localhost:8000/docs.

Интеграционные тесты (маркер `integration`) поднимают PostgreSQL и NATS через
testcontainers, им нужен запущенный Docker.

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
