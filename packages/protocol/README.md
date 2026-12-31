# Kyfab protocol

X-01 contract pipeline, the merged A/B/C contract source, fixtures, mocks, and
generated cross-language artifacts.

> Status: **W2 draft**. The A-owned contract input is complete and mockable,
> covering A-03 through A-09: auth/session, IAM and enterprise governance,
> permission decisions, service credentials/Run Token claims, quota policies,
> notifications, and the shared audit/event envelopes. The C-owned work
> surface (C-16) and the B-owned agent surface (B-19: agents, project agent
> directory, runs, tool approvals, gateway/A2A/MCP component contracts) are
> merged into the single contract source, so the W2 contract cut is complete
> pending review. W4 freeze follows the M1 PoC. Contract changes follow the
> change-control process in the
> [development standards](../../docs/engineering/development-standards.md).

The normative semantic source is [interface contracts](../../docs/architecture/interface-contracts.md).
Authentication detail is in [desktop OIDC login and sessions](../../docs/architecture/authentication.md).
Permission query and guard semantics are in [permission query and guard](../../docs/architecture/authorization.md).
Service credentials, quota policies, and notifications are in
[service credentials](../../docs/architecture/service-credentials.md),
[quota policies](../../docs/architecture/quota-policies.md), and
[notifications](../../docs/architecture/notifications.md).
The pipeline decision is recorded in [ADR 0004](../../docs/adr/0004-protocol-pipeline.md);
contract changes are tracked in [`contracts/CHANGELOG.md`](contracts/CHANGELOG.md).

## Contract source

| Source | Contents |
|---|---|
| [`contracts/openapi/openapi.yaml`](contracts/openapi/openapi.yaml) | The merged A/B/C contract: A-03 auth/session + `/me`; A-04 enterprise, enterprise-user, team, team-member and audit APIs; A-05 permission query; A-06 registration and token claims; A-07 quota policies; A-09 inbox notifications; shared envelopes. B-19: Agent/AgentVersion APIs, the project Agent directory with worker bindings and atomic manager replacement, visible runtimes, run status/event-stream/cancel, tool-approval decisions; Gateway frame, A2A message, and MCP tool component contracts; run.*/message.* event data. C-16: projects, membership, the Task lifecycle, comments, knowledge mounts/spaces/collections/documents, search, and artifacts |
| [`contracts/asyncapi/platform-events.yaml`](contracts/asyncapi/platform-events.yaml) | Domain-event envelope, outbox schema and directional worker-start messages referencing the sibling OpenAPI bundle |
| [`contracts/fixtures/`](contracts/fixtures/) | Contract-valid samples for errors, auth/session, IAM, permission decisions, credentials, quota policies, notifications, audit, events, agents, versions, bindings, directory, runtimes, runs, run events, tool approvals, gateway frames and payloads, A2A messages, MCP calls, and run/message event data |
| [`scripts/mock_server.py`](scripts/mock_server.py) | Stateful mock covering auth, IAM/user/team administration, audit, permission query, credentials, quota policies, inbox notifications, agents, bindings, runs, and tool approvals |
| [`generated/`](generated/) | Deterministic OpenAPI/JSON Schema/TypeScript artifacts and a manifest (single bundle: `generated/openapi/openapi.json`) |

The A/B/C development slices (`a-control-plane.yaml` / `b-agent.yaml` /
`c-work.yaml`) were parallel work-split sources during the W2 cut; they are
merged into the single `contracts/openapi/openapi.yaml` normative source —
the slice split was a process artifact, not the end state. Provenance stays
visible through path tags and the per-slice description sections.

The A-owned W2 contract input now includes the shared envelopes, auth,
`/me`, enterprise/team/user/member administration, audit reads, the
permission-query decision contract, A-06 registration and Run/Node credential
claim contracts, A-07 quota policy APIs, A-09 inbox notifications, and the
domain-event envelope.

| Source | Contents |
|---|---|
| [`contracts/fixtures/agent/`](contracts/fixtures/agent/) | Contract-valid samples for agents, versions, bindings, directory, runtimes, runs, run events, tool approvals, gateway frames and payloads, A2A messages, MCP calls, and run/message event data |
| [`scripts/fake_agent_node.py`](scripts/fake_agent_node.py) | Fake gateway-side agent node adapter producing schema-valid frames with monotonic run event seqs, idempotent command acks, and the worker-lease authorization guard |

There is deliberately no public run-creation endpoint: worker runs are created
by the control plane after human execution-authorization approval (C surface)
and scheduler runs under the manager role. A worker lease permits preparation
only. Both peers must negotiate `worker_start_v1` and complete the
[Prepare → Grant handshake](../../docs/architecture/interface-contracts.md#73-租约和结果规则).
The worker-start AsyncAPI messages reference the adjacent OpenAPI document;
keep `generated/asyncapi` and `generated/openapi` together when distributing.

## Commands

Run from the repository root with the Node 24.22.3 / pnpm 11.28.5 toolchain and
the control-plane Python dev environment available:

```bash
(cd apps/control-plane && uv sync --extra dev)
pnpm install --frozen-lockfile
make protocol-generate   # rebuild JSON/JSON Schema + TypeScript from sources
make protocol-check      # validate sources, fixtures, generated freshness and tests
make protocol-test       # run protocol contract and mock tests only
make protocol-mock       # http://127.0.0.1:4010 with docs at /mock/docs
```

The Python build runs with the control-plane `uv` environment; the Node
generation step runs through the `@kyfab/protocol` pnpm workspace package.

## Pipeline rules

- Edit only sources under `contracts/` (and the mock/test code when needed).
  Never hand-edit files under `generated/`.
- `build.py` validates OpenAPI 3.1, validates every fixture against the schema
  named in `contracts/fixtures/index.json`, and exports each reachable
  component as a standalone JSON Schema with local `$defs` and `$ref`.
- `generate.mjs` validates the AsyncAPI document, generates the OpenAPI
  TypeScript types, and generates TypeScript interfaces for the event envelope
  and outbox schema.
- `build.py --check` and `generate.mjs --check` fail when checked-in outputs are
  stale. CI runs both through `make protocol-check`.
- The manifest is deterministic: it records source hashes, schema names,
  fixture mappings, and generated artifact paths without timestamps.

## Shared contract boundary (A ↔ B/C)

B-19 and C-16 are **peer domain surfaces**, not implementation
dependencies on A-04/A-05/A-06. They keep their independent development
schedule and can use X-01 mocks while A implements its modules.

They do consume A-owned shared contract pieces published by X-01:

- error envelope and error codes;
- actor/identity shape and bearer/auth conventions;
- pagination (`limit`, `cursor`, `items`, `next_cursor`) and `Idempotency-Key`;
- the common domain-event envelope (and later audit/outbox helpers).

In the merged source, the B/C surfaces reference the shared components
owned by the A surface in the same `openapi.yaml` rather than define a
second “almost the same” envelope. This is a dependency on **X-01
contract artifacts**, not on A's implementation tasks. X-01 owns the
cut and reviews all surfaces.

## Included mock behavior

`scripts/mock_server.py` is stateful in memory. It serves:

- the mock OIDC start → mock provider authorize → callback → ticket exchange
  flow with one-time state/ticket behavior and the same TTLs as the backend;
- `/api/v1/me` plus token refresh rotation and logout;
- enterprise read/update, enterprise-user directory/role/status operations,
  team list/create/update, and team-member list/add/update/remove with cursor
  pagination;
- contract-required `Idempotency-Key` handling on A write endpoints, including
  same-key replay and `idempotency_conflict` on a changed request body;
- enterprise audit-event reads;
- A-05 permission-query decisions against the mock enterprise and team roles;
- A-06 runtime-registration-token issuance (with replay and expiry semantics);
- A-07 quota-policy upsert/list with scope filtering and effective-limit hints;
- A-09 inbox listing, unread counts, and idempotent mark-read behavior;
- B-19 agent APIs (create/patch, immutable version append with idempotency),
  visible runtimes, the project agent directory (worker join with ownership
  and duplicate-binding guards, manager pause/remove rejection), atomic
  manager replacement, run reads, the resumable `after_seq` event stream,
  run cancel (terminal-state guard, cascades to pending approvals), and the
  tool-approval decision that resumes a `waiting_approval` run.

It is a development fixture, not a production identity provider. Point the
desktop at `http://127.0.0.1:4010` and use the mock OIDC login URL returned by
`POST /api/v1/auth/oidc/start`.
