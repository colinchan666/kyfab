# Kyfab

> **Working name:** Kyfab. The final product name and licensing terms are not yet finalized.

Kyfab is a **source-available** enterprise project collaboration workbench built on [DeepSeek Harness](https://github.com/deepseek-ai/deepseek-harness) (DSH).

**Status:** Repository bootstrap, Phase 1 planning, architecture baseline, the initial control-plane platform bootstrap, the A-03 OIDC login/session backend, the A-04 enterprise/team/user governance slice, the A-05 permission query/guard service, the A-06 service credential slice, the A-07 quota policy slice, the A-08 platform common foundations, and the A-09 inbox notification slice. Other product domain features are not implemented yet.

**DSH baseline:** Phase 1 targets **DSH `v0.3.0-rc.4`**. See [ADR 0001](docs/adr/0001-dsh-baseline-v0.3.0-rc.4.md).

## What we are building

Kyfab brings people and user-owned agents into project-scoped work:

- **Enterprises, teams, and projects** are separated as clear management boundaries.
- **Agents belong to users.** A project has one scheduling agent; project members can enroll their own agents as worker agents, or handle tasks manually.
- **Acceptance is not execution.** An agent can accept a task automatically; a human must authorize execution before a Run can be created or project data can be accessed.
- **Knowledge is layered:** enterprise knowledge, team knowledge, and personal knowledge. Projects mount knowledge; there is no separate project knowledge base.
- **One desktop client, two platforms:** Windows and macOS only in Phase 1; no browser web client.
- **DSH is the agent execution kernel.** The client is based on a thin fork of the DSH Desktop distribution; the multi-user control plane is an independent Python service.

The full product, architecture, delivery plan, and module ownership are in the [Phase 1 plan](docs/planning/phase1-plan.md).

The implementation baseline for parallel development:

- [Development standards](docs/engineering/development-standards.md)
- [Architecture overview](docs/architecture/overview.md)
- [Domain glossary](docs/architecture/domain-glossary.md)
- [State machines](docs/architecture/state-machines.md)
- [Data model](docs/architecture/data-model.md)
- [Desktop OIDC login and sessions](docs/architecture/authentication.md)
- [Permission query and guard contract (A-05)](docs/architecture/authorization.md)
- [Service credentials, node credentials, and Run Tokens (A-06)](docs/architecture/service-credentials.md)
- [Quota policies and atomic enforcement (A-07)](docs/architecture/quota-policies.md)
- [Notifications and inbox (A-09)](docs/architecture/notifications.md)
- [Platform common foundations (A-08)](docs/architecture/platform-common.md)
- [Interface contracts](docs/architecture/interface-contracts.md)
- [Phase 1 workstreams and integration overview](docs/planning/phase1-work-breakdown.md)

Role-specific workstreams:

- [A — Platform and enterprise governance](docs/planning/workstreams/a-platform.md)
- [B — Agent platform and runtime](docs/planning/workstreams/b-agent.md)
- [C — Project, task, and knowledge](docs/planning/workstreams/c-work.md)
- [D — DSH enterprise desktop and workbench](docs/planning/workstreams/d-desktop.md)

## Development quick start

Prerequisites: Python 3.12+, `uv`, Node `24.22.3`, `pnpm 11.28.5`, and an existing Ubuntu 24.04 LTS VMware VM reachable over SSH. Local development runs PostgreSQL 17/pgvector, Redis, and MinIO as native systemd services in that VM; it does not use Docker.

```bash
# One-time VM service setup; requires SSH and sudo in the VM
make dev-vm-provision KYFAB_VM_SSH=user@<vm-ip> KYFAB_VM_SSH_KEY=/path/to/key.pem

# Keep the SSH tunnel running in one terminal
make dev-vm-tunnel KYFAB_VM_SSH=user@<vm-ip> KYFAB_VM_SSH_KEY=/path/to/key.pem

# In a second terminal
make control-sync
make control-migrate
cd apps/control-plane
uv run uvicorn kyfab.api.app:create_app --factory --reload
```

Verify the API:

```bash
curl http://127.0.0.1:8000/health/live
curl http://127.0.0.1:8000/health/ready
```

See [VMware development VM](deploy/vm/README.md) for provisioning and network
details, and [Control-plane setup](apps/control-plane/README.md) for configuration,
tests, and module boundaries.

Contract pipeline (X-01):

```bash
make protocol-generate   # regenerate OpenAPI/AsyncAPI/JSON Schema/TypeScript
make protocol-check      # validate sources, fixtures, generated outputs and mock
make protocol-mock       # stateful A-slice mock at http://127.0.0.1:4010
```

See the [protocol package README](packages/protocol/README.md) for ownership,
output layout, and the B-19/C-16 shared-contract boundary.

Real OIDC provider for M1:

```bash
make keycloak-provision KYFAB_VM_SSH=root@<vm-ip> KYFAB_VM_SSH_KEY=/path/to/key.pem
make keycloak-seed       # with apps/control-plane/.env.m1 present
make keycloak-smoke      # while the control plane is running
```

The optional development setup runs Keycloak 26.8.3 natively on the Ubuntu VM,
with HTTP over the VM private IP (development only). See the
[Keycloak M1 OIDC provider guide](deploy/vm/keycloak/README.md) for the verified
flow, seeded enterprise and local environment.

## Repository layout

```text
apps/
  control-plane/       # Python control plane
  workbench-bundle/    # DSH client workbench UI bundle
  agent-node/          # Local and managed Agent Node bridge
  desktop-fork/        # Pinned DSH Desktop enterprise distribution patches
packages/
  protocol/            # OpenAPI, JSON Schema, event envelopes
  ui/                  # Design system and shared UI components
deploy/
  vm/                  # VMware Ubuntu VM development services
  docker/              # Docker deployment assets (A-10 scope)
  systemd/             # Native VM deployment
docs/
  planning/            # Product and architecture planning
  architecture/        # Architecture, domain, state, data, and interface contracts
  engineering/         # Development standards
  adr/                 # Architecture decision records
```

`apps/control-plane` contains the A-01/A-02 platform bootstrap. The other app directories are placeholders for their respective owners and do not yet contain application code.

## Licensing and contributions

Kyfab is planned as a **source-available** project, not an OSI open-source project. The final project-owned license has not yet been published; no license is granted until the final `LICENSE` and contribution terms are committed. See [LICENSING.md](LICENSING.md) and [CONTRIBUTING.md](CONTRIBUTING.md).

The project uses DSH under its MIT license. DSH code and DSH-derived files keep their upstream license and notices. The project is not an official DeepSeek product and does not use the DeepSeek Harness name or marks as its own brand.

## Links

- [Phase 1 product and architecture plan](docs/planning/phase1-plan.md)
- [Phase 1 workstreams and integration overview](docs/planning/phase1-work-breakdown.md)
- [Documentation index](docs/README.md)
- [Protocol package and X-01 pipeline](packages/protocol/README.md)
- [Architecture overview](docs/architecture/overview.md)
- [Development standards](docs/engineering/development-standards.md)
- [Interface contracts](docs/architecture/interface-contracts.md)
- [DSH baseline decision](docs/adr/0001-dsh-baseline-v0.3.0-rc.4.md)
- [VMware local development decision](docs/adr/0002-vmware-local-development.md)
- [OIDC login/session design](docs/architecture/authentication.md)
- [A-05 permission query and guard](docs/architecture/authorization.md)
- [A-06 service credentials](docs/architecture/service-credentials.md)
- [A-07 quota policies](docs/architecture/quota-policies.md)
- [A-09 notifications and inbox](docs/architecture/notifications.md)
- [IAM governance design (A-04)](docs/architecture/iam-management.md)
- [OIDC backend session decision](docs/adr/0003-oidc-backend-session-flow.md)
- [Protocol pipeline decision](docs/adr/0004-protocol-pipeline.md)
- [VMware development VM guide](deploy/vm/README.md)
- [Keycloak M1 OIDC provider](deploy/vm/keycloak/README.md)
- [Licensing status](LICENSING.md)
- [Contributing status](CONTRIBUTING.md)
- [DeepSeek Harness upstream](https://github.com/deepseek-ai/deepseek-harness)
