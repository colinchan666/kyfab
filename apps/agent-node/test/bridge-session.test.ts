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
    payload: { run_id: "run-1", reason: "Owner stopped the run" },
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
    type: "message.deliver",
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
