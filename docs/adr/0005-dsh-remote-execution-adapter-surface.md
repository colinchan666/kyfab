# 0005. Drive DSH v0.3.0-rc.4 remotely through the official headless surface

- Status: Accepted
- Date: 2026-12-25

## Context

B-01 must prove the remote-execution surface — start, streaming events,
cancel, tool approval, artifacts, and interruption/resume boundaries —
against the pinned DSH v0.3.0-rc.4 baseline (ADR 0001) before the Agent
Node bridge (B-05) and X-02 are built. Kyfab never forks the DSH kernel;
the question is which official surface the adapter wraps.

The PoC harness (`apps/agent-node/poc/dsh_remote_poc.py`) ran four real
scenarios on the installed macOS distribution with evidence checked into
`apps/agent-node/poc/evidence/`:

| Scenario | Result |
|---|---|
| `basic` — start, stream, final answer, clean exit | OK: 8 events (`session` → `status(turn/step)` → `thinking`/`text` → `final`), `final.reason.kind=completed`, token usage in `step_end` |
| `artifact` — tool-writing run | OK: `tool_call`/`tool_result` events with `callId` correlation; file created inside the isolated run workspace |
| `cancel-and-resume` — SIGINT mid-run then `--session-id` resume | OK: interrupt during step 21 emitted a trailing `{"type":"error"}` event and a non-zero exit; the persisted session resumed and answered `RESUMEDOK` in a new turn |
| `failure-boundary` — unknown `--session-id` | OK: `{"type":"error"}` event with the exact reason, exit code 1 |

## Decision

The DSH Adapter wraps the **official headless profile CLI**:

- Start: `dsh --profile headless --json <task>` with the run workspace as
  `cwd` (per-run isolation), spawned and streamed by the bridge process.
- Event stream: stdout NDJSON. Observed event types: `session`
  (carries `sessionId`), `status` (`turn_start`/`step_start`/`step_end`/
  `turn_end` with turn/step counters and token usage), `thinking`, `text`,
  `tool_call`/`tool_result` (correlated by `callId`; `tool_result` carries
  a status), `error`, `final` (reason kind `completed` or `error`).
  These map onto the B-19 `RunEvent`/`RunStreamEventType` contract; the
  bridge assigns the contract-level monotonic `seq` per run.
- Cancel: process signal (SIGINT/SIGTERM). DSH emits a final `error`
  event ("flush on a closed handle") and exits non-zero; the session
  stays persisted. The bridge treats a signal-triggered exit as
  `run.cancelled`, not `run.failed`.
- Resume: `dsh --profile headless --json --session-id <id> <follow-up>`.
  Sessions persist in `~/.dsh/sessions`; unknown ids are a hard error.
  Mid-run interruption loses only the un-emitted steps.
- Tool approval: `--permission-mode` presets
  (`read-only`/`workspace-write`/`danger-full-access`) plus
  `--approval-policy ask|never`; `--add-dir` grants extra writable roots
  under `workspace-write`. The bridge runs with `ask` and forwards
  approval requests from the stream to the control-plane tool-approval
  contract (B-12/B-19), never approving locally.
- Credentials: the model route is environment-provided
  (`DEEPSEEK_API_KEY` in the launching environment); missing credentials
  fail fast as a `MISSING_CREDENTIAL` final error. Credentials never
  touch the repository or logs.

Boundary conditions recorded for the adapter:

- The launching environment must not carry an unrelated `NODE_PATH`
  (e.g. from a wrapping Electron app): DSH's installation-scope module
  resolution breaks (`ENOENT ... sharp-<platform>`). The harness clears
  it with `env -u NODE_PATH`.
- The headless profile's default model route is `deepseek-official`
  (API-key route), distinct from the desktop app's account-platform
  login; enterprise deployments must provision the key per the
  credentials service, not assume desktop login state transfers.

## Consequences

- B-05 implements the bridge as a child-process driver over this
  surface; no DSH fork, no internal API dependency, no asar patching.
- The event mapping (`tool_call.callId` → tool approval id, `status`
  phase → run stream `seq`) becomes part of the adapter contract.
- An upgrade to a newer DSH version re-runs the four PoC scenarios as
  the compatibility regression for this surface (feeds X-08).
- Evidence files record session ids and workspace paths only; no
  credentials or prompt contents beyond the harness's fixed scripts.
