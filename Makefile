SHELL := /bin/bash
KYFAB_VM_SSH ?=
KYFAB_VM_SSH_KEY ?=
KYFAB_VM_SSH_OPTS ?=
KYFAB_GITHUB_RELEASE_PREFIX ?=
KYFAB_TUNNEL_DB_PORT ?= 5432
KYFAB_TUNNEL_REDIS_PORT ?= 6379
KYFAB_TUNNEL_S3_PORT ?= 9000
KYFAB_TUNNEL_S3_CONSOLE_PORT ?= 9001
SSH_COMMAND = ssh $(KYFAB_VM_SSH_OPTS)
ifneq ($(KYFAB_VM_SSH_KEY),)
SSH_COMMAND += -i "$(KYFAB_VM_SSH_KEY)" -o IdentitiesOnly=yes
endif
PROVISION_ENV = $(if $(KYFAB_GITHUB_RELEASE_PREFIX),GITHUB_RELEASE_PREFIX='$(KYFAB_GITHUB_RELEASE_PREFIX)')

.PHONY: dev-vm-provision dev-vm-tunnel control-sync control-migrate control-check control-integration protocol-generate protocol-check protocol-test protocol-mock agent-node-test agent-node-poc-test keycloak-provision keycloak-seed keycloak-smoke

dev-vm-provision:
	@test -n "$(KYFAB_VM_SSH)" || { echo "Set KYFAB_VM_SSH=user@vm-ip (for example: make dev-vm-provision KYFAB_VM_SSH=user@192.168.64.10)."; exit 1; }
	tar -C deploy/vm -cf - ubuntu-24.04 | $(SSH_COMMAND) "$(KYFAB_VM_SSH)" 'rm -rf /tmp/kyfab-vm-bootstrap && mkdir -p /tmp/kyfab-vm-bootstrap && tar -C /tmp/kyfab-vm-bootstrap -xf -'
	$(SSH_COMMAND) -t "$(KYFAB_VM_SSH)" 'if [ "$$(id -u)" -eq 0 ]; then env $(PROVISION_ENV) bash /tmp/kyfab-vm-bootstrap/ubuntu-24.04/provision-dev-services.sh; else sudo env $(PROVISION_ENV) bash /tmp/kyfab-vm-bootstrap/ubuntu-24.04/provision-dev-services.sh; fi'

dev-vm-tunnel:
	@test -n "$(KYFAB_VM_SSH)" || { echo "Set KYFAB_VM_SSH=user@vm-ip (for example: make dev-vm-tunnel KYFAB_VM_SSH=user@192.168.64.10)."; exit 1; }
	$(SSH_COMMAND) -N \
		-L $(KYFAB_TUNNEL_DB_PORT):127.0.0.1:5432 \
		-L $(KYFAB_TUNNEL_REDIS_PORT):127.0.0.1:6379 \
		-L $(KYFAB_TUNNEL_S3_PORT):127.0.0.1:9000 \
		-L $(KYFAB_TUNNEL_S3_CONSOLE_PORT):127.0.0.1:9001 \
		"$(KYFAB_VM_SSH)"

control-sync:
	cd apps/control-plane && uv sync --extra dev

control-migrate:
	cd apps/control-plane && uv run python ../../deploy/migrations/preflight_work_projects.py
	cd apps/control-plane && uv run alembic upgrade head

control-check:
	cd apps/control-plane && uv run ruff format --check .
	cd apps/control-plane && uv run ruff check .
	cd apps/control-plane && uv run mypy
	cd apps/control-plane && uv run pytest
	cd apps/control-plane && uv run alembic upgrade head --sql > /dev/null

control-integration:
	cd apps/control-plane && KYFAB_RUN_INTEGRATION=1 uv run pytest -m integration

protocol-generate:
	cd apps/control-plane && uv run python ../../packages/protocol/scripts/build.py
	pnpm run protocol:generate

protocol-check:
	cd apps/control-plane && uv run python ../../packages/protocol/scripts/build.py --check
	pnpm run protocol:check
	cd apps/control-plane && uv run pytest ../../packages/protocol/tests
	$(MAKE) agent-node-poc-test
	$(MAKE) agent-node-test

agent-node-test:
	pnpm --filter @kyfab/agent-node run build
	pnpm --filter @kyfab/agent-node run test

agent-node-poc-test:
	python3 apps/agent-node/poc/test_bounded_reader.py

protocol-test:
	cd apps/control-plane && uv run pytest ../../packages/protocol/tests

protocol-mock:
	cd apps/control-plane && uv run python ../../packages/protocol/scripts/mock_server.py

keycloak-provision:
	@test -n "$(KYFAB_VM_SSH)" || { echo "Set KYFAB_VM_SSH=user@vm-ip (for example: make keycloak-provision KYFAB_VM_SSH=root@192.168.64.10)."; exit 1; }
	tar -C deploy/vm -cf - keycloak | $(SSH_COMMAND) "$(KYFAB_VM_SSH)" 'rm -rf /tmp/kyfab-keycloak && mkdir -p /tmp/kyfab-keycloak && tar -C /tmp/kyfab-keycloak -xf -'
	$(SSH_COMMAND) -t "$(KYFAB_VM_SSH)" 'if [ "$$(id -u)" -eq 0 ]; then bash /tmp/kyfab-keycloak/keycloak/install-keycloak.sh; else sudo bash /tmp/kyfab-keycloak/keycloak/install-keycloak.sh; fi'
	$(SSH_COMMAND) -t "$(KYFAB_VM_SSH)" 'if [ "$$(id -u)" -eq 0 ]; then bash /tmp/kyfab-keycloak/keycloak/configure-m1.sh; else sudo bash /tmp/kyfab-keycloak/keycloak/configure-m1.sh; fi'

keycloak-seed:
	cd apps/control-plane && set -a && source .env.m1 && set +a && uv run python ../../deploy/vm/keycloak/seed-dev-enterprise.py

keycloak-smoke:
	cd apps/control-plane && set -a && source .env.m1 && set +a && uv run python ../../deploy/vm/keycloak/m1_smoke.py
