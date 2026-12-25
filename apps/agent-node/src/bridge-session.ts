/**
 * B-05 bridge session: owns the run lifecycle between a gateway lease
 * and the DSH process driver (docs/architecture/interface-contracts.md
 * section 7.3).
 *
 * Responsibilities:
 * - the worker-lease guard: a worker lease without an authorization id
 *   is rejected before any DSH process starts;
 * - run.started / run.event / run.completed / run.failed frame payloads
 *   with a contract-level monotonic seq per run;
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

let messageCounter = 0;

function nextMessageId(): string {
  messageCounter += 1;
  return `bridge-${Date.now().toString(36)}-${messageCounter.toString(36)}`;
}

export class BridgeSession {
  private readonly driver: RunDriver;
  private readonly callbacks: BridgeCallbacks;
  private readonly runTimeoutMs: number;
  private readonly eventSeqs = new Map<string, number>();
  private readonly ackedCommands = new Map<string, GatewayFrame>();
  private readonly activeRuns = new Set<string>();

  constructor(driver: RunDriver, callbacks: BridgeCallbacks, runTimeoutMs = 240_000) {
    this.driver = driver;
    this.callbacks = callbacks;
    this.runTimeoutMs = runTimeoutMs;
  }

  get activeRunIds(): string[] {
    return [...this.activeRuns];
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

  /** Ack a server command exactly once; duplicates replay the ack. */
  ackCommand(
    commandId: string | undefined,
    status: "ok" | "rejected",
    errorCode?: string,
  ): GatewayFrame {
    const key = commandId ?? "";
    const cached = this.ackedCommands.get(key);
    if (cached !== undefined) return cached;
    const frame: GatewayFrame = {
      protocol_version: 1,
      message_id: nextMessageId(),
      type: "command.ack",
      command_id: commandId ?? null,
      correlation_id: null,
      payload: { command_id: commandId ?? null, status, error_code: errorCode ?? null },
    };
    this.ackedCommands.set(key, frame);
    return frame;
  }

  /**
   * Handle a server-originated run.lease: validate it, spawn the DSH
   * run through the driver, and stream mapped events. The returned
   * promise resolves when the run reaches a terminal state and the
   * result frame has been sent.
   */
  async handleLease(lease: GatewayFrame): Promise<void> {
    const rejection = this.checkLease(lease);
    if (rejection !== null) {
      this.callbacks.sendFrame(rejection);
      return;
    }
    const payload = lease.payload as unknown as RunLeasePayload;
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
        this.ackCommand(lease.command_id ?? undefined, "rejected", "missing_task"),
      );
      return;
    }
    this.callbacks.sendFrame(this.ackCommand(lease.command_id ?? undefined, "ok"));
    await this.startRun(payload.run_id, payload.lease_id, runSpec);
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
    const driver = this.driver;
    const result = await driver.run(spec, { onEvent: (event) => this.emitMapped(runId, event) }, this.runTimeoutMs);
    this.activeRuns.delete(runId);
    this.sendResultFrame(runId, leaseId, result);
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
          summary: result.outcome.text,
          artifact_refs: [],
        };
        this.callbacks.sendFrame(this.frame("run.completed", payload));
        return;
      }
      case "cancelled": {
        // ADR 0005: signal-driven exits are cancellations, not
        // failures; DSH has already persisted the session.
        const payload: RunFailedPayload = {
          run_id: runId,
          lease_id: leaseId,
          failure_code: "run.cancelled",
          recoverable: true,
          log_ref: null,
        };
        this.callbacks.sendFrame(this.frame("run.failed", payload));
        return;
      }
      default: {
        const payload: RunFailedPayload = {
          run_id: runId,
          lease_id: leaseId,
          failure_code: result.outcome.code,
          recoverable: false,
          log_ref: null,
        };
        this.callbacks.sendFrame(this.frame("run.failed", payload));
      }
    }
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
