# 0006. Resolve C-02/C-03 review follow-ups for shared A contracts

- Status: Accepted
- Date: 2026-12-31
- Owners: A (X-01 contract lead, A-03/A-04 IAM, A-08 platform common, A-10 migrations)

## Context

The three-party review of C-02/C-03 identified shared-contract and platform
questions (M-02, H-05, H-01, M-03, M-04, H-02) that C cannot decide or fix
alone without crossing module ownership. A owns the common idempotency
helper, IAM user status, contract change control, outbox event payload
contracts, and the migration runbook.

## Decision

### 1. Idempotency request fingerprint (M-02)

`request_fingerprint()` hashes canonical JSON from
`payload.model_dump(mode="json", exclude_unset=True)`. Fields omitted from
the request are excluded; explicit `null` values stay in the fingerprint, so
reusing an `Idempotency-Key` with an omitted field vs explicit `null` returns
`409 idempotency_conflict` instead of replaying. `request_fingerprint(None)`
is unchanged. All non-empty-body hashes use `SHA-256("v2:" + canonical_json)`
(including `{}`). No fallback to a legacy hash is safe. Until purged, legacy
keys conflict on every retry with a body; drain old writers before cutover.

### 2. Effective user and IAM user disable (H-05)

`User.status == "active"` is the sole definition of an effective user and
effective project administrator. IAM owns a consumer-side transactional port,
`UserOffboardingGuard.find_disable_blockers(session, enterprise_id, user_id)`
in `modules/iam/offboarding.py`, which returns `OffboardingBlocker` values for
active projects where the target is the last effective project owner/admin or
the still-active manager binding owner. On `active -> disabled`, IAM calls
this port and rejects with `409 state_conflict` when blockers exist; a missing
guard or unavailable dependency fails closed with `503 dependency_unavailable`.
C supplies the adapter for `create_app(user_offboarding_guard=adapter)`.
IAM locks the target user and active enterprise owners in ID order before
checking project duties. Before project creation or assigning duties, C calls
`lock_active_project_users(session, enterprise_id=..., user_ids=...)` in the
same transaction. Acquire locks in order: users by ID, team if needed,
projects by ID, tasks. Re-read membership and bindings under project locks.
Do not release the disable flow without the real adapter and joint tests.

### 3. Execution authorization expiry (H-01)

`execution_authorization_ttl_seconds` is an end-to-end validity window.
`expires_at` is fixed once when the authorization request is created; it is
not extended or recomputed on approval. A `pending` authorization must be
decided before `expires_at`; an `approved` authorization must be consumed by
worker Run start before `expires_at`. At or after `expires_at`, decisions and
run starts are rejected without mutation, and the system expiry transition
moves a `pending`/`approved` authorization to `expired`, returning the task
to `open` with the current acceptance superseded. C and B serialize this
against Run start and cancel matching queued/leased Runs, not consumed ones.
The deadline is required and non-null. Never grant access on a legacy null;
reconstruct it from original TTL evidence or expire unresolved active records
before rollout, as specified in `state-machines.md`.

#### Worker start decision (2026-12-31)

A lease only reserves capacity. Checking at dispatch alone leaves a race with
expiry; rejecting a notification after DSH starts cannot undo side effects.
Negotiate `worker_start_v1` on each connection. On `run.start_requested`,
lock Task, the exact authorization, then Run. Commit the unique grant,
logical Run start, task transition, authorization consumption and events in
one transaction. Send `run.start_granted` only after commit. The node must
verify the original lease deadline and binding immediately before execution.
The WebSocket `run.started` is evidence of actual DSH startup, not a second
transition. Scheduler behavior is unchanged.

This costs one round trip and may consume an approval without a successful
launch. Prefer that outcome to executing twice: reconcile an uncertain commit
by `(run_id, lease_id)`, never renew a grant, and never restore a consumed
approval. A proven non-start becomes `failed`; an unresolved launch becomes
`lost` after reconciliation. Both require a fresh authorization to retry.
See [Gateway §7.3](../architecture/interface-contracts.md#73-租约和结果规则)
and [Run §4](../architecture/state-machines.md) for recovery and rollout.

### 4. Project TTL bounds and strict settings (M-03)

`ProjectSettings` keeps strict `integer`/`boolean` types without `null`, and
adds `maximum: 2592000` (30 days) to `offer_ttl_seconds`,
`execution_authorization_ttl_seconds`, and `tool_approval_ttl_seconds`.
Explicit `null` values are rejected by validation. PATCH merges provided
settings without dropping omitted properties. C enforces the same bounds
in domain/API validation and rejects non-strict types.

### 5. Submission summary event field (M-04)

`TaskSubmitCommand.summary` (up to 1000 chars) is carried on `task.submitted` as
the dedicated nullable `TaskEventData.summary` (maxLength 1000), not reused in
`TaskEventData.reason` (maxLength 500, reserved for decline/cancel/return
reasons). No truncation is allowed. C maps `summary` to `data.summary`; B/D
event consumers may read `TaskEventData.summary`.

### 6. Migration preflight (H-02)

The A-10 runbook `deploy/migrations/README.md` documents revision/task
inventory and a read-only fail-closed preflight
(`deploy/migrations/preflight_work_projects.py`). `make control-migrate`
checks for orphan tasks only when crossing `0012_work_projects_members`.
The two 0012 revisions are distinct siblings, not duplicate IDs. C's tracked
main already includes `0014_merge_actor_and_c02`; preserve both published
branches and that merge. An older A checkout must reject unknown later DB
revisions. See the runbook for observed databases and outstanding sign-offs.

## Consequences

- Contract generated artifacts must be regenerated with `make protocol-generate`;
  hand edits to generated files remain forbidden.
- C's PATCH/HTTP regression can rely on the shared fingerprint helper without
  duplicating hashing logic.
- C and B must implement expiry checks against the fixed `expires_at`; C must
  implement the `UserOffboardingGuard` adapter and mount it in the app
  composition root. Until mounted, disabling an active IAM user fails closed.
- The migration gate may block legacy `0011` databases; they require an
  explicit project mapping backfill or data-retention decision before upgrade.
