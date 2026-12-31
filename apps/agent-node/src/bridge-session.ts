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
import type { ExecutionJournal } from "./execution-journal.ts";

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

/** H-01 rev 2 handshake constants (A/X-01 revision 2). */
export const WORKER_START_V1 = "worker_start_v1";

const START_REQUEST_RETRY_INTERVAL_MS = 1_000;
const START_REQUEST_MAX_RETRIES = 3; // initial send + at most 3 resends
const START_DENY_REASONS = new Set([
  "authorization_invalid",
  "lease_invalid",
  "run_not_startable",
  "dependency_unavailable",
  "request_conflict",
]);

export interface BridgeSessionOptions {
  /** Injectable clock (epoch ms); defaults to Date.now. */
  now?: () => number;
  /** Result of the per-connection worker_start_v1 negotiation. */
  workerStartNegotiated?: boolean;
  /** Local runtime id learned from node.welcome (validates grant runtime_id). */
  runtimeId?: string;
  /** Durable execution-intent / confirmation journal (required for workers). */
  journal?: ExecutionJournal | null;
  /** Retry cadence for run.start_requested (default 1000ms). */
  startRequestRetryIntervalMs?: number;
  /** Maximum resends after the initial run.start_requested (default 3). */
  maxStartRequestRetries?: number;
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

interface PendingPreparation {
  runId: string;
  leaseId: string;
  leaseCommandId: string;
  requestMessageId: string;
  expiresAtMs: number;
  runSpec: DshRunSpec;
  granted: boolean;
  settled: boolean;
  retryCount: number;
  timers: Set<ReturnType<typeof setTimeout>>;
  resolveDone: () => void;
  done: Promise<void>;
}

function hasExactKeys(obj: Record<string, unknown>, keys: string[]): boolean {
  const actual = Object.keys(obj);
  return actual.length === keys.length && keys.every((k) => Object.hasOwn(obj, k));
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
  /**
   * run_id -> pending worker preparation (H-01 rev 2). A preparation
   * exists from accepted run.lease until denied, cancelled, expired,
   * disconnected, or the granted run reaches terminal.
   */
  private readonly preparations = new Map<string, PendingPreparation>();
  private readonly now: () => number;
  private workerStartNegotiated: boolean;
  private runtimeId: string | null;
  private readonly journal: ExecutionJournal | null;
  private readonly requestRetryIntervalMs: number;
  private readonly maxStartRequestRetries: number;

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
    this.workerStartNegotiated = options.workerStartNegotiated ?? false;
    this.runtimeId = options.runtimeId ?? null;
    this.journal = options.journal ?? null;
    this.requestRetryIntervalMs =
      options.startRequestRetryIntervalMs ?? START_REQUEST_RETRY_INTERVAL_MS;
    this.maxStartRequestRetries =
      options.maxStartRequestRetries ?? START_REQUEST_MAX_RETRIES;
  }

  get activeRunIds(): string[] {
    return [...this.activeRuns];
  }

  /**
   * Apply the per-connection handshake result from node.welcome. Any
   * stale preparation from a previous connection is abandoned; the old
   * connection's grant would no longer correlate with a pending request.
   */
  configureConnection(info: { runtimeId: string; workerStartV1: boolean }): void {
    for (const prep of [...this.preparations.values()]) {
      if (!prep.granted) this.settlePreparation(prep);
    }
    this.runtimeId = info.runtimeId || null;
    this.workerStartNegotiated = info.workerStartV1;
  }

  /**
   * Transport-notified disconnect: abandon every pending preparation
   * (release its slot, stop retries, never invoke the driver). Runs whose
   * driver is already executing keep running; their pending confirmation
   * is replayed on the next welcome. A late grant becomes inert.
   */
  handleDisconnect(): void {
    for (const prep of [...this.preparations.values()]) {
      if (!prep.granted) this.settlePreparation(prep);
    }
    this.workerStartNegotiated = false;
  }

  /** Re-send persisted actual-start confirmations after a reconnect. */
  replayPendingConfirmations(): void {
    const journal = this.journal;
    if (journal === null) return;
    let pending;
    try {
      pending = journal.listPendingConfirmations();
    } catch (error) {
      this.reportProtocolError(`failed to read pending confirmations: ${String(error)}`);
      return;
    }
    for (const item of pending) {
      this.callbacks.sendFrame({
        protocol_version: 1,
        message_id: nextMessageId(),
        type: "run.started",
        command_id: null,
        correlation_id: item.permitId,
        payload: { run_id: item.runId, lease_id: item.leaseId },
      });
      try {
        journal.markConfirmationSent(item.runId, item.leaseId);
      } catch (error) {
        this.reportProtocolError(`failed to clear pending confirmation: ${String(error)}`);
      }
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
    // H-01 rev 2: never fall back to "lease means execute". A worker lease
    // is only accepted on a connection that negotiated worker_start_v1.
    if (!this.workerStartNegotiated) {
      return this.ackCommand(commandId, "rejected", "worker_start_unsupported");
    }
    if (!payload.authorization_id) {
      return this.ackCommand(commandId, "rejected", "missing_authorization");
    }
    if (typeof payload.task_id !== "string" || payload.task_id.length === 0) {
      return this.ackCommand(commandId, "rejected", "invalid_payload");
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
    this.callbacks.sendFrame(this.ackCommand(commandId, "ok"));
    this.executedLeases.add(commandId);
    this.rememberCommand(commandId);
    this.latestLeaseByRun.set(payload.run_id, payload.lease_id);
    if (isWorker) {
      await this.prepareWorkerRun(payload, commandId, runSpec);
      return;
    }
    // Scheduler runs are unchanged by H-01: legacy direct start.
    await this.startRun(payload.run_id, payload.lease_id, runSpec);
  }

  /**
   * H-01 rev 2 worker Prepare phase: `command.ack(ok)` above only means
   * the preparation was accepted. The run holds its slot, sends
   * run.start_requested (retrying the same message_id every interval, up
   * to maxStartRequestRetries) and waits for run.start_granted or
   * run.start_denied. The driver is never started here.
   */
  private async prepareWorkerRun(
    payload: RunLeasePayload,
    leaseCommandId: string,
    runSpec: DshRunSpec,
  ): Promise<void> {
    const expiresAtMs = parseLeaseExpiry(payload.lease_expires_at);
    if (expiresAtMs === null) return;
    const runId = payload.run_id;
    let resolveDone: () => void = () => {};
    const done = new Promise<void>((resolve) => {
      resolveDone = resolve;
    });
    const prep: PendingPreparation = {
      runId,
      leaseId: payload.lease_id,
      leaseCommandId,
      requestMessageId: `req-${nextMessageId()}`,
      expiresAtMs,
      runSpec,
      granted: false,
      settled: false,
      retryCount: 0,
      timers: new Set(),
      resolveDone,
      done,
    };
    this.activeRuns.add(runId);
    this.preparations.set(runId, prep);

    const expiryTimer = setTimeout(() => {
      if (!prep.granted) this.settlePreparation(prep);
    }, Math.max(0, expiresAtMs - this.now()));
    prep.timers.add(expiryTimer);

    this.sendStartRequest(prep);
    this.scheduleStartRequestRetry(prep);
    await prep.done;
  }

  private sendStartRequest(prep: PendingPreparation): void {
    this.callbacks.sendFrame({
      protocol_version: 1,
      message_id: prep.requestMessageId,
      type: "run.start_requested",
      command_id: null,
      correlation_id: prep.leaseCommandId,
      payload: { run_id: prep.runId, lease_id: prep.leaseId },
    });
  }

  private scheduleStartRequestRetry(prep: PendingPreparation): void {
    if (prep.retryCount >= this.maxStartRequestRetries) return;
    const timer = setTimeout(() => {
      prep.timers.delete(timer);
      if (prep.settled || prep.granted) return;
      if (this.now() >= prep.expiresAtMs) {
        this.settlePreparation(prep);
        return;
      }
      prep.retryCount += 1;
      // Same request id on every retry: never extend the deadline.
      this.sendStartRequest(prep);
      this.scheduleStartRequestRetry(prep);
    }, this.requestRetryIntervalMs);
    prep.timers.add(timer);
  }

  private clearPreparationTimers(prep: PendingPreparation): void {
    for (const timer of prep.timers) clearTimeout(timer);
    prep.timers.clear();
  }

  /** End a preparation without executing; releases the slot and resolves handleLease. */
  private settlePreparation(prep: PendingPreparation): void {
    if (prep.settled) return;
    prep.settled = true;
    this.clearPreparationTimers(prep);
    if (this.preparations.get(prep.runId) === prep) {
      this.preparations.delete(prep.runId);
    }
    if (!prep.granted) {
      this.activeRuns.delete(prep.runId);
    }
    prep.resolveDone();
  }

  /**
   * H-01 rev 2 Grant: a server command frame carrying the sole permit for
   * this (run_id, lease_id). It is accepted only for the current pending
   * request on this connection with the exact run/lease/runtime and an
   * unexpired grant_expires_at equal to the original lease deadline.
   * ACK means received; the driver still starts only after local checks.
   */
  async handleStartGranted(frame: GatewayFrame): Promise<void> {
    const commandId = commandIdOf(frame);
    if (commandId === null) {
      this.reportProtocolError(
        "run.start_granted without command_id: refused (GatewayCommandAck requires a non-empty command_id)",
      );
      return;
    }
    const fingerprint = JSON.stringify([frame.type, frame.payload ?? null]);
    const conflict = this.commandGuard(commandId, fingerprint);
    if (conflict !== null) {
      this.callbacks.sendFrame(this.conflictAck(commandId));
      return;
    }
    if (this.ackedCommands.has(commandId)) {
      const cached = this.ackedCommands.get(commandId) as GatewayFrame;
      this.callbacks.sendFrame(cached);
      return;
    }
    const raw = frame.payload;
    if (
      typeof raw !== "object" ||
      raw === null ||
      !hasExactKeys(raw as Record<string, unknown>, [
        "run_id",
        "lease_id",
        "runtime_id",
        "grant_expires_at",
      ])
    ) {
      this.callbacks.sendFrame(this.ackCommand(commandId, "rejected", "invalid_payload"));
      return;
    }
    const payload = raw as Record<string, unknown>;
    const runId = payload.run_id;
    const leaseId = payload.lease_id;
    const prep = typeof runId === "string" ? this.preparations.get(runId) : undefined;
    if (prep === undefined || prep.granted) {
      this.callbacks.sendFrame(this.ackCommand(commandId, "rejected", "no_pending_request"));
      return;
    }
    if (typeof leaseId !== "string" || leaseId !== prep.leaseId) {
      this.callbacks.sendFrame(this.ackCommand(commandId, "rejected", "permit_mismatch"));
      return;
    }
    if (
      typeof frame.correlation_id !== "string" ||
      frame.correlation_id !== prep.requestMessageId
    ) {
      this.callbacks.sendFrame(this.ackCommand(commandId, "rejected", "permit_mismatch"));
      return;
    }
    if (
      typeof payload.runtime_id !== "string" ||
      this.runtimeId === null ||
      payload.runtime_id !== this.runtimeId
    ) {
      this.callbacks.sendFrame(this.ackCommand(commandId, "rejected", "permit_mismatch"));
      return;
    }
    const grantExpiresAtMs = parseLeaseExpiry(payload.grant_expires_at);
    if (grantExpiresAtMs === null) {
      this.callbacks.sendFrame(this.ackCommand(commandId, "rejected", "invalid_payload"));
      return;
    }
    // The permit cannot extend the original lease deadline.
    if (grantExpiresAtMs !== prep.expiresAtMs) {
      this.callbacks.sendFrame(this.ackCommand(commandId, "rejected", "permit_mismatch"));
      return;
    }
    const now = this.now();
    if (
      now >= prep.expiresAtMs ||
      now >= grantExpiresAtMs ||
      prep.settled ||
      this.withdrawnRuns.has(prep.runId)
    ) {
      this.callbacks.sendFrame(this.ackCommand(commandId, "rejected", "permit_expired"));
      this.settlePreparation(prep);
      return;
    }
    // Durable single-execution intent BEFORE invoking the driver. If the
    // journal is unavailable or already holds this lease, refuse.
    const journal = this.journal;
    if (journal === null) {
      this.callbacks.sendFrame(
        this.ackCommand(commandId, "rejected", "execution_journal_unavailable"),
      );
      this.settlePreparation(prep);
      return;
    }
    let claimed = false;
    try {
      claimed = journal.claimExecution(prep.runId, prep.leaseId, commandId);
    } catch (error) {
      this.reportProtocolError(`execution journal unavailable: ${String(error)}`);
      this.callbacks.sendFrame(
        this.ackCommand(commandId, "rejected", "execution_journal_unavailable"),
      );
      this.settlePreparation(prep);
      return;
    }
    if (!claimed) {
      this.callbacks.sendFrame(this.ackCommand(commandId, "rejected", "already_started"));
      this.settlePreparation(prep);
      return;
    }
    // Re-check after journal I/O: cancel/expiry may have raced in.
    if (
      prep.settled ||
      this.withdrawnRuns.has(prep.runId) ||
      this.now() >= prep.expiresAtMs
    ) {
      this.callbacks.sendFrame(this.ackCommand(commandId, "rejected", "permit_expired"));
      this.settlePreparation(prep);
      return;
    }
    this.callbacks.sendFrame(this.ackCommand(commandId, "ok"));
    prep.granted = true;
    this.clearPreparationTimers(prep);
    await this.startRun(prep.runId, prep.leaseId, prep.runSpec, {
      permitId: commandId,
      prep,
    });
  }

  /** H-01 rev 2: run.start_denied ends the preparation; no ack is sent. */
  handleStartDenied(frame: GatewayFrame): void {
    if (frame.command_id !== null && frame.command_id !== undefined) {
      this.reportProtocolError("run.start_denied carries no command_id");
      return;
    }
    const raw = frame.payload;
    if (
      typeof raw !== "object" ||
      raw === null ||
      !hasExactKeys(raw as Record<string, unknown>, ["run_id", "lease_id", "reason_code"])
    ) {
      this.reportProtocolError("run.start_denied has an invalid payload");
      return;
    }
    const payload = raw as Record<string, unknown>;
    const prep = typeof payload.run_id === "string" ? this.preparations.get(payload.run_id) : undefined;
    if (
      prep === undefined ||
      prep.granted ||
      payload.lease_id !== prep.leaseId ||
      frame.correlation_id !== prep.requestMessageId ||
      typeof payload.reason_code !== "string" ||
      !START_DENY_REASONS.has(payload.reason_code)
    ) {
      this.reportProtocolError("run.start_denied does not match a pending start request");
      return;
    }
    this.settlePreparation(prep);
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
    // A preparation waiting for its grant has no driver process: cancel
    // takes priority, withdraws the run and settles the preparation.
    const prep = this.preparations.get(runId);
    if (prep !== undefined && !prep.granted) {
      this.withdrawnRuns.add(runId);
      this.settlePreparation(prep);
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
      case "run.start_granted":
        await this.handleStartGranted(frame);
        return;
      case "run.start_denied":
        this.handleStartDenied(frame);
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

  /**
   * Start a run and drive it to a terminal result frame.
   *
   * H-01 rev 2: for a granted worker run (permitId given) `run.started`
   * is sent ONLY from the driver's explicit onStarted callback, with
   * correlation_id = permit id, after a pending-confirmation journal
   * record is persisted. The call entry, synthesized status events and
   * completion are never treated as the start signal. Scheduler runs
   * keep the legacy start behaviour.
   */
  async startRun(
    runId: string,
    leaseId: string,
    spec: DshRunSpec,
    options: { permitId?: string; prep?: PendingPreparation } = {},
  ): Promise<void> {
    const prep = options.prep;
    const permitId = options.permitId;
    const workerStart = permitId !== undefined;
    this.activeRuns.add(runId);
    let startedReported = !workerStart;
    const reportStarted = (): void => {
      if (startedReported) return;
      startedReported = true;
      this.onDriverStarted(runId, leaseId, permitId as string);
    };
    if (!workerStart) {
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
    }
    try {
      const result = await this.driver.run(
        spec,
        {
          onEvent: (event) => this.emitMapped(runId, event),
          ...(workerStart ? { onStarted: reportStarted } : {}),
        },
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
      if (prep !== undefined) {
        prep.settled = true;
        this.clearPreparationTimers(prep);
        if (this.preparations.get(prep.runId) === prep) {
          this.preparations.delete(prep.runId);
        }
        prep.resolveDone();
      }
    }
  }

  /**
   * Driver reported DSH actually started: persist the pending
   * confirmation, send run.started (correlation_id = permit id), clear
   * the pending record and emit the synthesized running status event.
   */
  private onDriverStarted(runId: string, leaseId: string, permitId: string): void {
    const journal = this.journal;
    if (journal !== null) {
      try {
        journal.recordConfirmationPending(runId, leaseId, permitId);
      } catch (error) {
        // The driver already started; still report the confirmation, the
        // failed journal write is surfaced as a protocol error.
        this.reportProtocolError(
          `failed to persist start confirmation before send: ${String(error)}`,
        );
      }
    }
    this.callbacks.sendFrame({
      protocol_version: 1,
      message_id: nextMessageId(),
      type: "run.started",
      command_id: null,
      correlation_id: permitId,
      payload: { run_id: runId, lease_id: leaseId },
    });
    if (journal !== null) {
      try {
        journal.markConfirmationSent(runId, leaseId);
      } catch (error) {
        this.reportProtocolError(
          `failed to clear sent start confirmation: ${String(error)}`,
        );
      }
    }
    this.emitMapped(runId, { type: "run_status", status: "running" });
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
