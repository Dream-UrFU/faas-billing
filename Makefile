# Короткие команды разработки. На Windows без make те же команды есть в README.md.
.PHONY: install up down migrate seed lint format typecheck test check image ci run-api run-worker reconcile loadgen

IMAGE ?= faas-billing:ci

install:
	uv sync

# Поднять PostgreSQL и NATS и дождаться healthcheck.
up:
	docker compose up -d --wait

down:
	docker compose down

# Применить миграции схемы БД.
migrate:
	uv run alembic upgrade head

# План Standard (версии 1–3) и две функции; ключи печатаются один раз.
seed:
	uv run python -m faas_billing.seed

lint:
	uv run ruff check .
	uv run ruff format --check .

format:
	uv run ruff format .
	uv run ruff check --fix .

typecheck:
	uv run mypy

test:
	uv run pytest

# Всё, что должно быть зелёным перед коммитом.
check: lint typecheck test

image:
	docker build -t $(IMAGE) .

# Все проверки CI одной целью: ruff check, ruff format --check, mypy, pytest
# (вместе с интеграционными и сквозным тестами, нужен Docker) и сборка образа.
ci: lint typecheck test image

run-api:
	uv run uvicorn --factory faas_billing.api.main:create_app --reload --port 8000

run-worker:
	uv run python -m faas_billing.worker

# Сверка событий с часовым агрегатом: код выхода 1 при расхождениях.
reconcile:
	uv run python -m faas_billing.reconcile

# Поток событий с дублями, конфликтами и опозданиями; печатает эталон для сверки.
loadgen:
	uv run python -m faas_billing.loadgen --url http://localhost:8000 --events 1000 --rps 200
