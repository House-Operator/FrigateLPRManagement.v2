.DEFAULT_GOAL := help
.PHONY: help install lint typecheck contracts test test-unit test-integration cov \
        dev services up down migrate revision fmt check e2e

help: ## Show this help
	@grep -E '^[a-zA-Z_-]+:.*?## .*$$' $(MAKEFILE_LIST) | \
		awk 'BEGIN {FS = ":.*?## "}; {printf "  \033[36m%-18s\033[0m %s\n", $$1, $$2}'

install: ## Install all deps (incl. dev) into the uv venv
	uv sync

fmt: ## Auto-format + autofix lint
	uv run ruff format app tests
	uv run ruff check --fix app tests

lint: ## Lint (ruff) + format check
	uv run ruff check app tests
	uv run ruff format --check app tests

typecheck: ## mypy strict
	uv run mypy app

contracts: ## import-linter hexagonal contracts
	uv run lint-imports

test-unit: ## Fast pure-policy unit tests (no I/O)
	uv run pytest tests/unit -q

test-integration: ## Integration tests (needs postgres + redis)
	uv run pytest tests/integration -q

test: ## All three layers with the 90% coverage gate (needs postgres + redis, see `make services`)
	uv run pytest --cov=app

e2e: ## E2E tests (needs postgres + redis)
	uv run pytest tests/e2e -q

cov: ## Tests with coverage report
	uv run pytest --cov=app --cov-report=term-missing

check: lint typecheck contracts test ## Everything CI runs

services: ## Start dev datastores + mosquitto (host-exposed)
	docker compose -f docker-compose.yml -f docker-compose.dev.yml up -d postgres redis mosquitto

dev: services migrate ## Run the app on the host against dev services
	uv run uvicorn app.main:app --reload --host 0.0.0.0 --port 8000

migrate: ## Apply DB migrations (advisory-locked)
	uv run python -m app.db_migrate

revision: ## Autogenerate a migration: make revision m="message"
	uv run alembic revision --autogenerate -m "$(m)"

up: ## Build + run the full stack in Docker
	docker compose up --build -d

down: ## Stop the stack
	docker compose down && docker rmi frigatelprmanagementv2-app:latest
