import assert from "node:assert/strict";
import { test } from "node:test";
import { once } from "node:events";
import { mkdtemp, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import { join } from "node:path";

import { DshProcessDriver, DSH_SIGINT_EXIT_CODE } from "../src/dsh-driver.ts";
import type { DshStreamEvent } from "../src/event-mapping.ts";

/**
 * Drives the real driver against a fake `dsh` shell script, not the
 * real CLI: the driver only needs a child process that emits the
 * documented NDJSON surface on stdout.
 */

async function writeFakeDsh(script: string): Promise<{ dir: string; bin: string }> {
  const dir = await mkdtemp(join(tmpdir(), "kyfab-driver-"));
  const bin = join(dir, "dsh");
  await writeFile(bin, `#!/bin/sh\n${script}\n`, { mode: 0o755 });
  return { dir, bin };
}

function driverWithBin(bin: string): DshProcessDriver {
  void bin;
  return new DshProcessDriver();
}

function spec(dir: string, bin: string, overrides: Partial<import("../src/dsh-driver.ts").DshRunSpec> = {}) {
  return {
    task: "t",
    workspaceDir: dir,
    permissionMode: "workspace-write" as const,
    approvalPolicy: "never" as const,
    addDirs: [] as string[],
    dshBin: bin,
    ...overrides,
  };
}

test("completed run: NDJSON events stream through and classify as completed", async () => {
  const { dir, bin } = await writeFakeDsh(
    `printf '%s\\n' '{"type":"session","sessionId":"s1"}' '{"type":"text","text":"hello"}' '{"type":"final","reason":{"kind":"completed"},"text":"POCOK"}'`,
  );
  const driver = driverWithBin(bin);
  const events: DshStreamEvent[] = [];
  const result = await driver.run(
    spec(dir, bin, { task: "say POCOK" }),
    { onEvent: (e) => events.push(e) },
    10_000,
  );
  assert.equal(result.exitCode, 0);
  assert.equal(result.sessionId, "s1");
  assert.equal(result.outcome.kind, "completed");
  assert.equal("text" in result.outcome ? result.outcome.text : "", "POCOK");
  assert.deepEqual(events.map((e) => e.type), ["session", "text", "final"]);
});

test("error run: exit 1 with error event classifies as failed", async () => {
  const { dir, bin } = await writeFakeDsh(
    `printf '%s\\n' '{"type":"session","sessionId":"s2"}' '{"type":"error","message":"MISSING_CREDENTIAL"}'\nexit 1`,
  );
  const driver = driverWithBin(bin);
  const result = await driver.run(
    spec(dir, bin, { permissionMode: "read-only" }),
    { onEvent: () => {} },
    10_000,
  );
  assert.equal(result.outcome.kind, "failed");
  assert.equal("code" in result.outcome ? result.outcome.code : "", "dsh_run_failed");
});

test("cancel: SIGINT self-exit 130 classifies as cancelled", async () => {
  // Child catches SIGINT, flushes a final error line, and exits 130 —
  // the documented DSH convention (ADR 0005). The trap body uses double
  // quotes so the JSON single quotes cannot break the trap string.
  // The session line is emitted AFTER the trap is installed, so waiting
  // for it removes the fixed-sleep race (B05-10).
  const { dir, bin } = await writeFakeDsh(
    `trap "printf '%s\\\\n' '{\\"type\\":\\"error\\",\\"message\\":\\"flush on a closed handle\\"}'; exit ${DSH_SIGINT_EXIT_CODE}" INT
    printf '%s\\n' '{"type":"session","sessionId":"s3"}'
    while true; do sleep 0.2; done`,
  );
  const driver = driverWithBin(bin);
  const events: DshStreamEvent[] = [];
  const sessionSeen = new Promise<void>((resolve) => {
    const interval = setInterval(() => {
      if (events.some((e) => e.type === "session")) {
        clearInterval(interval);
        resolve();
      }
    }, 10);
  });
  const inFlight = driver.run(
    spec(dir, bin),
    { onEvent: (e) => events.push(e) },
    60_000,
  );
  await sessionSeen;
  const cancelDone = driver.cancel();
  const result = await inFlight;
  await cancelDone;
  assert.equal(result.outcome.kind, "cancelled");
  assert.equal(result.exitCode, DSH_SIGINT_EXIT_CODE);
  assert.ok(events.some((e) => e.type === "error"));
});

test("cancel escalation: a child ignoring SIGINT is SIGKILLed and still classifies as cancelled (IND-01)", async () => {
  // The child traps SIGINT to `true` — it never honors the convention.
  // The driver must escalate to SIGKILL after the grace period, and the
  // signal-driven exit is cancelled per ADR 0005 (never
  // dsh_unexpected_exit), with the signal surfaced in the result.
  const { dir, bin } = await writeFakeDsh(
    `trap 'true' INT
    printf '%s\\n' '{"type":"session","sessionId":"s6"}'
    while true; do sleep 0.2; done`,
  );
  const driver = driverWithBin(bin);
  const events: DshStreamEvent[] = [];
  const sessionSeen = new Promise<void>((resolve) => {
    const interval = setInterval(() => {
      if (events.some((e) => e.type === "session")) {
        clearInterval(interval);
        resolve();
      }
    }, 10);
  });
  const inFlight = driver.run(
    spec(dir, bin),
    { onEvent: (e) => events.push(e) },
    60_000,
  );
  await sessionSeen;
  const cancelDone = driver.cancel();
  const result = await inFlight;
  await cancelDone;
  assert.equal(result.outcome.kind, "cancelled", "a signal-killed child is cancelled, never failed");
  assert.equal(result.signal, "SIGKILL");
  assert.equal(result.exitCode, null);
});

test("timeout: a wedged run is cancelled without hanging past the timeout", async () => {
  const { dir, bin } = await writeFakeDsh(
    `printf '%s\\n' '{"type":"session","sessionId":"s4"}'
    while true; do sleep 0.5; done`,
  );
  const driver = driverWithBin(bin);
  const start = Date.now();
  const result = await driver.run(
    spec(dir, bin, { permissionMode: "read-only" }),
    { onEvent: () => {} },
    500,
  );
  assert.equal(result.outcome.kind, "cancelled");
  // timeout(500) + SIGINT grace must return well before the grace cap
  assert.ok(Date.now() - start < 5_000, "timeout path must be bounded");
  assert.equal(result.sessionId, "s4");
});

test("run rejects a second concurrent task", async () => {
  const { dir, bin } = await writeFakeDsh(`sleep 1`);
  const driver = driverWithBin(bin);
  const first = driver.run(
    spec(dir, bin, { permissionMode: "read-only" }),
    { onEvent: () => {} },
    10_000,
  );
  await assert.rejects(
    driver.run(
      spec(dir, bin, { task: "t2", permissionMode: "read-only" }),
      { onEvent: () => {} },
      10_000,
    ),
    /already running/,
  );
  const result = await first;
  assert.ok(result.outcome.kind === "failed" || result.outcome.kind === "cancelled");
});

test("a fast run does not hold the process open on its unused timeout timer (B05-05)", async () => {
  const { dir, bin } = await writeFakeDsh(`exit 0`);
  const driver = driverWithBin(bin);
  const start = Date.now();
  await driver.run(
    spec(dir, bin),
    { onEvent: () => {} },
    // a long timeout: the timer must be cleared when the run exits fast
    30_000,
  );
  const elapsed = Date.now() - start;
  assert.ok(elapsed < 2_000, `run returned in ${elapsed}ms; timeout timer leaked`);
});

test("a timeout-cancelled run does not leak the grace timer after SIGINT exit (B05-05)", async () => {
  // Child exits immediately on SIGINT; the grace timer (2s) must be
  // cleared so the run call returns in well under the grace window.
  const { dir, bin } = await writeFakeDsh(
    `trap 'exit 0' INT
    printf '%s\\n' '{"type":"session","sessionId":"s5"}'
    while true; do sleep 0.2; done`,
  );
  const driver = driverWithBin(bin);
  const events: DshStreamEvent[] = [];
  const start = Date.now();
  const result = await driver.run(
    spec(dir, bin),
    { onEvent: (e) => events.push(e) },
    300,
  );
  const elapsed = Date.now() - start;
  assert.equal(result.outcome.kind, "cancelled");
  // 300ms timeout + fast SIGINT exit; must not include the 2s grace
  assert.ok(elapsed < 1_500, `timeout cancel took ${elapsed}ms; grace timer leaked`);
});

test("a spawn failure rejects but leaves the driver reusable (B05-06)", async () => {
  const driver = new DshProcessDriver();
  await assert.rejects(
    driver.run(
      spec("/tmp", "/definitely/not/dsh"),
      { onEvent: () => {} },
      10_000,
    ),
    /ENOENT|spawn/i,
  );
  // the driver must be reusable after a spawn failure
  const { dir, bin } = await writeFakeDsh(`exit 0`);
  const result = await driver.run(
    spec(dir, bin),
    { onEvent: () => {} },
    10_000,
  );
  assert.ok(result.outcome.kind === "failed" || result.outcome.kind === "cancelled" || result.outcome.kind === "completed");
});

void once;
