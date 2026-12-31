import assert from "node:assert/strict";
import { test } from "node:test";

import { BridgeSession, type GatewayFrame } from "../src/bridge-session.ts";
import type { DshRunSpec, DshRunResult, DriverCallbacks } from "../src/dsh-driver.ts";
import type { RunDriver } from "../src/bridge-session.ts";

/** Recording stand-in for the real DSH process driver. */
class FakeDriver implements RunDriver {
  spec: DshRunSpec | null = null;
  events: Array<(cb: DriverCallbacks) => void> = [];
  runResult: DshRunResult = {
    outcome: { kind: "completed", text: "POCOK" },
    sessionId: "s1",
    exitCode: 0,
    signal: null,
  };
  get running(): boolean {
    return false;
  }
  async run(spec: DshRunSpec, callbacks: DriverCallbacks, _timeoutMs: number): Promise<DshRunResult> {
    this.spec = spec;
    for (const emit of this.events) emit(callbacks);
    return this.runResult;
  }
  async cancel(): Promise<void> {}
}

function leaseFrame(
  authorizationId: string | null,
  task = "Do the work.",
  overrides: Record<string, unknown> = {},
): GatewayFrame {
  return {
    protocol_version: 1,
    message_id: "m-1",
    type: "run.lease",
    command_id: "cmd-1",
    correlation_id: null,
    payload: {
      run_id: "run-1",
      kind: "worker",
      lease_id: "lease-1",
      lease_expires_at: new Date(Date.now() + 60_000).toISOString(),
      authorization_id: authorizationId,
      dsh_session_spec: {
        task,
        workspace_dir: "/tmp/ws",
        permission_mode: "workspace-write",
        approval_policy: "ask",
        add_dirs: [],
        ...overrides,
      },
    },
  };
}

function sessionWith(driver: RunDriver) {
  const frames: GatewayFrame[] = [];
  const session = new BridgeSession(driver, { sendFrame: (f) => frames.push(f) });
  return { session, frames };
}

test("worker lease without authorization is rejected before any run starts", async () => {
  const driver = new FakeDriver();
  const { session, frames } = sessionWith(driver);
  await session.handleLease(leaseFrame(null));
  assert.equal(driver.spec, null);
  const ack = frames.find((f) => f.type === "command.ack");
  assert.equal((ack?.payload as Record<string, unknown>).status, "rejected");
  assert.equal((ack?.payload as Record<string, unknown>).error_code, "missing_authorization");
  assert.equal(frames.filter((f) => f.type === "run.started").length, 0);
});

test("scheduler lease without authorization is allowed", async () => {
  const driver = new FakeDriver();
  const { session, frames } = sessionWith(driver);
  const lease = leaseFrame(null);
  (lease.payload as Record<string, unknown>).kind = "scheduler";
  await session.handleLease(lease);
  assert.notEqual(driver.spec, null);
  assert.ok(frames.some((f) => f.type === "run.started"));
});

test("an accepted lease acks, starts, streams events in seq order, completes", async () => {
  const driver = new FakeDriver();
  driver.events = [
    (cb) => cb.onEvent({ type: "text", text: "step one" }),
    (cb) => cb.onEvent({ type: "tool_call", callId: "call-1", tool: "shell" }),
    (cb) => cb.onEvent({ type: "tool_result", callId: "call-1", status: "completed" }),
  ];
  const { session, frames } = sessionWith(driver);
  await session.handleLease(leaseFrame("auth-1"));

  const ack = frames.find((f) => f.type === "command.ack");
  assert.equal((ack?.payload as Record<string, unknown>).status, "ok");
  assert.ok(frames.some((f) => f.type === "run.started"));

  const eventFrames = frames.filter((f) => f.type === "run.event");
  assert.deepEqual(
    eventFrames.map((f) => (f.payload as Record<string, unknown>).seq),
    [1, 2, 3, 4],
  );
  assert.deepEqual(
    eventFrames.map((f) => (f.payload as Record<string, unknown>).type),
    ["status", "message", "tool.call", "tool.result"],
  );
  for (const frame of eventFrames) {
    assert.equal((frame.payload as Record<string, unknown>).run_id, "run-1");
    assert.ok(typeof (frame.payload as Record<string, unknown>).occurred_at === "string");
  }

  const completed = frames.find((f) => f.type === "run.completed");
  assert.equal((completed?.payload as Record<string, unknown>).summary, "POCOK");
  assert.deepEqual((completed?.payload as Record<string, unknown>).artifact_refs, []);
});

test("a cancelled outcome sends the run.cancelled terminal frame", async () => {
  const driver = new FakeDriver();
  driver.runResult = {
    outcome: { kind: "cancelled" },
    sessionId: "s1",
    exitCode: 130,
    signal: null,
  };
  const { session, frames } = sessionWith(driver);
  await session.handleLease(leaseFrame("auth-1"));
  const cancelled = frames.find((f) => f.type === "run.cancelled");
  assert.ok(cancelled, "run.cancelled frame must be sent");
  assert.equal((cancelled?.payload as Record<string, unknown>).run_id, "run-1");
  assert.equal(typeof (cancelled?.payload as Record<string, unknown>).reason, "string");
  // and no run.failed frame for a cancellation
  assert.equal(frames.find((f) => f.type === "run.failed"), undefined);
});

test("duplicate command acks replay the same frame and never re-execute", async () => {
  const driver = new FakeDriver();
  const { session, frames } = sessionWith(driver);
  const first = session.ackCommand("cmd-9", "ok");
  const second = session.ackCommand("cmd-9", "ok");
  assert.equal(first, second);
  assert.equal(frames.length, 0);
});

test("active run ids track the run lifecycle", async () => {
  const driver = new FakeDriver();
  let release: () => void = () => {};
  const gate = new Promise<void>((resolve) => {
    release = resolve;
  });
  driver.events = [];
  const originalRun = driver.run.bind(driver);
  driver.run = async (spec, cb, t) => {
    await gate;
    return originalRun(spec, cb, t);
  };
  const { session } = sessionWith(driver);
  const inFlight = session.handleLease(leaseFrame("auth-1"));
  // let the lease be accepted and the run started
  await new Promise((r) => setTimeout(r, 20));
  assert.deepEqual(session.activeRunIds, ["run-1"]);
  release();
  await inFlight;
  assert.deepEqual(session.activeRunIds, []);
});

test("a lease without a task is rejected as missing_task", async () => {
  const driver = new FakeDriver();
  const { session, frames } = sessionWith(driver);
  await session.handleLease(leaseFrame("auth-1", ""));
  assert.equal(driver.spec, null);
  const ack = frames.find((f) => f.type === "command.ack");
  assert.equal((ack?.payload as Record<string, unknown>).error_code, "missing_task");
});

test("a duplicate run.lease with the same payload replays the ack and never restarts the run (B05-01)", async () => {
  const driver = new FakeDriver();
  driver.events = [(cb) => cb.onEvent({ type: "text", text: "one" })];
  const { session, frames } = sessionWith(driver);
  const lease = leaseFrame("auth-1");
  const first = session.handleLease(lease);
  await first;
  const startedBefore = frames.filter((f) => f.type === "run.started").length;
  // retry the exact same frame (same command_id, same payload)
  await session.handleLease(lease);
  assert.equal(driver.spec !== null, true);
  const startedAfter = frames.filter((f) => f.type === "run.started").length;
  assert.equal(startedAfter, startedBefore, "duplicate lease must not start a second run");
  const acks = frames.filter((f) => f.type === "command.ack");
  assert.equal(acks.length, 2, "duplicate lease replays its ack");
  assert.equal((acks[1]?.payload as Record<string, unknown>).status, "ok");
});

test("the same command id with a different payload is rejected as idempotency_conflict (B05-01)", async () => {
  const driver = new FakeDriver();
  const { session, frames } = sessionWith(driver);
  const lease = leaseFrame("auth-1");
  await session.handleLease(lease);
  const mutated = leaseFrame("auth-1", "A different task entirely.");
  (mutated as { command_id?: string | null }).command_id = lease.command_id ?? null;
  await session.handleLease(mutated);
  const rejected = frames
    .filter((f) => f.type === "command.ack")
    .map((f) => (f.payload as Record<string, unknown>).error_code);
  assert.ok(rejected.includes("idempotency_conflict"));
});

test("run.cancel command acks, cancels the driver, and rejects unknown runs (B05-02)", async () => {
  const driver = new FakeDriver();
  let cancelCalled = 0;
  driver.cancel = async () => {
    cancelCalled += 1;
  };
  let release: () => void = () => {};
  const gate = new Promise<void>((resolve) => {
    release = resolve;
  });
  const originalRun = driver.run.bind(driver);
  driver.run = async (spec, cb, t) => {
    await gate;
    return originalRun(spec, cb, t);
  };
  const { session, frames } = sessionWith(driver);
  const inFlight = session.handleLease(leaseFrame("auth-1"));
  await new Promise((r) => setTimeout(r, 20));

  const cancelFrame: GatewayFrame = {
    protocol_version: 1,
    message_id: "m-cancel",
    type: "run.cancel",
    command_id: "cmd-cancel-1",
    correlation_id: null,
    payload: { run_id: "run-1", reason_code: "owner_abort", detail: "Owner stopped the run" },
  };
  await session.handleCancel(cancelFrame);
  assert.equal(cancelCalled, 1);
  const ack = frames.find((f) => f.type === "command.ack");
  assert.equal((ack?.payload as Record<string, unknown>).status, "ok");
  // duplicate cancel replays the ack without a second cancel call
  await session.handleCancel(cancelFrame);
  assert.equal(cancelCalled, 1);
  // a cancel for a run that is not active is rejected
  const unknown = { ...cancelFrame, command_id: "cmd-cancel-2", payload: { run_id: "run-x" } };
  await session.handleCancel(unknown);
  const rejectedCodes = frames
    .filter((f) => f.type === "command.ack")
    .map((f) => (f.payload as Record<string, unknown>).error_code);
  assert.ok(rejectedCodes.includes("run_not_active"));

  release();
  await inFlight;
});

test("handleCommand dispatches lease and cancel and rejects unknown types (B05-02)", async () => {
  const driver = new FakeDriver();
  const { session, frames } = sessionWith(driver);
  await session.handleCommand(leaseFrame("auth-1"));
  assert.ok(frames.some((f) => f.type === "run.started"));
  const unknown: GatewayFrame = {
    protocol_version: 1,
    message_id: "m-x",
    type: "definitely.not.a.command",
    command_id: "cmd-x",
    correlation_id: null,
    payload: {},
  };
  await session.handleCommand(unknown);
  const rejected = frames
    .filter((f) => f.type === "command.ack")
    .map((f) => (f.payload as Record<string, unknown>).error_code);
  assert.ok(rejected.includes("unsupported_command"));
});

test("message.deliver records the message and acks ok (B-13 minimal)", async () => {
  const driver = new FakeDriver();
  const { session, frames } = sessionWith(driver);
  const messageId = "11111111-1111-4111-8111-111111111111";
  const frame: GatewayFrame = {
    protocol_version: 1,
    message_id: "m-d1",
    type: "message.deliver",
    command_id: "cmd-deliver-1",
    correlation_id: null,
    payload: {
      message: {
        message_id: messageId,
        project_id: "21111111-1111-4111-8111-111111111111",
        from: { type: "agent", id: "a1" },
        to: { type: "agent", id: "a2" },
        type: "task.progress",
        idempotency_key: "idem-1",
        payload: { text: "half done" },
      },
    },
  };
  await session.handleCommand(frame);
  const ack = frames.find(
    (f) => f.type === "command.ack" && (f.payload as Record<string, unknown>).command_id === "cmd-deliver-1",
  );
  assert.ok(ack, "deliver must be acked");
  assert.equal((ack?.payload as Record<string, unknown>).status, "ok");
  assert.deepEqual(session.deliveredMessageIds, [messageId]);

  // Duplicate command id replays the ack without a second record.
  frames.length = 0;
  await session.handleCommand(frame);
  assert.deepEqual(session.deliveredMessageIds, [messageId]);
  const replay = frames.find((f) => f.type === "command.ack");
  assert.equal((replay?.payload as Record<string, unknown>).status, "ok");

  // Malformed payload is rejected with invalid_payload.
  frames.length = 0;
  await session.handleCommand({
    protocol_version: 1,
    message_id: "m-d2",
    type: "message.deliver",
    command_id: "cmd-deliver-2",
    correlation_id: null,
    payload: {},
  });
  const bad = frames.find(
    (f) => f.type === "command.ack" && (f.payload as Record<string, unknown>).command_id === "cmd-deliver-2",
  );
  assert.equal((bad?.payload as Record<string, unknown>).error_code, "invalid_payload");
});

test("a driver exception sends a run.failed terminal frame and clears the active run (B05-07)", async () => {
  const driver = new FakeDriver();
  driver.run = async () => {
    throw new Error("spawn /definitely/not/dsh ENOENT");
  };
  const { session, frames } = sessionWith(driver);
  await session.handleLease(leaseFrame("auth-1"));
  assert.deepEqual(session.activeRunIds, [], "active run must be cleaned up");
  const failed = frames.find((f) => f.type === "run.failed");
  assert.ok(failed, "an infrastructure error must produce a terminal frame");
  assert.equal((failed?.payload as Record<string, unknown>).failure_code, "node_execution_error");
  assert.ok(typeof (failed?.payload as Record<string, unknown>).log_ref === "string");
});

test("run.completed.summary is truncated to the 2000-character contract limit (B05-08)", async () => {
  const driver = new FakeDriver();
  driver.runResult = {
    outcome: { kind: "completed", text: "y".repeat(5000) },
    sessionId: "s1",
    exitCode: 0,
    signal: null,
  };
  const { session, frames } = sessionWith(driver);
  await session.handleLease(leaseFrame("auth-1"));
  const completed = frames.find((f) => f.type === "run.completed");
  const summary = (completed?.payload as Record<string, unknown>).summary;
  assert.equal(typeof summary === "string" ? summary.length : 0, 2000);
});

test("an empty completed summary is sent as null (B05-08)", async () => {
  const driver = new FakeDriver();
  driver.runResult = {
    outcome: { kind: "completed", text: "" },
    sessionId: "s1",
    exitCode: 0,
    signal: null,
  };
  const { session, frames } = sessionWith(driver);
  await session.handleLease(leaseFrame("auth-1"));
  const completed = frames.find((f) => f.type === "run.completed");
  assert.equal((completed?.payload as Record<string, unknown>).summary, null);
});

test("a lease for a different run while one is executing is rejected before ack (B05-09)", async () => {
  const driver = new FakeDriver();
  let release: () => void = () => {};
  const gate = new Promise<void>((resolve) => {
    release = resolve;
  });
  driver.events = [];
  const originalRun = driver.run.bind(driver);
  driver.run = async (spec, cb, t) => {
    await gate;
    return originalRun(spec, cb, t);
  };
  const { session, frames } = sessionWith(driver);
  const first = session.handleLease(leaseFrame("auth-1"));
  await new Promise((r) => setTimeout(r, 20));
  assert.deepEqual(session.activeRunIds, ["run-1"]);

  // a different command id, a different run, while run-1 executes
  const second = { ...leaseFrame("auth-2"), command_id: "cmd-2" };
  (second.payload as Record<string, unknown>).run_id = "run-2";
  await session.handleLease(second);
  const ack = frames
    .filter((f) => f.type === "command.ack")
    .map((f) => (f.payload as Record<string, unknown>));
  const rejected = ack.find((a) => a.command_id === "cmd-2");
  assert.equal(rejected?.status, "rejected");
  assert.equal(rejected?.error_code, "run_already_active");
  // no run.started for the rejected second lease
  const startedRuns = frames
    .filter((f) => f.type === "run.started")
    .map((f) => (f.payload as Record<string, unknown>).run_id);
  assert.deepEqual(startedRuns, ["run-1"]);

  release();
  await first;
});

test("a same-run lease with a different command id is also rejected while executing (B05-09)", async () => {
  const driver = new FakeDriver();
  let release: () => void = () => {};
  const gate = new Promise<void>((resolve) => {
    release = resolve;
  });
  driver.events = [];
  const originalRun = driver.run.bind(driver);
  driver.run = async (spec, cb, t) => {
    await gate;
    return originalRun(spec, cb, t);
  };
  const { session, frames } = sessionWith(driver);
  const first = session.handleLease(leaseFrame("auth-1"));
  await new Promise((r) => setTimeout(r, 20));
  assert.deepEqual(session.activeRunIds, ["run-1"]);

  // same run_id, different command_id: the old guard missed this case
  // and double-started; the new guard must reject it outright.
  const second = { ...leaseFrame("auth-2"), command_id: "cmd-2" };
  await session.handleLease(second);
  const ack = frames
    .filter((f) => f.type === "command.ack")
    .map((f) => (f.payload as Record<string, unknown>));
  const rejected = ack.find((a) => a.command_id === "cmd-2");
  assert.equal(rejected?.status, "rejected");
  assert.equal(rejected?.error_code, "run_already_active");
  // exactly one run.started for run-1, and the original run stays
  // tracked as active (no activeRuns corruption).
  const startedRuns = frames
    .filter((f) => f.type === "run.started")
    .map((f) => (f.payload as Record<string, unknown>).run_id);
  assert.deepEqual(startedRuns, ["run-1"]);
  assert.deepEqual(session.activeRunIds, ["run-1"]);
  assert.equal(frames.filter((f) => f.type === "run.failed").length, 0);

  release();
  await first;
  assert.deepEqual(session.activeRunIds, []);
});

test("the bridge synthesizes a legal running status event at run start (B05-11)", async () => {
  const driver = new FakeDriver();
  driver.events = [];
  const { session, frames } = sessionWith(driver);
  await session.handleLease(leaseFrame("auth-1"));
  const statusEvents = frames.filter(
    (f) => f.type === "run.event" && (f.payload as Record<string, unknown>).type === "status",
  );
  assert.equal(statusEvents.length, 1);
  assert.deepEqual((statusEvents[0]?.payload as Record<string, unknown>).data, {
    status: "running",
  });
  // it is the first stream record, right after run.started
  const firstEvent = frames.find((f) => f.type === "run.event");
  assert.equal((firstEvent?.payload as Record<string, unknown>).seq, 1);
});

test("a lease with a null payload is rejected, never a TypeError escape (IND-04)", async () => {
  const driver = new FakeDriver();
  const { session, frames } = sessionWith(driver);
  const bad = leaseFrame("auth-1");
  bad.payload = null;
  await session.handleLease(bad);
  assert.equal(driver.spec, null);
  const ack = frames.find((f) => f.type === "command.ack");
  assert.equal((ack?.payload as Record<string, unknown>).error_code, "invalid_payload");
  assert.equal(frames.filter((f) => f.type === "run.started").length, 0);

  const badCancel = { ...bad, type: "run.cancel" };
  await session.handleCommand(badCancel);
  const cancelAck = frames
    .filter((f) => f.type === "command.ack")
    .map((f) => (f.payload as Record<string, unknown>).error_code);
  assert.ok(cancelAck.includes("invalid_payload"));
});

test("a command without command_id is refused and never emits an illegal ack (IND-02 round 2)", async () => {
  const driver = new FakeDriver();
  const frames: GatewayFrame[] = [];
  const errors: string[] = [];
  const session = new BridgeSession(driver, {
    sendFrame: (f) => frames.push(f),
    onProtocolError: (m) => errors.push(m),
  });
  const lease = leaseFrame("auth-1");
  (lease as { command_id?: string | null }).command_id = null;
  await session.handleLease(lease);
  // refused: no ack at all (GatewayCommandAck cannot express a null
  // command_id), no run, and the protocol error is reported.
  assert.equal(frames.length, 0, "no frame may be emitted for a command_id-less command");
  assert.equal(driver.spec, null);
  assert.equal(errors.length, 1);
  assert.ok(errors[0]?.includes("run.lease without command_id"));

  // the same refusal applies to run.cancel and to unknown command types
  await session.handleCommand({
    protocol_version: 1,
    message_id: "m-c",
    type: "run.cancel",
    command_id: null,
    correlation_id: null,
    payload: { run_id: "run-1", reason_code: "owner_abort" },
  });
  await session.handleCommand({
    protocol_version: 1,
    message_id: "m-x",
    type: "message.deliver",
    command_id: null,
    correlation_id: null,
    payload: {},
  });
  assert.equal(frames.length, 0);
  assert.equal(errors.length, 3);
});

test("an empty-string command_id is refused exactly like a missing one (IND-02 round 3)", async () => {
  // GatewayFrame.command_id and GatewayCommandAck.command_id are
  // minLength: 1 strings; "" is as unackable as null.
  const driver = new FakeDriver();
  const frames: GatewayFrame[] = [];
  const errors: string[] = [];
  const session = new BridgeSession(driver, {
    sendFrame: (f) => frames.push(f),
    onProtocolError: (m) => errors.push(m),
  });
  const lease = leaseFrame("auth-1");
  (lease as { command_id?: string | null }).command_id = "";
  await session.handleLease(lease);
  assert.equal(frames.length, 0, "no ack for an empty command_id");
  assert.equal(driver.spec, null, "no run for an empty command_id");
  assert.ok(errors.some((m) => m.includes("run.lease without command_id")));

  await session.handleCommand({
    protocol_version: 1,
    message_id: "m-c2",
    type: "run.cancel",
    command_id: "",
    correlation_id: null,
    payload: { run_id: "run-1", reason_code: "owner_abort" },
  });
  await session.handleCommand({
    protocol_version: 1,
    message_id: "m-x2",
    type: "message.deliver",
    command_id: "",
    correlation_id: null,
    payload: {},
  });
  assert.equal(frames.length, 0, "no ack on any entry point for an empty command_id");
  assert.equal(
    errors.filter((m) => m.includes("without command_id")).length,
    3,
    "all three entry points report the refusal",
  );
  // checkLease (the worker-lease guard path) refuses empty ids too
  const guarded = leaseFrame(null); // worker lease without authorization
  (guarded as { command_id?: string | null }).command_id = "";
  assert.equal(session.checkLease(guarded), null);
  assert.equal(frames.length, 0);
});

test("the run.cancel reason_code and detail are carried into the run.cancelled frame (IND-04)", async () => {
  const driver = new FakeDriver();
  let release: () => void = () => {};
  const gate = new Promise<void>((resolve) => {
    release = resolve;
  });
  driver.runResult = {
    outcome: { kind: "cancelled" },
    sessionId: "s1",
    exitCode: null,
    signal: "SIGKILL",
  };
  const originalRun = driver.run.bind(driver);
  driver.run = async (spec, cb, t) => {
    await gate;
    return originalRun(spec, cb, t);
  };
  const { session, frames } = sessionWith(driver);
  const inFlight = session.handleLease(leaseFrame("auth-1"));
  await new Promise((r) => setTimeout(r, 20));

  await session.handleCommand({
    protocol_version: 1,
    message_id: "m-c",
    type: "run.cancel",
    command_id: "cmd-c",
    correlation_id: null,
    payload: { run_id: "run-1", reason_code: "owner_abort", detail: "Owner stopped the run" },
  });
  release();
  await inFlight;
  const cancelled = frames.find((f) => f.type === "run.cancelled");
  assert.ok(cancelled);
  // command reason wins over the signal-driven exit description
  assert.equal(
    (cancelled?.payload as Record<string, unknown>).reason,
    "run.cancel command: owner_abort: Owner stopped the run",
  );
});

test("a signal-killed run describes its cancellation by signal, not a misleading failure (IND-01/04)", async () => {
  const driver = new FakeDriver();
  driver.runResult = {
    outcome: { kind: "cancelled" },
    sessionId: "s1",
    exitCode: null,
    signal: "SIGKILL",
  };
  const { session, frames } = sessionWith(driver);
  await session.handleLease(leaseFrame("auth-1"));
  const cancelled = frames.find((f) => f.type === "run.cancelled");
  assert.ok(cancelled);
  assert.equal(
    (cancelled?.payload as Record<string, unknown>).reason,
    "signal-driven exit (SIGKILL)",
  );
  assert.equal(frames.find((f) => f.type === "run.failed"), undefined);
});

test("per-run seq state is reclaimed at terminal within one session (IND-03)", async () => {
  const driver = new FakeDriver();
  const { session, frames } = sessionWith(driver);
  // run-1 completes
  await session.handleLease(leaseFrame("auth-1"));
  // a second run on the SAME session: its seq restarts at 1 because
  // eventSeqs was deleted at run-1's terminal, not because the session
  // was recreated.
  const second = { ...leaseFrame("auth-1"), command_id: "cmd-2" };
  (second.payload as Record<string, unknown>).run_id = "run-2";
  await session.handleLease(second);
  const secondEvents = frames
    .filter((f) => f.type === "run.event")
    .filter((f) => (f.payload as Record<string, unknown>).run_id === "run-2");
  assert.deepEqual(
    secondEvents.map((f) => (f.payload as Record<string, unknown>).seq),
    [1],
  );
});

test("duplicate commands stay idempotent across many distinct commands (IND-03 round 2)", async () => {
  // The review scenario: 257 distinct leases complete, then the FIRST
  // command replays — it must NOT re-execute. Retention, not a small
  // FIFO count, is the idempotency window.
  const driver = new FakeDriver();
  const { session, frames } = sessionWith(driver);
  const first = leaseFrame("auth-1");
  (first.payload as Record<string, unknown>).run_id = "run-0";
  (first as { command_id?: string | null }).command_id = "cmd-0";
  await session.handleLease(first);
  for (let i = 1; i < 257; i += 1) {
    const lease = { ...leaseFrame("auth-1"), command_id: `cmd-${i}` };
    (lease.payload as Record<string, unknown>).run_id = `run-${i}`;
    await session.handleLease(lease);
  }
  const startedBefore = frames.filter((f) => f.type === "run.started").length;
  assert.equal(startedBefore, 257);
  // replay the very first lease (same command id, same payload)
  await session.handleLease(first);
  assert.equal(
    frames.filter((f) => f.type === "run.started").length,
    257,
    "a replayed command past the old 256-entry cap must not re-execute",
  );
  const lastAck = frames
    .filter((f) => f.type === "command.ack")
    .map((f) => f.payload as Record<string, unknown>)
    .at(-1);
  assert.equal(lastAck?.command_id, "cmd-0");
  assert.equal(lastAck?.status, "ok", "the replay replays the original ok ack");
});

test("command dedup state expires with the retention window, not a fixed count (IND-03 round 2)", async () => {
  const driver = new FakeDriver();
  const frames: GatewayFrame[] = [];
  const session = new BridgeSession(driver, { sendFrame: (f) => frames.push(f) }, 240_000, 40);
  const first = session.ackCommand("cmd-keep", "ok");
  // within the window: replay returns the identical cached frame
  assert.equal(session.ackCommand("cmd-keep", "ok"), first);
  // let the window elapse; a later command prunes the expired entry
  await new Promise((r) => setTimeout(r, 60));
  session.ackCommand("cmd-next", "ok");
  const rebuilt = session.ackCommand("cmd-keep", "ok");
  assert.notEqual(rebuilt, first, "an expired dedup entry is rebuilt, not replayed");
  // and the next command is still live
  assert.equal(session.ackCommand("cmd-next", "ok"), session.ackCommand("cmd-next", "ok"));
});

test("the dedup capacity bound is contract-declared and only reached past 4096 commands (IND-03 round 3)", async () => {
  // The GatewayFrame contract declares the dedup window as 24 hours
  // and at most 4096 distinct commands; the review scenario (257
  // distinct commands) is comfortably inside. Beyond the bound the
  // control plane must treat a replay as a first delivery — this
  // documents the behavior the code implements, at a scale the test
  // exercises via ackCommand (the driver path is identical).
  const driver = new FakeDriver();
  const { session, frames } = sessionWith(driver);
  const first = session.ackCommand("cmd-first", "ok");
  for (let i = 0; i < 4_096; i += 1) {
    session.ackCommand(`cmd-bulk-${i}`, "ok");
  }
  // cmd-first exceeded the capacity bound and was evicted: its replay
  // re-enters as a fresh command (contract: beyond-window/bound
  // replays reconcile via the guards, not the cache).
  const replay = session.ackCommand("cmd-first", "ok");
  assert.notEqual(replay, first, "past the declared capacity bound, dedup state is gone");
  // bulk commands still live in the window keep their dedup entries
  assert.equal(
    session.ackCommand("cmd-bulk-0", "ok"),
    session.ackCommand("cmd-bulk-0", "ok"),
  );
  assert.equal(frames.length, 0, "acks are cached, not sent by ackCommand");
});

// ---------------------------------------------------------------------
// H-01 / B4: worker start permission boundary at the node
// ---------------------------------------------------------------------

class CountingDriver extends FakeDriver {
  calls = 0;
  override async run(
    spec: DshRunSpec,
    callbacks: DriverCallbacks,
    timeoutMs: number,
  ): Promise<DshRunResult> {
    this.calls += 1;
    return super.run(spec, callbacks, timeoutMs);
  }
}

function sessionWithOptions(
  driver: RunDriver,
  options: {
    now?: () => number;
    requireExecutionPermit?: boolean;
    executionPermit?: { waitForPermit(ctx: { signal: AbortSignal }): Promise<boolean> } | null;
  },
) {
  const frames: GatewayFrame[] = [];
  const session = new BridgeSession(driver, { sendFrame: (f) => frames.push(f) }, 240_000, undefined, options);
  return { session, frames };
}

function withLeasePayload(
  lease: GatewayFrame,
  patch: Record<string, unknown>,
): GatewayFrame {
  return { ...lease, payload: { ...(lease.payload as Record<string, unknown>), ...patch } };
}

function ackErrorCodes(frames: GatewayFrame[]): Array<string | null | undefined> {
  return frames
    .filter((f) => f.type === "command.ack")
    .map((f) => (f.payload as Record<string, unknown>).error_code as string | null | undefined);
}

test("B-T4 worker lease without lease_expires_at never starts the driver", async () => {
  const driver = new CountingDriver();
  const { session, frames } = sessionWithOptions(driver, {});
  const lease = leaseFrame("auth-1");
  const payload = lease.payload as Record<string, unknown>;
  delete payload.lease_expires_at;
  await session.handleLease(lease);
  assert.equal(driver.calls, 0);
  assert.equal(driver.spec, null);
  assert.ok(ackErrorCodes(frames).includes("invalid_lease_expiry"));
  assert.equal(frames.filter((f) => f.type === "run.started").length, 0);
});

test("B-T4 worker lease with an unparsable lease_expires_at is rejected", async () => {
  for (const bad of ["not-a-date", "2026-12-31", 123, null]) {
    const driver = new CountingDriver();
    const { session, frames } = sessionWithOptions(driver, {});
    const lease = withLeasePayload(leaseFrame("auth-1"), { lease_expires_at: bad });
    await session.handleLease(lease);
    assert.equal(driver.calls, 0);
    assert.ok(ackErrorCodes(frames).includes("invalid_lease_expiry"), `bad value ${String(bad)}`);
  }
});

test("B-T4 expired and boundary leases are rejected before the driver", async () => {
  const fixedNow = Date.parse("2026-12-31T12:00:00.000Z");
  for (const expires of ["2026-12-31T11:59:59.000Z", "2026-12-31T12:00:00.000Z"]) {
    const driver = new CountingDriver();
    const { session, frames } = sessionWithOptions(driver, { now: () => fixedNow });
    const lease = withLeasePayload(leaseFrame("auth-1"), { lease_expires_at: expires });
    await session.handleLease(lease);
    assert.equal(driver.calls, 0);
    assert.equal(driver.spec, null);
    assert.ok(ackErrorCodes(frames).includes("lease_expired"));
    assert.equal(frames.filter((f) => f.type === "run.started").length, 0);
  }
});

test("B-T4 a cancel that overtakes the lease withdraws the run", async () => {
  const driver = new CountingDriver();
  const { session, frames } = sessionWithOptions(driver, {});
  await session.handleCancel({
    protocol_version: 1,
    message_id: "m-cancel-first",
    type: "run.cancel",
    command_id: "cmd-cancel-first",
    correlation_id: null,
    payload: { run_id: "run-1", reason_code: "authorization_withdrawn" },
  });
  assert.ok(ackErrorCodes(frames).includes("run_not_active"));
  await session.handleLease(leaseFrame("auth-1"));
  assert.equal(driver.calls, 0);
  assert.equal(driver.spec, null);
  assert.ok(ackErrorCodes(frames).includes("lease_withdrawn"));
  assert.equal(frames.filter((f) => f.type === "run.started").length, 0);
});

test("B-T4 a stale lease generation cannot execute again; a new generation can", async () => {
  const driver = new CountingDriver();
  const { session, frames } = sessionWithOptions(driver, {});
  await session.handleLease(leaseFrame("auth-1"));
  assert.equal(driver.calls, 1);

  // Same lease_id delivered under a new command_id after terminal: stale.
  const stale = leaseFrame("auth-1");
  (stale as { command_id?: string | null }).command_id = "cmd-2";
  await session.handleLease(stale);
  assert.equal(driver.calls, 1, "a stale lease generation must not re-run the driver");
  assert.ok(ackErrorCodes(frames).includes("stale_lease"));

  // A re-dispatch mints a new lease generation and is allowed.
  const requeued = withLeasePayload(leaseFrame("auth-1"), { lease_id: "lease-2" });
  (requeued as { command_id?: string | null }).command_id = "cmd-3";
  await session.handleLease(requeued);
  assert.equal(driver.calls, 2);
});

test("B-T4 without a permit verifier an unpermitted worker is refused", async () => {
  const driver = new CountingDriver();
  const { session, frames } = sessionWithOptions(driver, { requireExecutionPermit: true });
  await session.handleLease(leaseFrame("auth-1"));
  assert.equal(driver.calls, 0);
  assert.equal(driver.spec, null);
  assert.ok(ackErrorCodes(frames).includes("execution_permit_unavailable"));
  assert.equal(frames.filter((f) => f.type === "run.started").length, 0);
});

test("B-T4 scheduler leases are unaffected by the worker permit gate", async () => {
  const driver = new CountingDriver();
  const { session } = sessionWithOptions(driver, { requireExecutionPermit: true });
  const lease = leaseFrame(null);
  (lease.payload as Record<string, unknown>).kind = "scheduler";
  await session.handleLease(lease);
  assert.equal(driver.calls, 1);
  assert.notEqual(driver.spec, null);
});

test("B-T4 a granted permit executes exactly once; duplicates never re-run", async () => {
  const driver = new CountingDriver();
  let waits = 0;
  const { session, frames } = sessionWithOptions(driver, {
    requireExecutionPermit: true,
    executionPermit: {
      async waitForPermit() {
        waits += 1;
        return true;
      },
    },
  });
  const lease = leaseFrame("auth-1");
  await session.handleLease(lease);
  assert.equal(driver.calls, 1);
  assert.equal(frames.filter((f) => f.type === "run.started").length, 1);
  await session.handleLease(lease);
  assert.equal(driver.calls, 1);
  assert.equal(waits, 1);
  assert.deepEqual(session.activeRunIds, []);
});

test("B-T4 permit refusal: driver calls 0, slot released", async () => {
  const driver = new CountingDriver();
  const { session, frames } = sessionWithOptions(driver, {
    requireExecutionPermit: true,
    executionPermit: { async waitForPermit() { return false; } },
  });
  await session.handleLease(leaseFrame("auth-1"));
  assert.equal(driver.calls, 0);
  assert.equal(frames.filter((f) => f.type === "run.started").length, 0);
  assert.deepEqual(session.activeRunIds, []);
});

test("B-T4 cancel while waiting for a permit aborts; a late permit does not run", async () => {
  const driver = new CountingDriver();
  let release: (value: boolean) => void = () => {};
  const { session, frames } = sessionWithOptions(driver, {
    requireExecutionPermit: true,
    executionPermit: {
      waitForPermit() {
        return new Promise<boolean>((resolve) => {
          release = resolve;
        });
      },
    },
  });
  const inFlight = session.handleLease(leaseFrame("auth-1"));
  await new Promise((r) => setTimeout(r, 10));
  assert.deepEqual(session.activeRunIds, ["run-1"], "slot is held while waiting");
  await session.handleCancel({
    protocol_version: 1,
    message_id: "m-cancel",
    type: "run.cancel",
    command_id: "cmd-cancel",
    correlation_id: null,
    payload: { run_id: "run-1", reason_code: "authorization_withdrawn" },
  });
  release(true); // late permit arriving after the withdrawal
  await inFlight;
  assert.equal(driver.calls, 0);
  assert.equal(driver.spec, null);
  assert.equal(frames.filter((f) => f.type === "run.started").length, 0);
  assert.deepEqual(session.activeRunIds, []);

  // Replaying the accepted lease command must not execute either.
  await session.handleLease(leaseFrame("auth-1"));
  assert.equal(driver.calls, 0);
});

test("B-T4 permit timeout or late grant at lease expiry: driver calls 0", async () => {
  // Never resolves before the lease deadline.
  const driver = new CountingDriver();
  const soon = new Date(Date.now() + 30).toISOString();
  const first = sessionWithOptions(driver, {
    requireExecutionPermit: true,
    executionPermit: { waitForPermit: () => new Promise<boolean>(() => {}) },
  });
  await first.session.handleLease(withLeasePayload(leaseFrame("auth-1"), { lease_expires_at: soon }));
  assert.equal(driver.calls, 0);
  assert.equal(first.frames.filter((f) => f.type === "run.started").length, 0);
  assert.deepEqual(first.session.activeRunIds, []);

  // Grants after the deadline: the grant is ignored.
  const driver2 = new CountingDriver();
  const late = sessionWithOptions(driver2, {
    requireExecutionPermit: true,
    executionPermit: {
      waitForPermit: () =>
        new Promise<boolean>((resolve) => setTimeout(() => resolve(true), 60)),
    },
  });
  await late.session.handleLease(withLeasePayload(leaseFrame("auth-1"), { lease_expires_at: soon }));
  assert.equal(driver2.calls, 0);
  assert.equal(late.frames.filter((f) => f.type === "run.started").length, 0);
  await new Promise((r) => setTimeout(r, 60));
  assert.equal(driver2.calls, 0);
});

test("B-T4 disconnect while waiting for a permit releases the slot; a late grant is inert", async () => {
  const driver = new CountingDriver();
  let release: (value: boolean) => void = () => {};
  const { session, frames } = sessionWithOptions(driver, {
    requireExecutionPermit: true,
    executionPermit: {
      waitForPermit() {
        return new Promise<boolean>((resolve) => {
          release = resolve;
        });
      },
    },
  });
  const inFlight = session.handleLease(leaseFrame("auth-1"));
  await new Promise((r) => setTimeout(r, 10));
  assert.deepEqual(session.activeRunIds, ["run-1"]);
  session.handleDisconnect();
  release(true);
  await inFlight;
  assert.equal(driver.calls, 0);
  assert.equal(driver.spec, null);
  assert.equal(frames.filter((f) => f.type === "run.started").length, 0);
  assert.deepEqual(session.activeRunIds, []);
});
