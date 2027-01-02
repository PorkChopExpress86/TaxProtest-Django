.PHONY: help env build up dev down test lint fmt type check migrations-check ingest refresh shell logs clean

# On Windows, Python is "python", and "python3" can be a Microsoft Store link that only prints a message.
PYTHON = $(shell python3 -c "" >/dev/null 2>&1 && echo python3 || echo python)

help:
	@echo "Docker-first commands:"
	@echo "  make env       - create .env and generate missing secrets"
	@echo "  make build     - build Docker images"
	@echo "  make up        - start postgres + production app"
	@echo "  make dev       - start postgres + dev app"
	@echo "  make down      - stop compose stack"
	@echo "  make test      - run pytest inside dev container"
	@echo "  make lint      - run ruff + black check inside dev container"
	@echo "  make fmt       - auto-format inside dev container"
	@echo "  make type      - run mypy inside dev container"
	@echo "  make check     - run lint, type and migration checks; scripts/dc gates runs all quality gates"
	@echo "  make ingest    - run Postgres ingestion container"
	@echo "  make refresh   - run refresh container"
	@echo "  make shell     - open shell in dev container"
	@echo "  make logs      - follow dev app logs"

env:
	$(PYTHON) scripts/env_setup.py

build:
	docker compose build

up:
	docker compose up -d postgres web

dev:
	docker compose up -d postgres taxprotest-dev

down:
	docker compose down

test:
	bash scripts/dc pytest -q

lint:
	bash scripts/dc ruff check .
	bash scripts/dc black --check .

fmt:
	bash scripts/dc fmt

type:
	bash scripts/dc mypy taxprotest counties

migrations-check:
	bash scripts/dc python manage.py makemigrations --check --dry-run

check: lint type migrations-check

ingest:
	docker compose up -d postgres
	docker compose run --rm ingest

refresh:
	docker compose run --rm refresh

shell:
	bash scripts/dc bash

logs:
	docker compose logs -f taxprotest-dev

clean:
	docker compose down --remove-orphans
