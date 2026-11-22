# Короткие команды разработки. На Windows без make те же команды есть в README.md.
.PHONY: install up down lint format typecheck test check run-api

install:
	uv sync

# Поднять PostgreSQL и NATS и дождаться healthcheck.
up:
	docker compose up -d --wait

down:
	docker compose down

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

run-api:
	uv run uvicorn --factory faas_billing.api.main:create_app --reload --port 8000
