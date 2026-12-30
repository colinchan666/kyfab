/**
 * The stdio MCP protocol implementation (JSON-RPC subset the DSH agent
 * MCP client uses): initialize handshake, tools/list, tools/call.
 * Newline-delimited JSON on stdio. The handler is injected, keeping
 * this module pure and testable.
 */

import type { Readable, Writable } from "node:stream";

export interface JsonRpcRequest {
  jsonrpc?: string;
  id?: number | string | null;
  method?: string;
  params?: Record<string, unknown>;
}

export interface McpToolDef {
  name: string;
  description: string;
  inputSchema: object;
}

/** The dispatch surface the protocol layer calls into. */

export interface McpHandler {
  listTools(): McpToolDef[];
  callTool(name: string, arguments_: object): Promise<unknown>;
}

export class McpError extends Error {
  readonly code: number;
  constructor(code: number, message: string) {
    super(message);
    this.code = code;
  }
}

/** The newline-delimited JSON-RPC loop over stdio. */

export async function runLoop(
  stdin: Readable,
  stdout: Writable,
  handler: McpHandler,
): Promise<void> {
  const state = { initialized: false };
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
    let request: JsonRpcRequest;
    try {
      request = JSON.parse(line) as JsonRpcRequest;
    } catch {
      write(stdout, { jsonrpc: "2.0", id: null, error: { code: -32700, message: "parse error" } });
      return;
    }
    try {
      const result = await handle(request, state, handler);
      if (result !== NOTIFICATION) {
        write(stdout, { jsonrpc: "2.0", id: request.id ?? null, result });
      }
    } catch (error) {
      const code = error instanceof McpError ? error.code : -32603;
      write(stdout, {
        jsonrpc: "2.0",
        id: request.id ?? null,
        error: { code, message: error instanceof Error ? error.message : String(error) },
      });
    }
  }
}

/** Sentinel marking notifications that get no response frame. */
const NOTIFICATION: unique symbol = Symbol("notification");

async function handle(
  request: JsonRpcRequest,
  state: { initialized: boolean },
  handler: McpHandler,
): Promise<unknown> {
  switch (request.method) {
    case "initialize": {
      state.initialized = true;
      return {
        protocolVersion: "2024-11-05",
        capabilities: { tools: {} },
        serverInfo: { name: "kyfab-mcp-bridge", version: "0.1.0" },
      };
    }
    case "notifications/initialized":
      return NOTIFICATION;
    case "tools/list":
      return { tools: handler.listTools() };
    case "tools/call": {
      const params = (request.params ?? {}) as {
        name?: string;
        arguments?: Record<string, unknown>;
      };
      if (typeof params.name !== "string" || !params.name) {
        throw new McpError(-32602, "tools/call requires params.name");
      }
      const result = await handler.callTool(params.name, params.arguments ?? {});
      return {
        content: [{ type: "text", text: JSON.stringify(result) }],
        isError: false,
      };
    }
    case "ping":
      return {};
    default:
      throw new McpError(-32601, `method not found: ${String(request.method)}`);
  }
}

function write(stdout: Writable, value: object): void {
  stdout.write(`${JSON.stringify(value)}\n`);
}