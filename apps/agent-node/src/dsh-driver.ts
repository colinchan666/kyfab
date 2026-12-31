/**
 * B-05 DSH process driver: spawns the official headless CLI, streams
 * NDJSON events, applies the ADR 0005 signal semantics (SIGINT →
 * cancelled, exit 130 convention), and surfaces a typed event sequence
 * to the bridge session.
 *
 * The driver never forks or patches the DSH kernel; it wraps the
 * documented CLI surface exactly the way the B-01 PoC harness proved
 * (apps/agent-node/poc/dsh_remote_poc.py).
 */

import { spawn } from "node:child_process";
import type { Readable } from "node:stream";
import { createInterface } from "node:readline";
import { setTimeout as delay } from "node:timers/promises";

import { classifyOutcome, type DshStreamEvent, type DshRunOutcome } from "./event-mapping.ts";

export interface DshRunSpec {
  /** Task text submitted to the DSH agent. */
  task: string;
  /** Per-run isolated working directory. */
  workspaceDir: string;
  /** Permission preset passed as --permission-mode. */
  permissionMode: "read-only" | "workspace-write" | "danger-full-access";
  /** Approval policy; headless has no answerer, so "ask" fails closed. */
  approvalPolicy: "ask" | "never";
  /** Extra writable roots granted under workspace-write. */
  addDirs: string[];
  /** Resume a persisted session instead of starting fresh. */
  sessionId?: string;
  /** Override the dsh executable (tests point this at a fake bin). */
  dshBin?: string;
}

export interface DriverCallbacks {
  onEvent(event: DshStreamEvent): void;
  /**
   * H-01 rev 2: called once when the driver reports DSH actually started
   * (the DSH `session` event carrying a session id). The bridge does not
   * send `run.started` before this callback fires.
   */
  onStarted?(): void;
}

export interface DshRunResult {
  outcome: DshRunOutcome;
  sessionId: string | null;
  exitCode: number | null;
  /** Terminating signal when the child was killed by one (SIGKILL escalation, uncaught SIGINT). */
  signal: string | null;
  /** Tail of stderr for diagnostics on failed runs (last 500 chars). */
  stderrTail?: string | null;
}

/** The documented DSH SIGINT self-exit convention (ADR 0005). */
export const DSH_SIGINT_EXIT_CODE = 130;

/** Grace period before SIGKILL escalation, in milliseconds. */
const CANCEL_GRACE_MS = 2_000;

/** Diagnostic tail of the child's stderr (IND-04: no longer dropped). */
function stderrTail(chunks: Buffer[]): string | null {
  const text = Buffer.concat(chunks).toString("utf8").trim();
  return text ? text.slice(-500) : null;
}

export class DshProcessDriver {
  private child: { stdout: Readable; stderr: Readable; kill(sig?: NodeJS.Signals): boolean; exitCode: number | null; signalCode: string | null; once(event: string, cb: () => void): void } | null = null;

  get running(): boolean {
    return this.child !== null && this.child.exitCode === null && this.child.signalCode === null;
  }

  /**
   * Build a bridge-synthesized lifecycle status event. The real DSH
   * headless stream has no run-status event; the session feeds these
   * through mapDshEvent so the run event stream carries legal
   * RunStatus records at lifecycle nodes (B05-11).
   */
  static runStatusEvent(status: "running"): DshStreamEvent {
    return { type: "run_status", status };
  }

  /**
   * Run one DSH task to completion. Resolves with the classified
   * outcome; rejects only on spawn/timeout infrastructure errors.
   */
  async run(spec: DshRunSpec, callbacks: DriverCallbacks, timeoutMs: number): Promise<DshRunResult> {
    if (this.child !== null) {
      throw new Error("driver is already running a task");
    }
    // NODE_PATH from a wrapping Electron app corrupts DSH module
    // resolution (ADR 0005 boundary).
    const env: NodeJS.ProcessEnv = { ...process.env };
    delete env.NODE_PATH;

    const args: string[] = [
      "--profile",
      "headless",
      "--json",
      "--permission-mode",
      spec.permissionMode,
      "--approval-policy",
      spec.approvalPolicy,
    ];
    for (const dir of spec.addDirs) {
      args.push("--add-dir", dir);
    }
    if (spec.sessionId !== undefined) {
      args.push("--session-id", spec.sessionId);
    }
    args.push(spec.task);

    const bin = spec.dshBin ?? "dsh";
    const child = spawn(bin, args, { cwd: spec.workspaceDir, env, stdio: ["ignore", "pipe", "pipe"] });
    this.child = child;

    let sessionId: string | null = null;
    let finalEvent: DshStreamEvent | null = null;
    let errorEvent: DshStreamEvent | null = null;
    let startedReported = false;

    const stdoutEvents: Array<Promise<void>> = [];
    const stdout = createInterface({ input: child.stdout });
    let stdoutClosed = false;
    const stdoutDone = new Promise<void>((resolve) => {
      stdout.once("close", () => {
        stdoutClosed = true;
        resolve();
      });
    });
    stdout.on("line", (line) => {
      const trimmed = line.trim();
      if (!trimmed) return;
      let event: DshStreamEvent;
      try {
        event = JSON.parse(trimmed) as DshStreamEvent;
      } catch {
        return;
      }
      if (event.type === "session" && typeof event.sessionId === "string") {
        sessionId = event.sessionId;
        if (!startedReported) {
          startedReported = true;
          // The DSH session event is the driver's explicit "started" report.
          callbacks.onStarted?.();
        }
      }
      if (event.type === "final") finalEvent = event;
      if (event.type === "error") errorEvent = event;
      stdoutEvents.push(Promise.resolve(callbacks.onEvent(event)));
    });
    const stderrChunks: Buffer[] = [];
    child.stderr.on("data", (chunk: Buffer) => stderrChunks.push(chunk)); // drained and surfaced as stderrTail (IND-04)

    const exited = new Promise<void>((resolve, reject) => {
      child.once("error", reject);
      child.once("exit", () => resolve());
    });
    // The exit event can fire before readline flushes the last lines;
    // await the stream close so tail events (the error line a signal
    // flush emits) are always observed before classification.
    const exitedAndDrained = (async () => {
      await exited;
      await stdoutDone;
    })();

    // A timeout promise that can be cancelled: a run finishing early
    // must not leave the timer alive holding the process open.
    let timeoutTimer: NodeJS.Timeout | undefined;
    const timeoutFired = new Promise<"timeout">((resolve) => {
      timeoutTimer = setTimeout(() => resolve("timeout"), timeoutMs);
    });

    let result: "exited" | "timeout";
    try {
      try {
        result = await Promise.race([
          exitedAndDrained.then(() => "exited" as const),
          timeoutFired,
        ]);
      } finally {
        clearTimeout(timeoutTimer);
        if (!stdoutClosed) stdout.close();
      }

      if (result === "timeout") {
        // Hard cancel: escalate to SIGKILL after a grace period. The
        // grace timer is clearable so a child exiting right after the
        // SIGINT does not leave a dangling 2s timer (B05-05).
        child.kill("SIGINT");
        let graceTimer: NodeJS.Timeout | undefined;
        const graceFired = new Promise<"grace">((resolve) => {
          graceTimer = setTimeout(() => resolve("grace"), CANCEL_GRACE_MS);
        });
        let grace: "exited" | "grace";
        try {
          grace = await Promise.race([
            exitedAndDrained.then(() => "exited" as const),
            graceFired,
          ]);
        } finally {
          clearTimeout(graceTimer);
        }
        if (grace === "grace") {
          child.kill("SIGKILL");
          await exitedAndDrained;
        }
        await Promise.allSettled(stdoutEvents);
        return {
          outcome: {
            kind: "cancelled",
          },
          sessionId,
          exitCode: child.exitCode,
          signal: child.signalCode,
          stderrTail: stderrTail(stderrChunks),
        };
      }

      await Promise.allSettled(stdoutEvents);
      const outcome = classifyOutcome(child.exitCode, finalEvent, errorEvent, child.signalCode);
      return {
        outcome,
        sessionId,
        exitCode: child.exitCode,
        signal: child.signalCode,
        stderrTail: stderrTail(stderrChunks),
      };
    } finally {
      // Spawn failures, rejections, and every normal path must release
      // the driver for the next run (B05-06).
      this.child = null;
    }
  }

  /**
   * Request cancellation of the running task: SIGINT first (the
   * documented convention the driver maps to run.cancelled), SIGKILL
   * only after a grace period.
   */
  async cancel(): Promise<void> {
    const child = this.child;
    if (child === null) return;
    child.kill("SIGINT");
    await new Promise<void>((resolve) => {
      const timer = setTimeout(() => {
        child.kill("SIGKILL");
        resolve();
      }, CANCEL_GRACE_MS);
      child.once("exit", () => {
        clearTimeout(timer);
        resolve();
      });
    });
    // Give the flushed tail lines a beat to reach the line parser.
    await new Promise((r) => setTimeout(r, 50));
  }
}
