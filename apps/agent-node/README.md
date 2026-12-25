# Agent Node (B-05)

Local Agent Node bridge: drives the official DSH headless CLI, maps its
NDJSON event stream onto the B-19 run-event contract, and owns the run
lifecycle between a gateway lease and the DSH child process.

> Status: W2 slice. The bridge core (driver, event mapping, session) is
> implemented and unit-tested; the outbound WebSocket transport to the
> control-plane gateway lands with B-04/B-06 integration per X-02.
> Boundary decisions are recorded in
> [ADR 0005](../../docs/adr/0005-dsh-remote-execution-adapter-surface.md).

## Layout

| Module | Role |
|---|---|
| `src/dsh-driver.ts` | Child-process driver over `dsh --profile headless --json`: spawn, stream, SIGINT → cancelled (exit 130 convention), timeout/cancel escalation to SIGKILL after a grace period (signal-driven exits stay cancelled, ADR 0005), NODE_PATH scrub |
| `src/event-mapping.ts` | DSH event types → `RunStreamEventType` payloads (message/tool.call/tool.result/status); ADR 0005 outcome classification (completed / failed / cancelled) |
| `src/bridge-session.ts` | Gateway-frame session: worker-lease authorization guard, `run.started`/`run.event`/`run.completed`/`run.cancelled`/`run.failed` payloads with per-run monotonic seq, cancel-reason passthrough, idempotent command acks |
| `poc/` | B-01 PoC harness and evidence (kept as the compatibility regression source for X-08) |

## Commands

```bash
pnpm --filter @kyfab/agent-node run build   # tsc type check
pnpm --filter @kyfab/agent-node run test    # node:test suite
```

Tests use fake `dsh` shell scripts for the driver lifecycle and a fake
driver for the session contract; no real DSH CLI, model credentials, or
network are required. Real-CLI evidence stays in `poc/evidence/`.

## Contract alignment

- Frames and payloads target the B-19 `GatewayFrame` /
  `GatewayRunEvent` / `GatewayRunCompleted` / `GatewayRunCancelled` /
  `GatewayRunFailed` / `GatewayCommandAck` schemas
  (`packages/protocol/contracts/openapi/b-agent.yaml`); the frame
  envelope's per-type carriers machine-bind each frame type to its
  payload schema.
- The `(type, data)` pair of every emitted run event validates against
  the `RunEventDataUnion` carriers.
- Commands without a non-empty `command_id` (null or `""`) are refused
  without an ack (`GatewayCommandAck` requires a minLength-1 id);
  duplicate command ids are deduplicated within the contract-declared
  window (24 hours, at most 4096 distinct commands per node process),
  after which the control plane reconciles replays via the
  run-already-active guard.
- Tool approvals are decided at the kyfab MCP/permission layer (ADR
  0005 boundary): the headless surface has no approval-response
  channel, so the bridge never expects an interactive DSH approval.
