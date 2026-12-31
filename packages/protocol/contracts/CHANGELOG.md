# Protocol contract changelog

## 0.1.0-w2-draft — 2026-12-21

- Add the A-owned first contract slice: shared error envelope, OIDC/session and
  `/me` endpoints, enterprise/team/member APIs, audit-event reads, and the
  common domain-event/outbox schemas.
- Extend A-04 with the enterprise user directory, enterprise-user role/status
  update, and team name/status update endpoints.
- Add the A-05 permission-query endpoint with its query and decision schemas,
  fixtures, mock behavior, and the initial role/action semantics.
- Add A-06 runtime registration-token issuance and the Node credential/Run
  Token claim contracts, including minimal scopes, issuer/audience/expiry,
  revocation, rotation, and cross-project replay rules.
- Add A-07 quota-policy list/upsert APIs, effective-limit semantics, atomic
  hook rules, and the quota-exceeded details shape.
- Add A-09 inbox list/unread-count and idempotent mark-read APIs with
  notification type, payload-safety, deduplication, and delivery rules.
- Add deterministic JSON Schema bundles, TypeScript generation, fixtures, a
  stateful mock server, and CI freshness checks.
- Clarify that the deep link carries a one-time ticket plus the echoed,
  desktop-verified `client_state`, and add the `403` enterprise-disabled
  response to `/api/v1/auth/oidc/start`.
- Add the `429 rate_limited` response to `/api/v1/auth/oidc/start`.
- Add the B-19 agent slice: Agent/AgentVersion APIs, the project Agent
  directory with worker bindings and atomic manager replacement, visible
  runtimes, run status/event-stream/cancel, and tool-approval decisions,
  plus Gateway frame, A2A message, and MCP tool component contracts with
  run.*/message.* event payloads.
- Add B fixtures (agents, versions, bindings, directory, runtimes, runs,
  events, approvals, gateway frames/payloads, A2A, MCP, event data), the
  B-domain mock behavior with run/tool-approval transition tables, and the
  fake agent-node gateway adapter with monotonic event seqs, idempotent
  command acks, and the worker-lease authorization guard.
- There is no public run-creation endpoint: worker runs are created only by
  the control plane after human execution-authorization approval, and the
  gateway lease is the only node-side run start entry point.
- The A, B (B-19), and C (C-16) slices are merged; the W2 contract cut is
  complete pending review, and the W4 freeze follows the M1 PoC.

## 0.1.0-w2-draft — 2026-12-28

- Fold the A/B/C development slice files (`a-control-plane.yaml`,
  `b-agent.yaml`, `c-work.yaml`) into the single normative contract source
  `contracts/openapi/openapi.yaml` (owner X, single info block; provenance
  kept via path tags and per-slice description sections). The slice split
  was a development work-split artifact, not the end state.
- Generated artifacts follow: one bundle (`generated/openapi/openapi.json`),
  one TypeScript file (`openapi.d.ts`); per-schema JSON Schemas unchanged in
  content, `$id` owner segment now `x/`; manifest records the single merged
  source. The merge is content-preserving — every path, schema, tag, and
  security scheme is byte-equivalent to the union of the three slices.

## 0.1.0-w2-draft — 2026-12-31

- H-01: worker leases now prepare only. Negotiate `worker_start_v1` on each
  connection; add `run.start_requested`, `run.start_granted` and
  `run.start_denied`. The node's `run.started` confirms actual execution,
  distinct from the atomic domain transition at grant commit.
- Add the directional AsyncAPI worker handshake, reusing the OpenAPI frame
  schema. Ship the generated AsyncAPI and OpenAPI bundles together.
- Breaking for legacy workers: isolate old dispatchers and drain leases
  before enabling the handshake. Never fall back to lease-only execution.
  Scheduler runs retain their existing startup behavior.
