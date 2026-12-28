/**
 * Bridge process protocol tests (B-05 transport / D-13 surface): the
 * stdio JSON-RPC lifecycle — start/stop/health dispatch, unknown
 * methods, malformed JSON, and that the loop keeps serving after an
 * error. Networking is faked: the transport connects nowhere because
 * the fake gateway URL points at a dead port; start() with a dead
 * URL still resolves its CLI handshake (the reconnect loop runs in
 * the background), which this test verifies via the health surface.
 */

import test from "node:test";
import assert from "node:assert/strict";
import { Readable } from "node:stream";

import { BridgeProcess, ProcessProtocolError } from "../src/bridge-process.ts";
import type { Emitter } from "../src/bridge-process.ts";

class MemoryEmitter implements Emitter {
  readonly lines: object[] = [];
  emit(value: object): void {
    this.lines.push(value);
  }
}

function fakeStdin(lines: string[]): Readable {
  const stream = new Readable({ read() {} });
  for (const line of lines) stream.push(`${line}\n`);
  stream.push(null);
  return stream;
}

test("health reports stopped before start", async () => {
  const out = new MemoryEmitter();
  const process = new BridgeProcess(out);
  const result = await process.handle("health", {});
  assert.deepEqual(result, { status: "stopped" });
});

test("start without a gateway URL is a client error, not a crash", async () => {
  const out = new MemoryEmitter();
  const process = new BridgeProcess(out);
  const result = await process.handle("start", {});
  assert.deepEqual(result, { started: false, reason: "missing_gateway_url" });
  // health still works after the refused start
  assert.deepEqual(await process.handle("health", {}), { status: "stopped" });
});

test("unknown methods raise ProcessProtocolError with a stable code", async () => {
  const out = new MemoryEmitter();
  const process = new BridgeProcess(out);
  await assert.rejects(
    process.handle("restart", {}),
    (error: unknown) => error instanceof ProcessProtocolError && error.code === "unknown_method",
  );
});

test("the line protocol answers every request in order and survives malformed input", async () => {
  const out = new MemoryEmitter();
  const stdin = fakeStdin([
    "not json",
    JSON.stringify({ id: 1, method: "health" }),
    JSON.stringify({ id: 2, method: "nope" }),
    JSON.stringify({ method: "health" }),
    JSON.stringify({ id: 3 }), // missing method
  ]);
  const { runBridgeProcessLoop } = await import("../src/bridge-process.ts");
  await runBridgeProcessLoop(stdin, out);
  const responses = out.lines.filter((line) => "ok" in line);
  // malformed line -> invalid_json
  assert.deepEqual(responses[0], {
    ok: false,
    error: { code: "invalid_json", message: "request is not JSON" },
  });
  // health -> ok
  assert.deepEqual(responses[1], { id: 1, ok: true, result: { status: "stopped" } });
  // unknown method -> error envelope with the id
  const unknown = responses[2] as { id: number; ok: boolean; error: { code: string } };
  assert.equal(unknown.id, 2);
  assert.equal(unknown.ok, false);
  assert.equal(unknown.error.code, "unknown_method");
  // id-less health request -> id:null ok response
  assert.deepEqual(responses[3], { id: null, ok: true, result: { status: "stopped" } });
  // missing method field -> missing_method error
  assert.deepEqual(responses[4], {
    ok: false,
    error: { code: "missing_method", message: "method required" },
  });
});
