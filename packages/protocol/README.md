# Kyfab protocol

X-01 contract pipeline, A-owned contract slice, fixtures, mocks, and generated
cross-language artifacts.

> Status: **W2 draft**. The A-owned slice is generated and mockable and now
> includes the A-04 user/team administration additions and the A-05 permission
> query contract. A-06, A-07 and A-09 remain A-owned inputs; the complete W2
> contract cut also requires the B-19 and C-16 slices. W4 freeze still follows
> the M1 PoC. Contract changes follow the change-control process in the
> [development standards](../../docs/engineering/development-standards.md).

The normative semantic source is [interface contracts](../../docs/architecture/interface-contracts.md).
Authentication detail is in [desktop OIDC login and sessions](../../docs/architecture/authentication.md).
Permission query and guard semantics are in [permission query and guard](../../docs/architecture/authorization.md).
The pipeline decision is recorded in [ADR 0004](../../docs/adr/0004-protocol-pipeline.md);
contract changes are tracked in [`contracts/CHANGELOG.md`](contracts/CHANGELOG.md).

## A-owned W2 draft

| Source | Contents |
|---|---|
| [`contracts/openapi/a-control-plane.yaml`](contracts/openapi/a-control-plane.yaml) | A-03 auth/session + `/me`; A-04 enterprise, enterprise-user, team, team-member and audit APIs; A-05 permission query; shared error envelope and IAM response models |
| [`contracts/asyncapi/platform-events.yaml`](contracts/asyncapi/platform-events.yaml) | Common domain-event envelope and outbox-event schema |
| [`contracts/fixtures/`](contracts/fixtures/) | Contract-valid samples for errors, auth/session, IAM, permission decisions, audit, and events |
| [`scripts/mock_server.py`](scripts/mock_server.py) | Stateful A-slice mock with mock OIDC login, IAM/user/team administration, audit reads, and the permission-query endpoint |
| [`generated/`](generated/) | Deterministic OpenAPI/AsyncAPI JSON, standalone JSON Schemas, TypeScript types and a manifest |

The W2 draft includes the shared envelopes, auth, `/me`, enterprise/team/user/
member administration, audit reads, the permission-query decision contract, and
the domain-event envelope. It does **not** yet include A-06 runtime/Run
credentials, A-07 quota APIs, or A-09 notification APIs; those remain A-owned
W2 inputs. B-19/C-16 add their own domain slices before the full contract cut
is declared.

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

B-19 and C-16 are **peer domain contract slices**, not implementation
dependencies on A-04/A-05/A-06. They keep their independent development
schedule and can use X-01 mocks while A implements its modules.

They do consume A-owned shared contract pieces published by X-01:

- error envelope and error codes;
- actor/identity shape and bearer/auth conventions;
- pagination (`limit`, `cursor`, `items`, `next_cursor`) and `Idempotency-Key`;
- the common domain-event envelope (and later audit/outbox helpers).

B/C slices should `$ref` the A-generated JSON Schemas (or copy the published
component reference in the source contract) rather than define a second
“almost the same” envelope. This is a dependency on **X-01 contract artifacts**,
not on A's implementation tasks. X-01 owns the cut and reviews all slices.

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
- A-05 permission-query decisions against the mock enterprise and team roles.

It is a development fixture, not a production identity provider. Point the
desktop at `http://127.0.0.1:4010` and use the mock OIDC login URL returned by
`POST /api/v1/auth/oidc/start`.
