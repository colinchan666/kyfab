/**
 * The D-13 bridge process protocol: a thin stdio JSON-RPC lifecycle
 * surface so the desktop shell can start/stop the bridge and observe
 * health without hosting it in the renderer (no Node in the renderer
 * process; the bridge runs as this separate process).
 *
 * Protocol (one JSON request per stdin line, one JSON response per
 * stdout line; stdout carries nothing else so D-13 can parse):
 *
 * - {"method":"start","params":{"gateway_url":"ws://...","registration_token":"..."}}
 *   -> {"ok":true,"result":{"started":true}}
 *   Reuses the persisted credential when params include node_credential
 *   + runtime_id; passes registration_token only for first bootstrap.
 * - {"method":"stop"}  -> {"ok":true,"result":{"stopped":true}}
 * - {"method":"health"} -> {"ok":true,"result":{"status":"connected"}}
 * - unknown method -> {"ok":false,"error":{"code":"unknown_method"}}
 *
 * Notifications (no id, {"notification": ...}): "status", "log",
 * "protocol_error", and "credential_issued" — the desktop persists the
 * credential itself; the bridge never writes credential files.
 */

import { homedir } from "node:os";
import { join } from "node:path";

import { DshProcessDriver } from "./dsh-driver.ts";
import { BridgeSession } from "./bridge-session.ts";
import { FileExecutionJournal, type ExecutionJournal } from "./execution-journal.ts";
import { GatewayTransport } from "./gateway-transport.ts";
import type { GatewayFrame } from "./bridge-session.ts";

interface StartParams {
  gateway_url?: string;
  registration_token?: string;
  node_credential?: string;
  runtime_id?: string;
}

export class ProcessProtocolError extends Error {
  readonly code: string;
  constructor(code: string, message: string) {
    super(message);
    this.code = code;
  }
}

export interface Emitter {
  emit(value: object): void;
}

/** Shared, testable bridge-process logic over injected streams. */

export class BridgeProcess {
  private transport: GatewayTransport | null = null;
  private lastStatus = "stopped";
  private readonly out: Emitter;

  constructor(out: Emitter) {
    this.out = out;
  }

  async handle(method: string, params: Record<string, unknown>): Promise<object> {
    switch (method) {
      case "start":
        return this.start(params as unknown as StartParams);
      case "stop":
        this.transport?.stop();
        this.transport = null;
        return { stopped: true };
      case "health":
        return { status: this.lastStatus };
      default:
        throw new ProcessProtocolError("unknown_method", `unknown method ${method}`);
    }
  }

  private async start(start: StartParams): Promise<object> {
    if (this.transport !== null) {
      return { started: false, reason: "already_started" };
    }
    if (typeof start.gateway_url !== "string" || !start.gateway_url) {
      return { started: false, reason: "missing_gateway_url" };
    }
    const driver = new DshProcessDriver();
    // H-01 rev 2: worker_start_v1 is negotiated on node.welcome (the
    // session starts unnegotiated and worker leases are refused until a
    // welcome echoes worker_start_v1: true). Execution intent and pending
    // confirmations are persisted; if the journal is unavailable the node
    // refuses to execute a granted worker lease.
    let journal: ExecutionJournal | null = null;
    try {
      const journalPath =
        process.env.KYFAB_AGENT_EXECUTION_JOURNAL ||
        join(homedir(), ".kyfab", "agent-node", "execution-journal.json");
      journal = new FileExecutionJournal(journalPath);
    } catch (error) {
      this.out.emit({
        notification: "protocol_error",
        message: `execution journal unavailable: ${String(error)}`,
      });
    }
    const session = new BridgeSession(
      driver,
      {
        sendFrame: (frame: GatewayFrame) => this.transport?.sendFrame(frame),
        onProtocolError: (message) =>
          this.out.emit({ notification: "protocol_error", message }),
      },
      240_000,
      undefined,
      { journal },
    );
    const transport = new GatewayTransport({
      url: start.gateway_url,
      registrationToken: start.registration_token,
      nodeCredential: start.node_credential,
      runtimeId: start.runtime_id,
      session,
      onCredentialIssued: (credential, runtimeId) =>
        this.out.emit({
          notification: "credential_issued",
          credential,
          runtime_id: runtimeId,
        }),
      onStatus: (status) => {
        this.lastStatus = status.kind;
        this.out.emit({ notification: "status", status });
      },
      log: (message) => this.out.emit({ notification: "log", message }),
    });
    this.transport = transport;
    await transport.start();
    return { started: true };
  }
}

/** Run the line-delimited JSON-RPC loop on the given streams. */

export async function runBridgeProcessLoop(
  stdin: NodeJS.ReadableStream,
  out: Emitter,
): Promise<void> {
  const process = new BridgeProcess(out);
  let buffer = "";
  // Requests are processed in line order: each dispatch awaits the
  // previous one so responses preserve request ordering.
  let queue: Promise<void> = Promise.resolve();
  return new Promise<void>((resolve) => {
    stdin.on("data", (chunk: Buffer) => {
      buffer += chunk.toString("utf8");
      let newline = buffer.indexOf("\n");
      while (newline !== -1) {
        const line = buffer.slice(0, newline).trim();
        buffer = buffer.slice(newline + 1);
        if (line) {
          const current = line;
          queue = queue.then(() => dispatch(current));
        }
        newline = buffer.indexOf("\n");
      }
    });
    stdin.on("end", () => {
      queue = queue.then(() => resolve());
    });
  });

  async function dispatch(line: string): Promise<void> {
    let request: { id?: string | number; method?: string; params?: Record<string, unknown> };
    try {
      request = JSON.parse(line);
    } catch {
      out.emit({ ok: false, error: { code: "invalid_json", message: "request is not JSON" } });
      return;
    }
    const method = request.method;
    if (typeof method !== "string") {
      out.emit({ ok: false, error: { code: "missing_method", message: "method required" } });
      return;
    }
    try {
      const result = await process.handle(method, request.params ?? {});
      out.emit({ id: request.id ?? null, ok: true, result });
    } catch (error) {
      const code = error instanceof ProcessProtocolError ? error.code : "internal_error";
      out.emit({ id: request.id ?? null, ok: false, error: { code, message: String(error) } });
    }
  }
}

/** The CLI entry: wire process stdio to the loop. */

export function main(): void {
  const out: Emitter = {
    emit: (value) => {
      process.stdout.write(`${JSON.stringify(value)}\n`);
    },
  };
  void runBridgeProcessLoop(process.stdin, out);
}
