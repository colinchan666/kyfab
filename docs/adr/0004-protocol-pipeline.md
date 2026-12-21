# 0004. Generate the W2 contract cut from checked-in protocol sources

- Status: Accepted
- Date: 2026-12-21

## Context

X-01 is responsible for a machine-readable contract cut that B/C/D can consume
independently. A owns the protocol infrastructure and common envelopes; B owns
B-19 Agent/Runtime/Run/message contracts; C owns C-16 Task/Knowledge contracts.
The W2 cut cannot be complete until the B-19 and C-16 slices are merged.

## Decision

- Contract sources live under `packages/protocol/contracts/`; generated files
  live under `packages/protocol/generated/` and are committed for consumers.
- The A first slice is an OpenAPI 3.1 document plus an AsyncAPI 3.1 document.
  Python validation checks OpenAPI and fixtures and exports standalone JSON
  Schemas with local `$defs`/`$ref` bundles. Node tooling validates AsyncAPI
  and generates TypeScript types from OpenAPI and the event schemas.
- A stateful mock server in `packages/protocol/scripts/mock_server.py` implements
  the A auth/session, IAM, and audit slice. It is the fake OIDC/IAM surface for
  B/C/D development until their real integration tasks.
- The first A slice covers shared error envelopes, auth/session and `/me`,
  enterprise/team/member APIs, audit-event reads, and the common domain-event
  envelope. A-05 permission decisions, A-06 Run/Runtime credentials, A-07
  quotas, and A-09 notifications remain pending A-owned W2 inputs.
- B-19/C-16 are peer domain slices. They may use A schema references published
  by X-01, but do not depend on A implementation tasks. The complete W2 cut is
  gated on all three slices.

## Consequences

- `pnpm install` and `uv sync --extra dev` are needed to regenerate or validate
  contracts. CI has a dedicated protocol job.
- Hand edits to `packages/protocol/generated/` are forbidden; `make
  protocol-check` fails on stale generated files.
- The mock server is a development fixture only and does not provide real
  identity or security guarantees.
- Contract changes remain subject to the existing DRI/change-control rules.
