# Kyfab documentation

This directory contains the Phase 1 product, architecture, and engineering baseline.

## Product and plan

- [Phase 1 product and architecture plan](planning/phase1-plan.md)
- [Phase 1 workstreams and integration overview](planning/phase1-work-breakdown.md)
  - [A — Platform and enterprise governance](planning/workstreams/a-platform.md)
  - [B — Agent platform and runtime](planning/workstreams/b-agent.md)
  - [C — Project, task, and knowledge](planning/workstreams/c-work.md)
  - [D — DSH enterprise desktop and workbench](planning/workstreams/d-desktop.md)

## Architecture

- [Architecture overview](architecture/overview.md)
- [Domain glossary](architecture/domain-glossary.md)
- [State machines](architecture/state-machines.md)
- [Data model](architecture/data-model.md)
- [Desktop OIDC login and sessions](architecture/authentication.md)
- [权限查询与授权守卫（A-05）](architecture/authorization.md)
- [服务身份、节点凭据与 Run Token（A-06）](architecture/service-credentials.md)
- [配额策略与原子执行（A-07）](architecture/quota-policies.md)
- [通知与收件箱（A-09）](architecture/notifications.md)
- [平台公共基础（A-08）](architecture/platform-common.md)
- [企业、团队与成员治理 API（A-04）](architecture/iam-management.md)
- [Interface contracts](architecture/interface-contracts.md)
- [ADR 0001: DSH baseline](adr/0001-dsh-baseline-v0.3.0-rc.4.md)
- [ADR 0002: VMware local development](adr/0002-vmware-local-development.md)
- [ADR 0003: OIDC backend session flow](adr/0003-oidc-backend-session-flow.md)
- [ADR 0004: Protocol pipeline](adr/0004-protocol-pipeline.md)
- [ADR 0006: C-02/C-03 review A follow-ups](adr/0006-c02-c03-review-a-followups.md)

## Engineering

- [Development standards](engineering/development-standards.md)
- [Control-plane migration runbook](../deploy/migrations/README.md)
- [Control-plane platform bootstrap](../apps/control-plane/README.md)
- [VMware development VM](../deploy/vm/README.md)
- [Keycloak M1 OIDC provider](../deploy/vm/keycloak/README.md)
- [Protocol package and X-01 pipeline](../packages/protocol/README.md)

## Licensing

- [Licensing status](../LICENSING.md)

These documents are the shared baseline for parallel implementation. Cross-module contract changes follow the change-control process in the development standards and interface-contracts documents.
