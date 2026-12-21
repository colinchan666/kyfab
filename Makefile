SHELL := /bin/bash
COMPOSE_DEV := docker compose -f deploy/docker/compose.dev.yml

.PHONY: dev-up dev-down dev-reset control-sync control-migrate control-check control-integration

dev-up:
	@command -v docker >/dev/null || { echo "Docker is required. Install Docker Desktop, OrbStack, or Colima with the Compose plugin."; exit 1; }
	@docker compose version >/dev/null 2>&1 || { echo "Docker Compose v2 is required."; exit 1; }
	$(COMPOSE_DEV) up -d
	@echo "Local dependencies started. Run 'make control-sync' and 'make control-migrate' next."

dev-down:
	$(COMPOSE_DEV) down

dev-reset:
	$(COMPOSE_DEV) down -v

control-sync:
	cd apps/control-plane && uv sync --extra dev

control-migrate:
	cd apps/control-plane && uv run alembic upgrade head

control-check:
	cd apps/control-plane && uv run ruff format --check .
	cd apps/control-plane && uv run ruff check .
	cd apps/control-plane && uv run mypy
	cd apps/control-plane && uv run pytest
	cd apps/control-plane && uv run alembic upgrade head --sql > /dev/null

control-integration:
	cd apps/control-plane && KYFAB_RUN_INTEGRATION=1 uv run pytest -m integration
