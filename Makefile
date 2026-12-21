SHELL := /bin/bash
KYFAB_VM_SSH ?=

.PHONY: dev-vm-provision dev-vm-tunnel control-sync control-migrate control-check control-integration

dev-vm-provision:
	@test -n "$(KYFAB_VM_SSH)" || { echo "Set KYFAB_VM_SSH=user@vm-ip (for example: make dev-vm-provision KYFAB_VM_SSH=kyfab@192.168.64.10)."; exit 1; }
	tar -C deploy/vm -cf - ubuntu-24.04 | ssh "$(KYFAB_VM_SSH)" 'rm -rf /tmp/kyfab-vm-bootstrap && mkdir -p /tmp/kyfab-vm-bootstrap && tar -C /tmp/kyfab-vm-bootstrap -xf -'
	ssh -t "$(KYFAB_VM_SSH)" "sudo bash /tmp/kyfab-vm-bootstrap/ubuntu-24.04/provision-dev-services.sh"

dev-vm-tunnel:
	@test -n "$(KYFAB_VM_SSH)" || { echo "Set KYFAB_VM_SSH=user@vm-ip (for example: make dev-vm-tunnel KYFAB_VM_SSH=kyfab@192.168.64.10)."; exit 1; }
	ssh -N \
		-L 5432:127.0.0.1:5432 \
		-L 6379:127.0.0.1:6379 \
		-L 9000:127.0.0.1:9000 \
		-L 9001:127.0.0.1:9001 \
		"$(KYFAB_VM_SSH)"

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
