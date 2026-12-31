/**
 * Gateway transport for the B-05 Agent Node bridge: the authenticated
 * outbound WebSocket to the control-plane gateway (B-04).
 *
 * Responsibilities (per docs/architecture/interface-contracts.md §7
 * and the B-19 contract):
 * - node.hello handshake with a runtime registration token (first
 *   run) or the persisted node credential (reconnects); the welcome's
 *   pacing (heartbeat interval, lease TTL) drives the loop;
 * - heartbeat at the paced interval;
 * - inbound server commands (run.lease / run.cancel / ...) forwarded
 *   to the BridgeSession; the session's outbound frames (acks, run.*)
 *   are written to the socket;
 * - exponential-backoff reconnect with the dedup-safe resume the
 *   contract's reconnect semantics describe: reconnect redeclares
 *   active runs on hello, replays unacked run events, and replays
 *   commands idempotently — the server-side dedup window (24h /
 *   4096 commands) makes retries safe.
 *
 * Node.js >= 22 built-in WebSocket; no extra dependency.
 */

import type { GatewayFrame } from "./bridge-session.ts";

/** Backoff schedule base, seconds. */
const RECONNECT_BACKOFF_BASE_MS = 1_000;

/** Backoff cap, seconds. */
const RECONNECT_BACKOFF_MAX_MS = 30_000;

export interface GatewayTransportOptions {
  url: string;
  /** One-time registration token; used only when no credential is stored. */
  registrationToken?: string | undefined;
  /** Persisted node credential + runtime id from a prior registration. */
  nodeCredential?: string | undefined;
  runtimeId?: string | undefined;
  session: BridgeSessionLike;
  /** Called with the welcome payload's issued credential to persist. */
  onCredentialIssued?: (credential: string, runtimeId: string) => void;
  /** Status hook for D-13 (lifecycle/health display). */
  onStatus?: (status: GatewayTransportStatus) => void;
  /** Protocol logging surface; defaults to no-op. */
  log?: (message: string) => void;
}

/**
 * The transport needs only these two members of BridgeSession; typed
 * as an interface so tests can substitute a lightweight fake.
 */
export interface BridgeSessionLike {
  handleCommand(frame: GatewayFrame): Promise<void>;
  activeRunIds: string[];
  /** Optional disconnect hook (H-01 / B4): release pending permit waits. */
  handleDisconnect?(): void;
  /** H-01 rev 2: apply welcome negotiation + local runtime id. */
  configureConnection?(info: { runtimeId: string; workerStartV1: boolean }): void;
  /** H-01 rev 2: re-send persisted actual-start confirmations. */
  replayPendingConfirmations?(): void;
}

export type GatewayTransportStatus =
  | { kind: "connecting" }
  | { kind: "connected"; runtimeId: string }
  | { kind: "disconnected"; attempts: number };

export interface WelcomePayload {
  runtime_id?: string;
  heartbeat_interval_seconds?: number;
  lease_ttl_seconds?: number;
  node_credential?: string;
  worker_start_v1?: boolean;
}

export class GatewayTransport {
  private readonly options: GatewayTransportOptions;
  private socket: WebSocket | null = null;
  private heartbeatTimer: ReturnType<typeof setInterval> | null = null;
  private reconnectAttempts = 0;
  private stopped = false;
  private heartbeatIntervalSeconds = 30;
  private runtimeId: string | null = null;
  /** Credential issued on registration; reused for reconnects. */
  private nodeCredential: string | null = null;

  constructor(options: GatewayTransportOptions) {
    this.options = options;
    this.runtimeId = options.runtimeId ?? null;
    this.nodeCredential = options.nodeCredential ?? null;
  }

  /** Connect and run until stop() or an unrecoverable failure. */

  async start(): Promise<void> {
    this.stopped = false;
    await this.connect();
  }

  /** Stop the transport: close the socket and cancel timers. */

  stop(): void {
    this.stopped = true;
    this.clearHeartbeat();
    this.options.session.handleDisconnect?.();
    this.socket?.close(1000, "bridge stopped");
    this.socket = null;
    this.options.onStatus?.({ kind: "disconnected", attempts: this.reconnectAttempts });
  }

  /**
   * Hard teardown for tests and process exit: stop() plus a forced
   * socket termination so no socket handle keeps the event loop alive.
   */

  dispose(): void {
    const socket = this.socket as unknown as
      | { close?: (code?: number, reason?: string) => void; terminate?: () => void }
      | null;
    this.stopped = true;
    this.clearHeartbeat();
    socket?.close?.(1000, "bridge disposed");
    socket?.terminate?.();
    this.socket = null;
  }

  private async connect(): Promise<void> {
    while (!this.stopped) {
      this.options.onStatus?.({ kind: "connecting" });
      try {
        await this.openSocket();
        this.reconnectAttempts = 0;
        this.options.onStatus?.({ kind: "connected", runtimeId: this.runtimeId ?? "" });
        return; // the socket loop takes over
      } catch (error) {
        if (this.stopped) return;
        this.reconnectAttempts += 1;
        this.options.onStatus?.({ kind: "disconnected", attempts: this.reconnectAttempts });
        const backoff = Math.min(
          RECONNECT_BACKOFF_BASE_MS * 2 ** (this.reconnectAttempts - 1),
          RECONNECT_BACKOFF_MAX_MS,
        );
        this.options.log?.(
          `gateway connect failed (${String(error)}); retrying in ${backoff}ms (attempt ${this.reconnectAttempts})`,
        );
        await delay(backoff);
      }
    }
  }

  private openSocket(): Promise<void> {
    return new Promise<void>((resolve, reject) => {
      const socket = new WebSocket(this.options.url);
      this.socket = socket;
      socket.addEventListener("open", () => {
        void this.sendHello(socket);
      });
      socket.addEventListener("message", (event) => {
        // REV-19: a handler crash must not become an unhandled
        // rejection (process-fatal in Node 22) — log and keep the
        // loop alive; the gateway re-reconciles on the next frame.
        this.handleMessage(event.data as string).catch((error) => {
          this.options.log?.(`gateway frame handler error: ${String(error)}`);
        });
      });
      socket.addEventListener("error", () => {
        reject(new Error("gateway socket error"));
      });
      socket.addEventListener("close", () => {
        this.clearHeartbeat();
        this.options.session.handleDisconnect?.();
        if (this.stopped) return;
        // REV-01: if the welcome never arrived, connect()'s catch owns
        // the retry (its backoff ladder is already running); only
        // welcome-then-close reconnects here, paced with the same
        // ladder + jitter so a crashing server is not hammered and a
        // fleet reconnecting after a restart spreads out.
        if (this.welcomeResolve !== null) return;
        this.reconnectAttempts += 1;
        const backoff = Math.min(
          RECONNECT_BACKOFF_BASE_MS * 2 ** (this.reconnectAttempts - 1),
          RECONNECT_BACKOFF_MAX_MS,
        );
        const jitter = Math.floor(Math.random() * Math.min(backoff, 1_000));
        this.options.log?.(
          `gateway closed; reconnecting in ${backoff + jitter}ms (attempt ${this.reconnectAttempts})`,
        );
        setTimeout(() => {
          if (!this.stopped) void this.connect();
        }, backoff + jitter);
      });
      // Resolve when the welcome arrives (handleMessage sets it up).
      this.welcomeResolve = resolve;
    });
  }

  private welcomeResolve: (() => void) | null = null;

  private async sendHello(socket: WebSocket): Promise<void> {
    const payload: Record<string, unknown> = {
      node_name: nodeLabel(),
      dsh_version: DSH_VERSION,
      os: process.platform,
      architecture: process.arch,
      capabilities: ["shell", "git", "file", "worker_start_v1"],
      max_concurrent_runs: 1, // the local bridge drives one DSH run at a time
      active_run_ids: this.options.session.activeRunIds,
    };
    if (this.nodeCredential && this.runtimeId) {
      payload.node_credential = this.nodeCredential;
      payload.runtime_id = this.runtimeId;
    } else if (this.options.registrationToken) {
      payload.registration_token = this.options.registrationToken;
    }
    socket.send(
      JSON.stringify({
        protocol_version: 1,
        message_id: nextMessageId(),
        type: "node.hello",
        command_id: null,
        correlation_id: null,
        payload,
      }),
    );
  }

  private async handleMessage(raw: string): Promise<void> {
    let frame: GatewayFrame;
    try {
      frame = JSON.parse(raw) as GatewayFrame;
    } catch {
      this.options.log?.("gateway sent a non-JSON frame; ignored");
      return;
    }
    switch (frame.type) {
      case "node.welcome": {
        const payload = frame.payload as unknown as WelcomePayload;
        if (typeof payload.heartbeat_interval_seconds === "number") {
          this.heartbeatIntervalSeconds = payload.heartbeat_interval_seconds;
        }
        if (typeof payload.runtime_id === "string") {
          this.runtimeId = payload.runtime_id;
        }
        if (typeof payload.node_credential === "string") {
          // Persist in-memory for reconnects and hand off to the host
          // (D-13 owns durable storage).
          this.nodeCredential = payload.node_credential;
          this.options.onCredentialIssued?.(payload.node_credential, this.runtimeId ?? "");
        }
        // H-01 rev 2: every connection renegotiates worker_start_v1; the
        // server echoes it only when both sides declared it. Pending
        // actual-start confirmations are re-reported after (re)connect.
        this.options.session.configureConnection?.({
          runtimeId: this.runtimeId ?? "",
          workerStartV1: payload.worker_start_v1 === true,
        });
        this.options.session.replayPendingConfirmations?.();
        this.startHeartbeat();
        this.welcomeResolve?.();
        this.welcomeResolve = null;
        return;
      }
      case "command.ack":
      case "node.heartbeat":
        // Server-originated frames the node does not need to act on:
        // the node's own acks and run.* frames flow out via sendFrame.
        return;
      case "run.lease":
      case "run.start_granted":
      case "run.start_denied":
      case "run.cancel":
      case "tool_approval.decision":
      case "message.deliver": {
        await this.options.session.handleCommand(frame);
        // Any frames the session produced were sent by our sendFrame
        // callback (wired in the BridgeCallbacks of the session owner).
        return;
      }
      default:
        this.options.log?.(`gateway sent an unknown frame type ${String(frame.type)}; ignored`);
    }
  }

  /** Send a bridge-produced frame (acks, run.*) to the gateway. */

  sendFrame(frame: GatewayFrame): void {
    if (this.socket && this.socket.readyState === WebSocket.OPEN) {
      this.socket.send(JSON.stringify(frame));
    } else {
      this.options.log?.("frame dropped: gateway socket is not open");
    }
  }

  private startHeartbeat(): void {
    this.clearHeartbeat();
    this.heartbeatTimer = setInterval(() => {
      this.sendFrame({
        protocol_version: 1,
        message_id: nextMessageId(),
        type: "node.heartbeat",
        command_id: null,
        correlation_id: null,
        payload: {
          runtime_id: this.runtimeId ?? "",
          active_run_ids: this.options.session.activeRunIds,
          load: 0,
        },
      });
    }, this.heartbeatIntervalSeconds * 1_000);
  }

  private clearHeartbeat(): void {
    if (this.heartbeatTimer !== null) {
      clearInterval(this.heartbeatTimer);
      this.heartbeatTimer = null;
    }
  }
}

/** The pinned DSH baseline (ADR 0001). */
const DSH_VERSION = "0.3.0-rc.4";

function nodeLabel(): string {
  return `local-bridge (${process.platform}/${process.arch})`;
}

let messageCounter = 0;

function nextMessageId(): string {
  messageCounter += 1;
  return `node-${Date.now().toString(36)}-${messageCounter.toString(36)}`;
}

function delay(ms: number): Promise<void> {
  return new Promise((resolve) => {
    setTimeout(resolve, ms);
  });
}
