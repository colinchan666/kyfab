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
    [1, 2, 3],
  );
  assert.deepEqual(
    eventFrames.map((f) => (f.payload as Record<string, unknown>).type),
    ["message", "tool.call", "tool.result"],
  );
  for (const frame of eventFrames) {
    assert.equal((frame.payload as Record<string, unknown>).run_id, "run-1");
    assert.ok(typeof (frame.payload as Record<string, unknown>).occurred_at === "string");
  }

  const completed = frames.find((f) => f.type === "run.completed");
  assert.equal((completed?.payload as Record<string, unknown>).summary, "POCOK");
  assert.deepEqual((completed?.payload as Record<string, unknown>).artifact_refs, []);
});

test("a cancelled outcome sends run.failed with run.cancelled and recoverable", async () => {
  const driver = new FakeDriver();
  driver.runResult = {
    outcome: { kind: "cancelled" },
    sessionId: "s1",
    exitCode: 130,
  };
  const { session, frames } = sessionWith(driver);
  await session.handleLease(leaseFrame("auth-1"));
  const failed = frames.find((f) => f.type === "run.failed");
  assert.equal((failed?.payload as Record<string, unknown>).failure_code, "run.cancelled");
  assert.equal((failed?.payload as Record<string, unknown>).recoverable, true);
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
