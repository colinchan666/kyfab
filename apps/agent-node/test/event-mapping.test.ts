import assert from "node:assert/strict";
import { test } from "node:test";

import {
  mapDshEvent,
  classifyOutcome,
  type DshStreamEvent,
} from "../src/event-mapping.ts";

test("status phase/turn/step map to a log record, not a status enum", () => {
  // DSH status events carry driver diagnostics (phase/turn/step);
  // RunEventStatusData.status only accepts RunStatus enum values.
  const events = mapDshEvent({ type: "status", phase: "step_start", turn: 1, step: 3 });
  assert.deepEqual(events, [
    { type: "log", data: { level: "info", message: "step_start turn 1 step 3" } },
  ]);
});

test("run_status events with legal RunStatus values map to status records", () => {
  for (const status of ["running", "waiting_approval", "completed"] as const) {
    const events = mapDshEvent({ type: "run_status", status });
    assert.deepEqual(events, [{ type: "status", data: { status } }]);
  }
});

test("run_status events with unknown values map to nothing", () => {
  assert.deepEqual(mapDshEvent({ type: "run_status", status: "step_start" }), []);
  assert.deepEqual(mapDshEvent({ type: "run_status" }), []);
});

test("text events map to message summaries", () => {
  const events = mapDshEvent({ type: "text", text: "Reading the facade module." });
  assert.deepEqual(events, [
    { type: "message", data: { summary: "Reading the facade module." } },
  ]);
});

test("empty text and thinking events map to nothing", () => {
  assert.deepEqual(mapDshEvent({ type: "text", text: "" }), []);
  assert.deepEqual(mapDshEvent({ type: "thinking", thinking: "" }), []);
});

test("thinking maps to a bracketed message", () => {
  const events = mapDshEvent({ type: "thinking", thinking: "planning the edit" });
  assert.deepEqual(events, [
    { type: "message", data: { summary: "[thinking] planning the edit" } },
  ]);
});

test("tool_call maps with callId correlation and argv summary", () => {
  const events = mapDshEvent({
    type: "tool_call",
    callId: "call-1",
    tool: "shell",
    argv_summary: "pnpm test -- payment",
  } as DshStreamEvent);
  assert.deepEqual(events, [
    {
      type: "tool.call",
      data: { tool: "shell", call_id: "call-1", argv_summary: "pnpm test -- payment" },
    },
  ]);
});

test("tool_call without callId logs a warning instead of an uncorrelated record", () => {
  const events = mapDshEvent({ type: "tool_call", tool: "shell" });
  assert.equal(events.length, 1);
  assert.equal(events[0]?.type, "log");
});

test("tool_result maps with callId and summary", () => {
  const events = mapDshEvent({
    type: "tool_result",
    callId: "call-1",
    status: "completed",
  } as DshStreamEvent);
  assert.deepEqual(events, [
    { type: "tool.result", data: { call_id: "call-1", summary: "completed" } },
  ]);
});

test("unknown event types map to nothing", () => {
  assert.deepEqual(mapDshEvent({ type: "session", sessionId: "s1" }), []);
  assert.deepEqual(mapDshEvent({ type: "final", reason: { kind: "completed" } }), []);
});

test("message summaries are truncated at the contract limit", () => {
  const events = mapDshEvent({ type: "text", text: "x".repeat(20_000) });
  assert.equal(events[0]?.type === "message" ? events[0].data.summary.length : 0, 10_000);
});

test("exit 0 + completed final maps to completed", () => {
  const outcome = classifyOutcome(0, { type: "final", text: "POCOK", reason: { kind: "completed" } }, null, null);
  assert.deepEqual(outcome, { kind: "completed", text: "POCOK" });
});

test("exit 130 maps to cancelled regardless of other events", () => {
  const outcome = classifyOutcome(130, null, {
    type: "error",
    message: "flush on a closed handle",
  }, null);
  assert.deepEqual(outcome, { kind: "cancelled" });
});

test("non-zero non-130 exits map to failed with the error message", () => {
  const outcome = classifyOutcome(1, null, { type: "error", message: "MISSING_CREDENTIAL" }, null);
  assert.deepEqual(outcome, {
    kind: "failed",
    code: "dsh_run_failed",
    message: "MISSING_CREDENTIAL",
  });
  const noError = classifyOutcome(2, null, null, null);
  assert.equal(noError.kind, "failed");
});

test("a signal-driven exit maps to cancelled, never dsh_unexpected_exit (IND-01)", () => {
  // The SIGKILL escalation path: the child is killed by a signal, so
  // exitCode is null and signalCode carries the truth. ADR 0005 says a
  // signal-triggered exit is run.cancelled, not run.failed.
  assert.deepEqual(classifyOutcome(null, null, null, "SIGKILL"), { kind: "cancelled" });
  assert.deepEqual(classifyOutcome(null, null, null, "SIGINT"), { kind: "cancelled" });
  // a live process (no signal, no exit) still maps to the failed sentinel
  const outcome = classifyOutcome(null, null, null, null);
  assert.equal(outcome.kind, "failed");
});
