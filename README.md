# Kyfab

> **Working name:** Kyfab. The final product name and licensing terms are not yet finalized.

Kyfab is a **source-available** enterprise project collaboration workbench built on [DeepSeek Harness](https://github.com/deepseek-ai/deepseek-harness) (DSH).

**Status:** Repository bootstrap, Phase 1 planning, and v0.1 architecture/engineering baseline. No application code yet.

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
- [Interface contracts](docs/architecture/interface-contracts.md)
- [Phase 1 workstreams and integration overview](docs/planning/phase1-work-breakdown.md)

Role-specific workstreams:

- [A — Platform and enterprise governance](docs/planning/workstreams/a-platform.md)
- [B — Agent platform and runtime](docs/planning/workstreams/b-agent.md)
- [C — Project, task, and knowledge](docs/planning/workstreams/c-work.md)
- [D — DSH enterprise desktop and workbench](docs/planning/workstreams/d-desktop.md)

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
  docker/              # Docker Compose deployment
  systemd/             # Native VM deployment
docs/
  planning/            # Product and architecture planning
  architecture/        # Architecture, domain, state, data, and interface contracts
  engineering/         # Development standards
  adr/                 # Architecture decision records
```

The directories are placeholders for Phase 1 delivery; their presence does not imply that the code exists yet.

## Licensing and contributions

Kyfab is planned as a **source-available** project, not an OSI open-source project. The final project-owned license has not yet been published; no license is granted until the final `LICENSE` and contribution terms are committed. See [LICENSING.md](LICENSING.md) and [CONTRIBUTING.md](CONTRIBUTING.md).

The project uses DSH under its MIT license. DSH code and DSH-derived files keep their upstream license and notices. The project is not an official DeepSeek product and does not use the DeepSeek Harness name or marks as its own brand.

## Links

- [Phase 1 product and architecture plan](docs/planning/phase1-plan.md)
- [Phase 1 workstreams and integration overview](docs/planning/phase1-work-breakdown.md)
- [Documentation index](docs/README.md)
- [Architecture overview](docs/architecture/overview.md)
- [Development standards](docs/engineering/development-standards.md)
- [Interface contracts](docs/architecture/interface-contracts.md)
- [DSH baseline decision](docs/adr/0001-dsh-baseline-v0.3.0-rc.4.md)
- [Licensing status](LICENSING.md)
- [Contributing status](CONTRIBUTING.md)
- [DeepSeek Harness upstream](https://github.com/deepseek-ai/deepseek-harness)
