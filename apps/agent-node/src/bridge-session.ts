/**
 * B-05 bridge session: owns the run lifecycle between a gateway lease
 * and the DSH process driver (docs/architecture/interface-contracts.md
 * section 7.3).
 *
 * Responsibilities:
 * - the worker-lease guard: a worker lease without an authorization id
 *   is rejected before any DSH process starts;
 * - run.started / run.event / run.completed / run.cancelled /
 *   run.failed frame payloads with a contract-level monotonic seq per
 *   run;
 * - run.cancel command handling: signal semantics map to a cancelled
 *   outcome, never a failed one (ADR 0005);
 * - command acks exactly once, idempotent on duplicate command ids.
 *
 * The session deliberately contains no networking: the WebSocket
 * transport belongs to the node runtime (B-04/B-06 integration). The
 * bridge exposes frame-producing callbacks so the transport layer can
 * stay thin.
 */

import {
  mapDshEvent,
  type DshStreamEvent,
  type MappedRunEvent,
} from "./event-mapping.ts";
import type { DshRunSpec, DshRunResult, DriverCallbacks } from "./dsh-driver.ts";
import { DSH_SIGINT_EXIT_CODE } from "./dsh-driver.ts";

/** The driver surface the bridge session depends on. */
export interface RunDriver {
  run(spec: DshRunSpec, callbacks: DriverCallbacks, timeoutMs: number): Promise<DshRunResult>;
  cancel(): Promise<void>;
}

/** Gateway frame shape (B-19 GatewayFrame). */
export interface GatewayFrame {
  protocol_version: number;
  message_id: string;
  type: string;
  command_id?: string | null;
  correlation_id?: string | null;
  payload: unknown;
}

export interface RunLeasePayload {
  run_id: string;
  kind: "worker" | "scheduler";
  lease_id: string;
  lease_expires_at?: string;
  project_id?: string;
  task_id?: string | null;
  authorization_id?: string | null;
  project_agent_binding_id?: string;
  agent_id?: string;
  agent_version_id?: string;
  dsh_session_spec?: {
    task?: string;
    permission_mode?: DshRunSpec["permissionMode"];
    approval_policy?: DshRunSpec["approvalPolicy"];
    add_dirs?: string[];
    session_id?: string;
    workspace_dir?: string;
  };
}

export interface BridgeCallbacks {
  sendFrame(frame: GatewayFrame): void;
}

export interface RunEventPayload {
  run_id: string;
  seq: number;
  type: MappedRunEvent["type"];
  occurred_at: string;
  data: MappedRunEvent["data"];
}

export interface RunCompletedPayload {
  run_id: string;
  lease_id: string;
  summary: string | null;
  artifact_refs: Array<{ name: string; object_key: string; bytes: number; sha256: string }>;
}

export interface RunFailedPayload {
  run_id: string;
  lease_id: string;
  failure_code: string;
  recoverable: boolean;
  log_ref: string | null;
}

export interface RunCancelledPayload {
  run_id: string;
  lease_id: string;
  reason: string | null;
}

let messageCounter = 0;

function nextMessageId(): string {
  messageCounter += 1;
  return `bridge-${Date.now().toString(36)}-${messageCounter.toString(36)}`;
}

/**
 * Upper bound for command-id keyed caches (ackedCommands,
 * commandFingerprints, executedLeases). The bridge is a long-lived
 * process; these caches guard duplicate-command replay but must not
 * grow without limit (IND-03). Insertion order gives FIFO eviction.
 */
const COMMAND_CACHE_LIMIT = 256;

/** Contract maxLength for GatewayRunCancelled.reason. */
const REASON_LIMIT = 500;

function truncateReason(reason: string): string {
  return reason.length <= REASON_LIMIT ? reason : reason.slice(0, REASON_LIMIT);
}

export class BridgeSession {
  private readonly driver: RunDriver;
  private readonly callbacks: BridgeCallbacks;
  private readonly runTimeoutMs: number;
  private readonly eventSeqs = new Map<string, number>();
  /** command_id -> ack frame (replay surface). */
  private readonly ackedCommands = new Map<string, GatewayFrame>();
  /** command_id -> payload fingerprint of the accepted/rejected command. */
  private readonly commandFingerprints = new Map<string, string>();
  /** command_id -> lease context for an accepted, already-executing run. */
  private readonly executedLeases = new Set<string>();
  private readonly activeRuns = new Set<string>();
  /** run_id -> cancel reason recorded from a run.cancel command (IND-04). */
  private readonly cancelReasons = new Map<string, string>();

  constructor(driver: RunDriver, callbacks: BridgeCallbacks, runTimeoutMs = 240_000) {
    this.driver = driver;
    this.callbacks = callbacks;
    this.runTimeoutMs = runTimeoutMs;
  }

  get activeRunIds(): string[] {
    return [...this.activeRuns];
  }

  /** Insert then FIFO-evict past the cache bound (IND-03). */
  private rememberAck(commandId: string, frame: GatewayFrame): void {
    this.ackedCommands.set(commandId, frame);
    if (this.ackedCommands.size > COMMAND_CACHE_LIMIT) {
      const oldest = this.ackedCommands.keys().next().value;
      if (oldest !== undefined) this.ackedCommands.delete(oldest);
    }
  }

  private rememberFingerprint(commandId: string, fingerprint: string): void {
    this.commandFingerprints.set(commandId, fingerprint);
    if (this.commandFingerprints.size > COMMAND_CACHE_LIMIT) {
      const oldest = this.commandFingerprints.keys().next().value;
      if (oldest !== undefined) this.commandFingerprints.delete(oldest);
    }
  }

  private rememberExecutedLease(commandId: string): void {
    this.executedLeases.add(commandId);
    if (this.executedLeases.size > COMMAND_CACHE_LIMIT) {
      const oldest = this.executedLeases.values().next().value;
      if (oldest !== undefined) this.executedLeases.delete(oldest);
    }
  }

  /**
   * Apply the worker-lease guard (contract 7.3): run.lease is the only
   * start entry, and a worker lease without an authorization id is
   * rejected before any process starts. Returns the ack frame when
   * rejected, null when the lease is accepted.
   */
  checkLease(lease: GatewayFrame): GatewayFrame | null {
    if (lease.type !== "run.lease") return null;
    const payload = lease.payload as unknown as RunLeasePayload;
    if (payload.kind === "worker" && !payload.authorization_id) {
      return this.ackCommand(lease.command_id ?? undefined, "rejected", "missing_authorization");
    }
    return null;
  }

  /**
   * Ack a server command exactly once; duplicates replay the ack.
   *
   * Only commands carrying a command_id are cached: contract-conformant
   * commands always do, and an undefined id has no replay key — caching
   * it under a "" key made one frame replay another's verdict (IND-02).
   */
  ackCommand(
    commandId: string | undefined,
    status: "ok" | "rejected",
    errorCode?: string,
  ): GatewayFrame {
    if (commandId === undefined) {
      return this.newAckFrame(commandId, status, errorCode);
    }
    const cached = this.ackedCommands.get(commandId);
    if (cached !== undefined) return cached;
    const frame = this.newAckFrame(commandId, status, errorCode);
    this.rememberAck(commandId, frame);
    return frame;
  }

  /**
   * Build an uncached rejected ack. Used when a duplicate command id
   * arrives with a different payload: the conflict verdict must not be
   * masked by the ack cached for the original command.
   */
  private conflictAck(commandId: string | undefined): GatewayFrame {
    return this.newAckFrame(commandId, "rejected", "idempotency_conflict");
  }

  private newAckFrame(
    commandId: string | undefined,
    status: "ok" | "rejected",
    errorCode?: string,
  ): GatewayFrame {
    return {
      protocol_version: 1,
      message_id: nextMessageId(),
      type: "command.ack",
      command_id: commandId ?? null,
      correlation_id: null,
      payload: { command_id: commandId ?? null, status, error_code: errorCode ?? null },
    };
  }

  /**
   * Idempotency guard for a command id: a duplicate of an already-seen
   * command must either replay the same side effects (same payload
   * fingerprint) or be rejected as a conflict (different payload).
   * Returns an error code string on conflict, null when the command may
   * proceed (first occurrence) or replay is allowed (same fingerprint).
   */
  private commandGuard(
    commandId: string | undefined,
    payloadFingerprint: string,
  ): "idempotency_conflict" | null {
    if (commandId === undefined) return null;
    const key = commandId;
    const previous = this.commandFingerprints.get(key);
    if (previous === undefined) {
      this.rememberFingerprint(key, payloadFingerprint);
      return null;
    }
    return previous === payloadFingerprint ? null : "idempotency_conflict";
  }

  /**
   * Handle a server-originated run.lease: validate it, spawn the DSH
   * run through the driver, and stream mapped events. The returned
   * promise resolves when the run reaches a terminal state and the
   * result frame has been sent.
   *
   * Duplicate command ids are execution-idempotent: a retry of the same
   * lease payload replays the original ack and never restarts the DSH
   * run; the same command id with a different payload is rejected with
   * idempotency_conflict.
   */
  async handleLease(lease: GatewayFrame): Promise<void> {
    const payload = lease.payload as unknown as RunLeasePayload;
    const commandId = lease.command_id ?? undefined;
    // Payload shape guard (IND-04): a null/garbage payload must be
    // rejected with an ack, not escape as a TypeError the transport
    // layer would have to catch frame by frame.
    if (
      typeof payload !== "object" ||
      payload === null ||
      typeof payload.run_id !== "string" ||
      typeof payload.lease_id !== "string"
    ) {
      this.callbacks.sendFrame(this.ackCommand(commandId, "rejected", "invalid_payload"));
      return;
    }
    const fingerprint = JSON.stringify([lease.type, payload]);

    // Conflict check first: a command id reused with a different
    // payload is a conflict even when the original already executed.
    const conflict = this.commandGuard(commandId, fingerprint);
    if (conflict !== null) {
      this.callbacks.sendFrame(this.conflictAck(commandId));
      return;
    }

    if (commandId !== undefined && this.executedLeases.has(commandId)) {
      // Already accepted and executing/finished: replay the ack only,
      // never restart the run.
      const replay = this.ackCommand(commandId, "ok");
      this.callbacks.sendFrame(replay);
      return;
    }

    const rejection = this.checkLease(lease);
    if (rejection !== null) {
      this.callbacks.sendFrame(rejection);
      return;
    }
    // Active-run guard (B05-09): the bridge drives one DSH run at a
    // time. Any *new* lease (a command id we have not already
    // accepted) is rejected while a run is executing — including a
    // same-run_id lease with a different command_id, which would
    // otherwise ack ok, double-start, and corrupt the active-run
    // tracking. Duplicate command ids already returned above, so only
    // genuinely new leases reach this check.
    if (this.activeRuns.size > 0) {
      this.callbacks.sendFrame(this.ackCommand(commandId, "rejected", "run_already_active"));
      return;
    }
    const spec = payload.dsh_session_spec ?? {};
    const runSpec: DshRunSpec = {
      task: spec.task ?? "",
      workspaceDir: spec.workspace_dir ?? process.cwd(),
      permissionMode: spec.permission_mode ?? "workspace-write",
      approvalPolicy: spec.approval_policy ?? "ask",
      addDirs: spec.add_dirs ?? [],
      ...(spec.session_id !== undefined ? { sessionId: spec.session_id } : {}),
    };
    if (!runSpec.task) {
      this.callbacks.sendFrame(
        this.ackCommand(commandId, "rejected", "missing_task"),
      );
      return;
    }
    this.callbacks.sendFrame(this.ackCommand(commandId, "ok"));
    if (commandId !== undefined) this.rememberExecutedLease(commandId);
    await this.startRun(payload.run_id, payload.lease_id, runSpec);
  }

  /**
   * Handle a server-originated run.cancel command: ack idempotently,
   * verify the run is active, record the cancel reason for the run's
   * terminal frame (contract: reason_code + detail, IND-04), and
   * cancel the driver. The run's own terminal result frame follows
   * from the driver outcome (a signal-driven exit maps to the
   * run.cancelled frame, ADR 0005).
   */
  async handleCancel(cancel: GatewayFrame): Promise<void> {
    const payload = cancel.payload as unknown as {
      run_id?: string;
      reason_code?: string | null;
      detail?: string | null;
    };
    const commandId = cancel.command_id ?? undefined;
    if (typeof payload !== "object" || payload === null) {
      this.callbacks.sendFrame(this.ackCommand(commandId, "rejected", "invalid_payload"));
      return;
    }
    const fingerprint = JSON.stringify([cancel.type, payload]);
    const conflict = this.commandGuard(commandId, fingerprint);
    if (conflict !== null) {
      this.callbacks.sendFrame(this.conflictAck(commandId));
      return;
    }
    // A duplicate of an already-executed cancel replays the cached ack
    // without touching the driver again.
    if (commandId !== undefined && this.ackedCommands.has(commandId)) {
      this.callbacks.sendFrame(this.ackCommand(commandId, "ok"));
      return;
    }
    const runId = payload.run_id;
    if (runId === undefined || !this.activeRuns.has(runId)) {
      this.callbacks.sendFrame(
        this.ackCommand(commandId, "rejected", "run_not_active"),
      );
      return;
    }
    this.callbacks.sendFrame(this.ackCommand(commandId, "ok"));
    // Record the cancel reason (IND-04): the contract's GatewayRunCancel
    // carries reason_code + optional detail; the run.cancelled terminal
    // frame must report where the cancellation came from.
    const reasonCode = typeof payload.reason_code === "string" ? payload.reason_code : null;
    const detail = typeof payload.detail === "string" ? payload.detail : null;
    this.cancelReasons.set(runId, detail !== null && reasonCode !== null ? `${reasonCode}: ${detail}` : (reasonCode ?? "unspecified"));
    await this.driver.cancel();
  }

  /**
   * Dispatch a server-originated command frame. Unknown command types
   * are rejected with their ack rather than silently dropped.
   */
  async handleCommand(frame: GatewayFrame): Promise<void> {
    switch (frame.type) {
      case "run.lease":
        await this.handleLease(frame);
        return;
      case "run.cancel":
        await this.handleCancel(frame);
        return;
      default:
        this.callbacks.sendFrame(
          this.ackCommand(frame.command_id ?? undefined, "rejected", "unsupported_command"),
        );
    }
  }

  /** Start a run and drive it to a terminal result frame. */
  async startRun(runId: string, leaseId: string, spec: DshRunSpec): Promise<void> {
    this.activeRuns.add(runId);
    this.callbacks.sendFrame({
      protocol_version: 1,
      message_id: nextMessageId(),
      type: "run.started",
      command_id: null,
      correlation_id: null,
      payload: { run_id: runId, lease_id: leaseId },
    });
    // The real DSH stream has no run-status event (B05-11): the bridge
    // synthesizes the running status at the lifecycle node so the run
    // event stream carries a legal RunStatus record.
    this.emitMapped(runId, { type: "run_status", status: "running" });
    try {
      const result = await this.driver.run(
        spec,
        { onEvent: (event) => this.emitMapped(runId, event) },
        this.runTimeoutMs,
      );
      this.sendResultFrame(runId, leaseId, result);
    } catch (error) {
      // Infrastructure failures (spawn errors, driver misuse) still
      // produce a B-19 failure terminal frame instead of a silent
      // hang; the run stays traceable for the control plane.
      const message = error instanceof Error ? error.message : String(error);
      this.callbacks.sendFrame(
        this.frame("run.failed", {
          run_id: runId,
          lease_id: leaseId,
          failure_code: "node_execution_error",
          recoverable: true,
          log_ref: message.slice(0, 500) || null,
        } satisfies RunFailedPayload),
      );
    } finally {
      this.activeRuns.delete(runId);
      // Per-run state is reclaimable at terminal (IND-03): the contract
      // seq restarts with a new run, and no new events can arrive for
      // a terminal run.
      this.eventSeqs.delete(runId);
      this.cancelReasons.delete(runId);
    }
  }

  /** Map and forward one DSH event with the next contract seq. */
  private emitMapped(runId: string, event: DshStreamEvent): void {
    for (const mapped of mapDshEvent(event)) {
      const seq = (this.eventSeqs.get(runId) ?? 0) + 1;
      this.eventSeqs.set(runId, seq);
      const payload: RunEventPayload = {
        run_id: runId,
        seq,
        type: mapped.type,
        occurred_at: new Date().toISOString().replace("+00:00", "Z"),
        data: mapped.data,
      };
      this.callbacks.sendFrame({
        protocol_version: 1,
        message_id: nextMessageId(),
        type: "run.event",
        command_id: null,
        correlation_id: null,
        payload,
      });
    }
  }

  private sendResultFrame(runId: string, leaseId: string, result: DshRunResult): void {
    switch (result.outcome.kind) {
      case "completed": {
        const payload: RunCompletedPayload = {
          run_id: runId,
          lease_id: leaseId,
          // B-19 caps GatewayRunCompleted.summary at 2000 characters.
          summary: result.outcome.text.slice(0, 2000) || null,
          artifact_refs: [],
        };
        this.callbacks.sendFrame(this.frame("run.completed", payload));
        return;
      }
      case "cancelled": {
        // ADR 0005 + B-19 run.cancelled frame: cancellations are a
        // distinct terminal result, never a recoverable failure; DSH
        // has already persisted the session for a future resume. The
        // reason reports where the cancellation came from (command
        // reason_code/detail, timeout, or signal) per GatewayRunCancelled
        // (IND-04).
        const payload: RunCancelledPayload = {
          run_id: runId,
          lease_id: leaseId,
          reason: truncateReason(this.describeCancellation(runId, result)),
        };
        this.callbacks.sendFrame(this.frame("run.cancelled", payload));
        return;
      }
      default: {
        const payload: RunFailedPayload = {
          run_id: runId,
          lease_id: leaseId,
          failure_code: result.outcome.code,
          recoverable: false,
          // Prefer the outcome message; fall back to the child's stderr
          // tail so diagnostics are never dropped (IND-04).
          log_ref:
            ("message" in result.outcome && result.outcome.message.slice(0, 500)) ||
            result.stderrTail ||
            null,
        };
        this.callbacks.sendFrame(this.frame("run.failed", payload));
      }
    }
  }

  /**
   * Where a cancellation came from, per the GatewayRunCancelled
   * description: a run.cancel command's reason_code/detail, a run
   * timeout, or a signal-driven exit (IND-04).
   */
  private describeCancellation(runId: string, result: DshRunResult): string {
    const commandReason = this.cancelReasons.get(runId);
    if (commandReason !== undefined) return `run.cancel command: ${commandReason}`;
    if (result.signal !== null && result.signal !== undefined) {
      return `signal-driven exit (${result.signal})`;
    }
    if (result.exitCode === null || result.exitCode === DSH_SIGINT_EXIT_CODE) {
      return "dsh process ended by cancellation";
    }
    return `dsh process ended by cancellation (exit code ${result.exitCode})`;
  }

  private frame(type: string, payload: object): GatewayFrame {
    return {
      protocol_version: 1,
      message_id: nextMessageId(),
      type,
      command_id: null,
      correlation_id: null,
      payload,
    };
  }
}
