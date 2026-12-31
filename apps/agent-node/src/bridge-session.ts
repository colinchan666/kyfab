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
  /**
   * Protocol violation report for frames that cannot be handled per
   * contract — e.g. a command without a command_id, which cannot be
   * acked (GatewayCommandAck requires a non-empty command_id) and must
   * not execute either. The transport layer (B-04) logs/alerts these.
   */
  onProtocolError?(message: string): void;
}

/**
 * H-01 / B4: the control-plane execution-permit verifier. The existing
 * protocol cannot prove a worker is permitted to execute before the
 * driver starts (run.started is a "started" notification and
 * command.ack is not a permit); X-01 must confirm the handshake frames
 * before this verifier is backed by the wire. Until then production
 * wiring leaves it unset and `requireExecutionPermit` rejects worker
 * leases with `execution_permit_unavailable`.
 */
export interface ExecutionPermitContext {
  runId: string;
  leaseId: string;
  /** Lease deadline in epoch milliseconds (already validated). */
  expiresAtMs: number;
  signal: AbortSignal;
}

export interface ExecutionPermitVerifier {
  /** Resolve true only when a permit bound to run/lease arrived in time. */
  waitForPermit(context: ExecutionPermitContext): Promise<boolean>;
}

export interface BridgeSessionOptions {
  /** Injectable clock (epoch ms); defaults to Date.now. */
  now?: () => number;
  /**
   * When true, a worker lease is not executed until an execution permit
   * is granted (H-01 / B4). Scheduler leases are unaffected.
   */
  requireExecutionPermit?: boolean;
  executionPermit?: ExecutionPermitVerifier | null;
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

/**
 * Contract A2AMessage (minimal subset the bridge consumes for
 * message.deliver — B-13 minimal / X-02 minimal A2A loop).
 */
export interface A2AMessage {
  message_id: string;
  project_id: string;
  task_id?: string | null;
  from: { type: "agent" | "system"; id: string };
  to: { type: "agent"; id: string };
  type: string;
  protocol_version?: number;
  correlation_id?: string | null;
  idempotency_key?: string | null;
  created_at?: string;
  payload?: unknown;
}

/** Contract GatewayMessageDeliver payload. */
export interface MessageDeliverPayload {
  message: A2AMessage;
}

let messageCounter = 0;

function nextMessageId(): string {
  messageCounter += 1;
  return `bridge-${Date.now().toString(36)}-${messageCounter.toString(36)}`;
}

/**
 * Command dedup retention window (IND-03 round 2). B-19 says
 * "duplicate command_ids treated idempotently"; the node keeps dedup
 * state for this window — aligned with the maximum lease TTL
 * (86400s) so any in-flight lease and its retries stay dedupable —
 * and lazily prunes expired entries. A replay arriving after the
 * window may re-execute; the active-run guard and control-plane
 * reconciliation are the backstop, not the cache.
 */
const COMMAND_RETENTION_MS = 24 * 60 * 60 * 1_000;

/**
 * Contract-declared dedup capacity bound (IND-03 round 3). The
 * GatewayFrame contract states the node keeps dedup state for 24
 * hours and at most this many distinct commands within the window;
 * a replay of a command beyond the capacity bound may re-execute,
 * and the control plane (B-04) must treat it as it would a
 * post-window replay (reconcile via run_already_active). Single-run
 * nodes never approach this bound (each command's run finishes well
 * inside the window).
 */
const COMMAND_CACHE_LIMIT = 4_096;

/**
 * The minimum a server command_id must satisfy to be ackable at all:
 * present and non-empty (GatewayFrame.command_id / GatewayCommandAck
 * command_id are minLength: 1 strings).
 */
function commandIdOf(frame: GatewayFrame): string | null {
  const id = frame.command_id;
  return typeof id === "string" && id.length > 0 ? id : null;
}

/**
 * Parse the contract `lease_expires_at` (format: date-time). Missing,
 * non-string, or unparsable values are invalid; a valid value is epoch ms.
 */
function parseLeaseExpiry(value: unknown): number | null {
  if (typeof value !== "string") return null;
  if (!/^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(\.\d+)?(Z|[+-]\d{2}:\d{2})$/.test(value)) {
    return null;
  }
  const ms = Date.parse(value);
  return Number.isFinite(ms) ? ms : null;
}

/** Contract maxLength for GatewayRunCancelled.reason. */
const REASON_LIMIT = 500;

function truncateReason(reason: string): string {
  return reason.length <= REASON_LIMIT ? reason : reason.slice(0, REASON_LIMIT);
}

export class BridgeSession {
  private readonly driver: RunDriver;
  private readonly callbacks: BridgeCallbacks;
  private readonly runTimeoutMs: number;
  private readonly commandRetentionMs: number;
  private readonly eventSeqs = new Map<string, number>();
  /** command_id -> ack frame (replay surface). */
  private readonly ackedCommands = new Map<string, GatewayFrame>();
  /** command_id -> payload fingerprint of the accepted/rejected command. */
  private readonly commandFingerprints = new Map<string, string>();
  /** command_id -> lease context for an accepted, already-executing run. */
  private readonly executedLeases = new Set<string>();
  /** command_id -> last-seen timestamp (drives retention pruning). */
  private readonly commandSeenAt = new Map<string, number>();
  private readonly activeRuns = new Set<string>();
  /** run_id -> cancel reason recorded from a run.cancel command (IND-04). */
  private readonly cancelReasons = new Map<string, string>();
  /**
   * message_id -> the delivered A2A message (B-13 minimal: the node's
   * inbox record). Pruned with the command retention window.
   */
  private readonly deliveredMessages = new Map<string, A2AMessage>();
  /** message_id -> the command that delivered it (retention pruning). */
  private readonly messageCommandIds = new Map<string, string>();
  /**
   * H-01 / B4: withdrawal tombstones and lease generations.
   * - withdrawnRuns: a run cancelled before it became active (e.g. the
   *   control plane withdrew the lease before the node saw it); a late
   *   lease for that run must never start the driver.
   * - latestLeaseByRun: the last accepted lease generation per run; a
   *   new command carrying the same lease_id again (stale replay) is
   *   rejected instead of being executed a second time.
   */
  private readonly withdrawnRuns = new Set<string>();
  private readonly latestLeaseByRun = new Map<string, string>();
  /** run_id -> abort handle while waiting for an execution permit. */
  private readonly pendingPermits = new Map<string, AbortController>();
  private readonly now: () => number;
  private readonly requireExecutionPermit: boolean;
  private readonly executionPermit: ExecutionPermitVerifier | null;

  constructor(
    driver: RunDriver,
    callbacks: BridgeCallbacks,
    runTimeoutMs = 240_000,
    commandRetentionMs = COMMAND_RETENTION_MS,
    options: BridgeSessionOptions = {},
  ) {
    this.driver = driver;
    this.callbacks = callbacks;
    this.runTimeoutMs = runTimeoutMs;
    this.commandRetentionMs = commandRetentionMs;
    this.now = options.now ?? (() => Date.now());
    this.requireExecutionPermit = options.requireExecutionPermit ?? false;
    this.executionPermit = options.executionPermit ?? null;
  }

  get activeRunIds(): string[] {
    return [...this.activeRuns];
  }

  /**
   * Transport-notified disconnect: abort every pending execution-permit
   * wait so its slot is released and the driver is never invoked. A later
   * permit answer (or replay of the same command) stays inert.
   */
  handleDisconnect(): void {
    for (const abort of this.pendingPermits.values()) {
      abort.abort();
    }
  }

  /**
   * Record a command id as seen (refreshing its retention timestamp),
   * then lazily prune expired entries across the dedup caches
   * (IND-03 round 2: retention, not a fixed count, is the idempotency
   * window).
   */
  private rememberCommand(commandId: string): void {
    const now = Date.now();
    this.commandSeenAt.set(commandId, now);
    for (const [id, at] of this.commandSeenAt) {
      if (now - at > this.commandRetentionMs) this.forgetCommand(id);
    }
    if (this.commandSeenAt.size > COMMAND_CACHE_LIMIT) {
      const oldest = this.commandSeenAt.keys().next().value;
      if (oldest !== undefined) this.forgetCommand(oldest);
    }
  }

  private forgetCommand(commandId: string): void {
    this.commandSeenAt.delete(commandId);
    this.ackedCommands.delete(commandId);
    this.commandFingerprints.delete(commandId);
    this.executedLeases.delete(commandId);
    // The inbox record for this command's message leaves the dedup
    // window with it (minimal inbox; full TTL semantics is B-13 proper).
    for (const [messageId, messageIdCommandId] of this.messageCommandIds) {
      if (messageIdCommandId === commandId) {
        this.deliveredMessages.delete(messageId);
        this.messageCommandIds.delete(messageId);
      }
    }
  }

  private reportProtocolError(message: string): void {
    this.callbacks.onProtocolError?.(message);
  }

  /**
   * Apply the worker-lease guard (contract 7.3): run.lease is the only
   * start entry, and a worker lease without an authorization id is
   * rejected before any process starts. Returns the ack frame when
   * rejected, null when the lease is accepted. A lease without a
   * non-empty command_id cannot be acked and is refused (IND-02).
   */
  checkLease(lease: GatewayFrame): GatewayFrame | null {
    if (lease.type !== "run.lease") return null;
    const commandId = commandIdOf(lease);
    if (commandId === null) {
      this.reportProtocolError("run.lease without command_id: refused (GatewayCommandAck requires a non-empty command_id)");
      return null;
    }
    const payload = lease.payload as unknown as RunLeasePayload;
    if (typeof payload.lease_id !== "string" || payload.lease_id.length === 0) {
      return this.ackCommand(commandId, "rejected", "invalid_payload");
    }
    if (payload.kind !== "worker") return null;
    if (!payload.authorization_id) {
      return this.ackCommand(commandId, "rejected", "missing_authorization");
    }
    // H-01 / B4: a worker must carry a valid, unexpired lease deadline.
    const expiresAtMs = parseLeaseExpiry(payload.lease_expires_at);
    if (expiresAtMs === null) {
      return this.ackCommand(commandId, "rejected", "invalid_lease_expiry");
    }
    if (this.now() >= expiresAtMs) {
      return this.ackCommand(commandId, "rejected", "lease_expired");
    }
    // A withdrawn run never executes, even if the lease arrives later.
    if (typeof payload.run_id === "string" && this.withdrawnRuns.has(payload.run_id)) {
      return this.ackCommand(commandId, "rejected", "lease_withdrawn");
    }
    // Lease generation guard: the same lease_id must never start twice
    // (a new command id replaying an already-used lease generation).
    // While the run is still active, handleLease's active-run guard owns
    // the rejection (run_already_active); only after terminal does a
    // repeated lease generation become a stale_lease refusal.
    const seenLease = this.latestLeaseByRun.get(payload.run_id);
    if (
      seenLease !== undefined &&
      seenLease === payload.lease_id &&
      !this.activeRuns.has(payload.run_id)
    ) {
      return this.ackCommand(commandId, "rejected", "stale_lease");
    }
    return null;
  }

  /**
   * Ack a server command exactly once; duplicates replay the ack.
   *
   * The command id is required: GatewayCommandAck's command_id is a
   * non-empty string, so the bridge refuses commands without one at
   * every entry point rather than ever emitting an illegal ack
   * (IND-02 round 2).
   */
  ackCommand(
    commandId: string,
    status: "ok" | "rejected",
    errorCode?: string,
  ): GatewayFrame {
    const cached = this.ackedCommands.get(commandId);
    if (cached !== undefined) return cached;
    const frame = this.newAckFrame(commandId, status, errorCode);
    this.ackedCommands.set(commandId, frame);
    this.rememberCommand(commandId);
    return frame;
  }

  /**
   * Build an uncached rejected ack. Used when a duplicate command id
   * arrives with a different payload: the conflict verdict must not be
   * masked by the ack cached for the original command.
   */
  private conflictAck(commandId: string): GatewayFrame {
    return this.newAckFrame(commandId, "rejected", "idempotency_conflict");
  }

  private newAckFrame(
    commandId: string,
    status: "ok" | "rejected",
    errorCode?: string,
  ): GatewayFrame {
    return {
      protocol_version: 1,
      message_id: nextMessageId(),
      type: "command.ack",
      command_id: commandId,
      correlation_id: null,
      payload: { command_id: commandId, status, error_code: errorCode ?? null },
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
    commandId: string,
    payloadFingerprint: string,
  ): "idempotency_conflict" | null {
    const previous = this.commandFingerprints.get(commandId);
    if (previous === undefined) {
      this.commandFingerprints.set(commandId, payloadFingerprint);
      this.rememberCommand(commandId);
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
    const commandId = commandIdOf(lease);
    // Command-id guard (IND-02): B-19 commands carry a command_id and
    // GatewayCommandAck requires a non-empty string command_id — a
    // lease whose command_id is missing or empty can neither be acked
    // nor executed, so it is refused with a recorded protocol error
    // and no command.ack frame at all.
    if (commandId === null) {
      this.reportProtocolError("run.lease without command_id: refused (GatewayCommandAck requires a non-empty command_id)");
      return;
    }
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

    if (this.executedLeases.has(commandId)) {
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
    const isWorker = payload.kind === "worker";
    if (isWorker && this.requireExecutionPermit && this.executionPermit === null) {
      // H-01 / B4: no handshake-defined permit mechanism is wired, so an
      // unpermitted real worker is not released to the driver.
      this.callbacks.sendFrame(
        this.ackCommand(commandId, "rejected", "execution_permit_unavailable"),
      );
      return;
    }
    this.callbacks.sendFrame(this.ackCommand(commandId, "ok"));
    this.executedLeases.add(commandId);
    this.rememberCommand(commandId);
    if (isWorker && this.requireExecutionPermit) {
      await this.runWithExecutionPermit(
        this.executionPermit as ExecutionPermitVerifier,
        payload,
        runSpec,
      );
      return;
    }
    this.latestLeaseByRun.set(payload.run_id, payload.lease_id);
    await this.startRun(payload.run_id, payload.lease_id, runSpec);
  }

  /**
   * H-01 / B4: hold the run slot while waiting for the execution permit.
   * Cancel, disconnect/timeout or lease expiry releases the slot without
   * ever sending run.started or invoking the driver; a permit that
   * arrives late (after cancel/expiry) is ignored.
   */
  private async runWithExecutionPermit(
    verifier: ExecutionPermitVerifier,
    payload: RunLeasePayload,
    runSpec: DshRunSpec,
  ): Promise<void> {
    const expiresAtMs = parseLeaseExpiry(payload.lease_expires_at);
    if (expiresAtMs === null) return;
    this.activeRuns.add(payload.run_id);
    const abort = new AbortController();
    this.pendingPermits.set(payload.run_id, abort);
    let started = false;
    try {
      const granted = await this.waitForExecutionPermit(verifier, {
        runId: payload.run_id,
        leaseId: payload.lease_id,
        expiresAtMs,
        signal: abort.signal,
      });
      if (!granted || abort.signal.aborted || this.now() >= expiresAtMs) {
        return;
      }
      if (this.withdrawnRuns.has(payload.run_id)) return;
      this.latestLeaseByRun.set(payload.run_id, payload.lease_id);
      started = true;
      await this.startRun(payload.run_id, payload.lease_id, runSpec);
    } finally {
      this.pendingPermits.delete(payload.run_id);
      if (!started) this.activeRuns.delete(payload.run_id);
    }
  }

  private waitForExecutionPermit(
    verifier: ExecutionPermitVerifier,
    context: ExecutionPermitContext,
  ): Promise<boolean> {
    return new Promise<boolean>((resolve) => {
      let settled = false;
      let timer: ReturnType<typeof setTimeout> | undefined;
      const onAbort = () => finish(false);
      const finish = (value: boolean) => {
        if (settled) return;
        settled = true;
        if (timer !== undefined) clearTimeout(timer);
        context.signal.removeEventListener("abort", onAbort);
        resolve(value);
      };
      const remaining = Math.max(0, context.expiresAtMs - this.now());
      timer = setTimeout(() => finish(false), remaining);
      if (context.signal.aborted) {
        finish(false);
        return;
      }
      context.signal.addEventListener("abort", onAbort, { once: true });
      verifier.waitForPermit(context).then(
        (granted) => finish(granted === true && this.now() < context.expiresAtMs),
        () => finish(false),
      );
    });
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
    const commandId = commandIdOf(cancel);
    // Command-id guard (IND-02): same rule as handleLease — a command
    // whose command_id is missing or empty can neither be acked nor
    // executed.
    if (commandId === null) {
      this.reportProtocolError("run.cancel without command_id: refused (GatewayCommandAck requires a non-empty command_id)");
      return;
    }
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
    if (this.ackedCommands.has(commandId)) {
      this.callbacks.sendFrame(this.ackCommand(commandId, "ok"));
      return;
    }
    const runId = payload.run_id;
    if (runId === undefined || !this.activeRuns.has(runId)) {
      // H-01 / B4: a cancel that overtakes its lease is still a
      // withdrawal — remember it so a late lease never starts the driver.
      if (typeof runId === "string" && runId.length > 0) {
        this.withdrawnRuns.add(runId);
      }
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
    // While waiting for an execution permit the driver has not started:
    // abort the wait (and withdraw the run) instead of cancelling a
    // process that does not exist.
    const pendingPermit = this.pendingPermits.get(runId);
    if (pendingPermit !== undefined) {
      this.withdrawnRuns.add(runId);
      pendingPermit.abort();
      return;
    }
    await this.driver.cancel();
  }

  /**
   * Handle a server-originated message.deliver (B-13 minimal): record
   * the A2A message into the node's inbox and ack ok. Duplicate
   * command ids replay the ack via ackCommand without re-recording;
   * a malformed payload is rejected with invalid_payload. Full inbox
   * semantics (TTL, offline replay, subscription matching) are the
   * formal B-13 scope (W11–19).
   */
  handleMessageDeliver(frame: GatewayFrame): void {
    const commandId = commandIdOf(frame);
    if (commandId === null) {
      this.reportProtocolError("message.deliver without command_id: refused (GatewayCommandAck requires a non-empty command_id)");
      return;
    }
    const payload = frame.payload as unknown as Partial<MessageDeliverPayload>;
    const message = payload?.message;
    if (
      typeof message !== "object" ||
      message === null ||
      typeof message.message_id !== "string" ||
      message.message_id.length === 0 ||
      typeof message.to !== "object" ||
      typeof message.to?.id !== "string"
    ) {
      this.callbacks.sendFrame(this.ackCommand(commandId, "rejected", "invalid_payload"));
      return;
    }
    const fingerprint = JSON.stringify(message);
    const conflict = this.commandGuard(commandId, fingerprint);
    if (conflict !== null) {
      this.callbacks.sendFrame(this.conflictAck(commandId));
      return;
    }
    if (this.ackedCommands.has(commandId)) {
      // Same command replayed: the ack replays, no second record.
      this.callbacks.sendFrame(this.ackCommand(commandId, "ok"));
      return;
    }
    this.deliveredMessages.set(message.message_id, message as A2AMessage);
    this.messageCommandIds.set(message.message_id, commandId);
    this.callbacks.sendFrame(this.ackCommand(commandId, "ok"));
  }

  /** Delivered A2A messages recorded in this session (test surface). */
  get deliveredMessageIds(): string[] {
    return [...this.deliveredMessages.keys()];
  }

  /**
   * Dispatch a server-originated command frame. Unknown command types
   * are rejected with their ack rather than silently dropped; commands
   * whose command_id is missing or empty are refused without an ack
   * (IND-02: GatewayCommandAck cannot express them).
   */
  async handleCommand(frame: GatewayFrame): Promise<void> {
    switch (frame.type) {
      case "run.lease":
        await this.handleLease(frame);
        return;
      case "run.cancel":
        await this.handleCancel(frame);
        return;
      case "message.deliver":
        this.handleMessageDeliver(frame);
        return;
      default: {
        const commandId = commandIdOf(frame);
        if (commandId === null) {
          this.reportProtocolError(`${frame.type} without command_id: refused (GatewayCommandAck requires a non-empty command_id)`);
          return;
        }
        this.callbacks.sendFrame(
          this.ackCommand(commandId, "rejected", "unsupported_command"),
        );
      }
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
