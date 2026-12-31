import assert from "node:assert/strict";
import { test } from "node:test";

import { BridgeSession, type GatewayFrame } from "../src/bridge-session.ts";
import type { DshRunSpec, DshRunResult, DriverCallbacks } from "../src/dsh-driver.ts";
import type { RunDriver } from "../src/bridge-session.ts";
import { MemoryExecutionJournal, type ExecutionJournal } from "../src/execution-journal.ts";

/** Recording stand-in for the real DSH process driver. */
class FakeDriver implements RunDriver {
  spec: DshRunSpec | null = null;
  events: Array<(cb: DriverCallbacks) => void> = [];
  reportStarted = true;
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
    if (this.reportStarted) callbacks.onStarted?.();
    for (const emit of this.events) emit(callbacks);
    return this.runResult;
  }
  async cancel(): Promise<void> {}
}

/** lease_id -> lease_expires_at for the auto-granting test gateway. */
const leaseExpiries = new Map<string, string>();

function leaseFrame(
  authorizationId: string | null,
  task = "Do the work.",
  overrides: Record<string, unknown> = {},
): GatewayFrame {
  const leaseExpiresAt = new Date(Date.now() + 60_000).toISOString();
  leaseExpiries.set("lease-1", leaseExpiresAt);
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
      lease_expires_at: leaseExpiresAt,
      task_id: "task-1",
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

/**
 * Test gateway for the legacy-shaped tests: negotiates worker_start_v1,
 * injects a memory journal and answers each run.start_requested with a
 * run.start_granted bound to that request (the server side of the
 * two-phase start). New protocol tests construct BridgeSession directly.
 */
function sessionWith(
  driver: RunDriver,
  options: {
    autoGrant?: boolean;
    journal?: ExecutionJournal | null;
    negotiated?: boolean;
    runtimeId?: string;
  } = {},
) {
  const frames: GatewayFrame[] = [];
  const autoGrant = options.autoGrant ?? true;
  const runtimeId = options.runtimeId ?? "runtime-test";
  const journal = options.journal === undefined ? new MemoryExecutionJournal() : options.journal;
  let session!: BridgeSession;
  const sendFrame = (f: GatewayFrame): void => {
    frames.push(f);
    if (autoGrant && f.type === "run.start_requested") {
      const payload = f.payload as { run_id: string; lease_id: string };
      const expires =
        leaseExpiries.get(payload.lease_id) ?? [...leaseExpiries.values()].at(-1) ?? "";
      queueMicrotask(() => {
        void session.handleCommand({
          protocol_version: 1,
          message_id: `grant-${f.message_id}`,
          type: "run.start_granted",
          command_id: `permit-${payload.run_id}-${payload.lease_id}`,
          correlation_id: f.message_id,
          payload: {
            run_id: payload.run_id,
            lease_id: payload.lease_id,
            runtime_id: runtimeId,
            grant_expires_at: expires,
          },
        });
      });
    }
  };
  session = new BridgeSession(driver, { sendFrame }, 240_000, undefined, {
    journal,
    runtimeId,
    workerStartNegotiated: options.negotiated ?? autoGrant,
  });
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
  const acks = frames.filter(
    (f) => f.type === "command.ack" && f.command_id === "cmd-1",
  );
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
  // no run.started for the rejected second lease (run-1 starts only after
  // the driver reports its actual start once the gate releases).
  const startedRunsBefore = frames
    .filter((f) => f.type === "run.started")
    .map((f) => (f.payload as Record<string, unknown>).run_id);
  assert.equal(startedRunsBefore.includes("run-2"), false);

  release();
  await first;
  const startedRuns = frames
    .filter((f) => f.type === "run.started")
    .map((f) => (f.payload as Record<string, unknown>).run_id);
  assert.deepEqual(startedRuns, ["run-1"]);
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
  assert.deepEqual(session.activeRunIds, ["run-1"]);
  assert.equal(frames.filter((f) => f.type === "run.failed").length, 0);

  release();
  await first;
  const startedRuns = frames
    .filter((f) => f.type === "run.started")
    .map((f) => (f.payload as Record<string, unknown>).run_id);
  assert.deepEqual(startedRuns, ["run-1"]);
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
// H-01 rev 2: worker two-phase start (Prepare -> Request -> Grant -> Start)
// ---------------------------------------------------------------------

interface RawSessionOptions {
  journal?: ExecutionJournal | null;
  negotiated?: boolean;
  runtimeId?: string;
  retryIntervalMs?: number;
  maxRetries?: number;
  now?: () => number;
}

function rawSession(driver: RunDriver, options: RawSessionOptions = {}) {
  const frames: GatewayFrame[] = [];
  const session = new BridgeSession(
    driver,
    { sendFrame: (f) => frames.push(f) },
    240_000,
    undefined,
    {
      journal: options.journal === undefined ? new MemoryExecutionJournal() : options.journal,
      workerStartNegotiated: options.negotiated ?? true,
      runtimeId: options.runtimeId ?? "runtime-test",
      startRequestRetryIntervalMs: options.retryIntervalMs ?? 1_000,
      maxStartRequestRetries: options.maxRetries ?? 3,
      ...(options.now !== undefined ? { now: options.now } : {}),
    },
  );
  return { session, frames };
}

function requestFrames(frames: GatewayFrame[]): GatewayFrame[] {
  return frames.filter((f) => f.type === "run.start_requested");
}

function grantFrameFor(
  request: GatewayFrame,
  overrides: Record<string, unknown> = {},
): GatewayFrame {
  const req = request.payload as { run_id: string; lease_id: string };
  return {
    protocol_version: 1,
    message_id: `grant-${request.message_id}`,
    type: "run.start_granted",
    command_id: `permit-${req.lease_id}`,
    correlation_id: request.message_id,
    payload: {
      run_id: req.run_id,
      lease_id: req.lease_id,
      runtime_id: "runtime-test",
      grant_expires_at: leaseExpiries.get(req.lease_id) ?? new Date(Date.now() + 60_000).toISOString(),
      ...overrides,
    },
  };
}

function denyFrameFor(
  request: GatewayFrame,
  reason = "authorization_invalid",
): GatewayFrame {
  const req = request.payload as { run_id: string; lease_id: string };
  return {
    protocol_version: 1,
    message_id: `deny-${request.message_id}`,
    type: "run.start_denied",
    command_id: null,
    correlation_id: request.message_id,
    payload: { run_id: req.run_id, lease_id: req.lease_id, reason_code: reason },
  };
}

function ackFrames(frames: GatewayFrame[], commandId?: string): GatewayFrame[] {
  return frames.filter(
    (f) =>
      f.type === "command.ack" &&
      (commandId === undefined || f.command_id === commandId),
  );
}

function ackCode(frame: GatewayFrame): unknown {
  return (frame.payload as Record<string, unknown>).error_code;
}

function ackStatus(frame: GatewayFrame): unknown {
  return (frame.payload as Record<string, unknown>).status;
}

test("H-01 worker lease is refused when worker_start_v1 was not negotiated", async () => {
  const driver = new FakeDriver();
  const { session, frames } = sessionWith(driver, { autoGrant: false, negotiated: false });
  await session.handleLease(leaseFrame("auth-1"));
  assert.equal(driver.spec, null);
  assert.ok(ackFrames(frames).some((f) => ackCode(f) === "worker_start_unsupported"));
  assert.equal(frames.filter((f) => f.type === "run.start_requested").length, 0);
});

test("H-01 worker lease only prepares: ack ok, sends run.start_requested, no driver", async () => {
  const driver = new FakeDriver();
  const { session, frames } = rawSession(driver, { retryIntervalMs: 50 });
  const lease = leaseFrame("auth-1");
  const inFlight = session.handleLease(lease);
  await new Promise((r) => setTimeout(r, 10));
  // Prepared, request sent, driver NOT invoked yet.
  assert.equal(driver.spec, null);
  assert.equal(frames.filter((f) => f.type === "run.started").length, 0);
  const leaseAck = ackFrames(frames, "cmd-1")[0];
  assert.equal(ackStatus(leaseAck as GatewayFrame), "ok");
  const requests = requestFrames(frames);
  assert.equal(requests.length, 1);
  const request = requests[0] as GatewayFrame;
  assert.equal(request.command_id, null);
  assert.equal(request.correlation_id, "cmd-1");
  assert.deepEqual(request.payload, { run_id: "run-1", lease_id: "lease-1" });
  assert.ok(typeof request.message_id === "string" && request.message_id.length > 0);
  assert.deepEqual(session.activeRunIds, ["run-1"]);

  // Deny settles the preparation without any execution or ack for the denial.
  const beforeAcks = ackFrames(frames).length;
  await session.handleCommand(denyFrameFor(request));
  await inFlight;
  assert.equal(driver.spec, null);
  assert.equal(frames.filter((f) => f.type === "run.started").length, 0);
  assert.equal(ackFrames(frames).length, beforeAcks, "run.start_denied is never acked");
  assert.deepEqual(session.activeRunIds, []);
});

test("H-01 grant accepted: ack ok, driver starts once, run.started carries permit id", async () => {
  const driver = new FakeDriver();
  const journal = new MemoryExecutionJournal();
  const { session, frames } = rawSession(driver, { journal });
  const inFlight = session.handleLease(leaseFrame("auth-1"));
  await new Promise((r) => setTimeout(r, 5));
  const request = requestFrames(frames)[0] as GatewayFrame;
  const grant = grantFrameFor(request);
  await session.handleCommand(grant);
  await inFlight;

  assert.equal(driver.spec !== null, true);
  const grantAck = ackFrames(frames, "permit-lease-1")[0];
  assert.equal(ackStatus(grantAck as GatewayFrame), "ok");
  const started = frames.filter((f) => f.type === "run.started");
  assert.equal(started.length, 1);
  assert.equal(started[0]?.correlation_id, "permit-lease-1");
  assert.deepEqual(started[0]?.payload, { run_id: "run-1", lease_id: "lease-1" });
  // The running status event is emitted only after the actual start report.
  const eventFrames = frames.filter((f) => f.type === "run.event");
  assert.equal((eventFrames[0]?.payload as Record<string, unknown>).type, "status");
  assert.equal(
    ((eventFrames[0]?.payload as Record<string, unknown>).data as Record<string, unknown>).status,
    "running",
  );
  assert.ok(frames.indexOf(started[0] as GatewayFrame) < frames.indexOf(eventFrames[0] as GatewayFrame));
  // Durable single execution claim and confirmation cleaned after send.
  assert.equal(journal.claimExecution("run-1", "lease-1", "permit-lease-1"), false);
  assert.deepEqual(journal.listPendingConfirmations(), []);
  assert.deepEqual(session.activeRunIds, []);
});

test("H-01 run.start_requested retries the same message_id every interval up to 3 times", async () => {
  const driver = new FakeDriver();
  const { session, frames } = rawSession(driver, { retryIntervalMs: 20, maxRetries: 3 });
  const lease = leaseFrame("auth-1");
  const expires = new Date(Date.now() + 160).toISOString();
  (lease.payload as Record<string, unknown>).lease_expires_at = expires;
  leaseExpiries.set("lease-1", expires);
  await session.handleLease(lease); // no grant: waits until the lease deadline
  assert.equal(driver.spec, null);
  const requests = requestFrames(frames);
  assert.equal(requests.length, 4, "initial send + at most 3 retries");
  const ids = new Set(requests.map((f) => f.message_id));
  assert.equal(ids.size, 1, "retries keep the same request id");
  for (const frame of requests) {
    assert.equal(frame.correlation_id, "cmd-1");
    assert.deepEqual(frame.payload, { run_id: "run-1", lease_id: "lease-1" });
  }
  assert.equal(frames.filter((f) => f.type === "run.started").length, 0);
  assert.deepEqual(session.activeRunIds, []);
});

test("H-01 grant validation: tampered correlation/runtime/deadline/payload never starts", async () => {
  const driver = new FakeDriver();
  const { session, frames } = rawSession(driver);
  const inFlight = session.handleLease(leaseFrame("auth-1"));
  await new Promise((r) => setTimeout(r, 5));
  const request = requestFrames(frames)[0] as GatewayFrame;

  const badGrants: Array<[GatewayFrame, string, string]> = [
    [
      { ...grantFrameFor(request), correlation_id: "req-wrong", command_id: "permit-correlation" },
      "permit-correlation",
      "permit_mismatch",
    ],
    [
      {
        ...grantFrameFor(request, { runtime_id: "another-runtime" }),
        command_id: "permit-runtime",
      },
      "permit-runtime",
      "permit_mismatch",
    ],
    [
      {
        ...grantFrameFor(request, {
          grant_expires_at: new Date(
            Date.parse(leaseExpiries.get("lease-1") as string) + 1000,
          ).toISOString(),
        }),
        command_id: "permit-extended",
      },
      "permit-extended",
      "permit_mismatch",
    ],
    [
      {
        ...grantFrameFor(request),
        command_id: "permit-extra",
        payload: { ...(grantFrameFor(request).payload as object), extra: true },
      },
      "permit-extra",
      "invalid_payload",
    ],
    [
      {
        ...grantFrameFor(request, { lease_id: "lease-old" }),
        command_id: "permit-lease-old",
      },
      "permit-lease-old",
      "permit_mismatch",
    ],
    [
      {
        ...grantFrameFor(request),
        command_id: "permit-expired",
        payload: {
          ...(grantFrameFor(request).payload as object),
          grant_expires_at: new Date(Date.now() - 1000).toISOString(),
        },
      },
      "permit-expired",
      "permit_mismatch",
    ],
  ];
  for (const [bad, commandId, errorCode] of badGrants) {
    await session.handleCommand(bad);
    const ack = ackFrames(frames, commandId)[0];
    assert.equal(ackStatus(ack as GatewayFrame), "rejected", `command ${commandId}`);
    assert.equal(ackCode(ack as GatewayFrame), errorCode, `command ${commandId}`);
  }
  assert.equal(driver.spec, null, "no invalid grant may invoke the driver");
  assert.equal(frames.filter((f) => f.type === "run.started").length, 0);

  // A valid grant then succeeds exactly once; replays never re-run.
  const valid = grantFrameFor(request);
  await session.handleCommand(valid);
  await inFlight;
  const startedBefore = frames.filter((f) => f.type === "run.started").length;
  assert.equal(startedBefore, 1);
  await session.handleCommand(valid); // same command id + same content: replay ack
  assert.equal(frames.filter((f) => f.type === "run.started").length, 1);
});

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

test("H-01 a second grant command for the same lease never re-executes", async () => {
  const driver = new CountingDriver();
  const { session, frames } = rawSession(driver);
  const inFlight = session.handleLease(leaseFrame("auth-1"));
  await new Promise((r) => setTimeout(r, 5));
  const request = requestFrames(frames)[0] as GatewayFrame;
  await session.handleCommand(grantFrameFor(request));
  await inFlight;
  assert.equal(driver.calls, 1);
  // A new command id replaying the same permit arrives after completion:
  // the preparation is gone, so it is rejected and the driver is not re-run.
  const second = {
    ...grantFrameFor(request),
    command_id: "permit-lease-1-second",
    message_id: "grant-second",
  };
  await session.handleCommand(second);
  assert.equal(driver.calls, 1);
  const ack = ackFrames(frames, "permit-lease-1-second")[0] as GatewayFrame;
  assert.equal(ackStatus(ack), "rejected");
});

test("H-01 cancelled while waiting: cancel wins, late grant is rejected, driver 0", async () => {
  const driver = new FakeDriver();
  const { session, frames } = rawSession(driver);
  const inFlight = session.handleLease(leaseFrame("auth-1"));
  await new Promise((r) => setTimeout(r, 5));
  const request = requestFrames(frames)[0] as GatewayFrame;
  await session.handleCommand({
    protocol_version: 1,
    message_id: "m-cancel",
    type: "run.cancel",
    command_id: "cmd-cancel",
    correlation_id: null,
    payload: { run_id: "run-1", reason_code: "authorization_withdrawn" },
  });
  await inFlight;
  assert.equal(driver.spec, null);
  assert.equal(frames.filter((f) => f.type === "run.started").length, 0);
  assert.deepEqual(session.activeRunIds, []);
  // Late grant arrives for the abandoned preparation.
  await session.handleCommand(grantFrameFor(request));
  assert.equal(driver.spec, null);
  const lateAck = ackFrames(frames, "permit-lease-1")[0] as GatewayFrame;
  assert.equal(ackStatus(lateAck), "rejected");
});

test("H-01 disconnect while waiting releases the slot; late grant is inert", async () => {
  const driver = new FakeDriver();
  const { session, frames } = rawSession(driver);
  const inFlight = session.handleLease(leaseFrame("auth-1"));
  await new Promise((r) => setTimeout(r, 5));
  const request = requestFrames(frames)[0] as GatewayFrame;
  session.handleDisconnect();
  await inFlight;
  assert.equal(driver.spec, null);
  assert.deepEqual(session.activeRunIds, []);
  await session.handleCommand(grantFrameFor(request));
  assert.equal(driver.spec, null);
  assert.equal(frames.filter((f) => f.type === "run.started").length, 0);
});

test("H-01 expired lease while waiting never starts the driver", async () => {
  const driver = new FakeDriver();
  const { session, frames } = rawSession(driver);
  const lease = leaseFrame("auth-1");
  const soon = new Date(Date.now() + 40).toISOString();
  (lease.payload as Record<string, unknown>).lease_expires_at = soon;
  leaseExpiries.set("lease-1", soon);
  await session.handleLease(lease);
  assert.equal(driver.spec, null);
  assert.equal(frames.filter((f) => f.type === "run.started").length, 0);
  assert.deepEqual(session.activeRunIds, []);
});

test("H-01 journal unavailable or already claimed refuses execution", async () => {
  for (const journal of [
    null,
    {
      claimExecution: () => {
        throw new Error("disk full");
      },
      recordConfirmationPending: () => {},
      markConfirmationSent: () => {},
      listPendingConfirmations: () => [],
    } satisfies ExecutionJournal,
    {
      claimExecution: () => false,
      recordConfirmationPending: () => {},
      markConfirmationSent: () => {},
      listPendingConfirmations: () => [],
    } satisfies ExecutionJournal,
  ]) {
    const driver = new FakeDriver();
    const { session, frames } = rawSession(driver, { journal });
    const inFlight = session.handleLease(leaseFrame("auth-1"));
    await new Promise((r) => setTimeout(r, 5));
    const request = requestFrames(frames)[0] as GatewayFrame;
    await session.handleCommand(grantFrameFor(request));
    await inFlight;
    assert.equal(driver.spec, null, "no driver without a durable execution intent");
    assert.equal(frames.filter((f) => f.type === "run.started").length, 0);
    const ack = ackFrames(frames, "permit-lease-1")[0] as GatewayFrame;
    assert.equal(ackStatus(ack), "rejected");
    assert.ok(
      ["execution_journal_unavailable", "already_started"].includes(
        ackCode(ack) as string,
      ),
    );
    assert.deepEqual(session.activeRunIds, []);
  }
});

test("H-01 no run.started when the driver never reports an actual start", async () => {
  const driver = new FakeDriver();
  driver.reportStarted = false;
  const { session, frames } = rawSession(driver);
  const inFlight = session.handleLease(leaseFrame("auth-1"));
  await new Promise((r) => setTimeout(r, 5));
  const request = requestFrames(frames)[0] as GatewayFrame;
  await session.handleCommand(grantFrameFor(request));
  await inFlight;
  assert.equal(driver.spec !== null, true);
  assert.equal(frames.filter((f) => f.type === "run.started").length, 0);
  assert.ok(frames.some((f) => f.type === "run.completed"));
});

test("H-01 pending confirmation is persisted and re-reported after reconnect", async () => {
  const journal = new MemoryExecutionJournal();
  journal.recordConfirmationPending("run-9", "lease-9", "permit-9");
  const driver = new FakeDriver();
  const { session, frames } = rawSession(driver, { journal });
  session.replayPendingConfirmations();
  const started = frames.filter((f) => f.type === "run.started");
  assert.equal(started.length, 1);
  assert.equal(started[0]?.correlation_id, "permit-9");
  assert.deepEqual(started[0]?.payload, { run_id: "run-9", lease_id: "lease-9" });
  assert.deepEqual(journal.listPendingConfirmations(), []);
  // Another reconnect with nothing pending sends nothing.
  session.replayPendingConfirmations();
  assert.equal(frames.filter((f) => f.type === "run.started").length, 1);
});

test("H-01 scheduler leases keep the legacy direct start path", async () => {
  const driver = new FakeDriver();
  const { session, frames } = rawSession(driver, { negotiated: false });
  const lease = leaseFrame(null);
  (lease.payload as Record<string, unknown>).kind = "scheduler";
  await session.handleLease(lease);
  assert.equal(driver.spec !== null, true);
  assert.equal(frames.filter((f) => f.type === "run.started").length, 1);
  assert.equal(frames.filter((f) => f.type === "run.start_requested").length, 0);
});
