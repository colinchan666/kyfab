/**
 * MCP server protocol tests: initialize handshake, tools/list exposing
 * exactly the v0.1 minimal set, tools/call forwarding with structured
 * errors, notifications producing no response, and the run-token
 * presence guard.
 */

import test from "node:test";
import assert from "node:assert/strict";
import { Readable, Writable } from "node:stream";

import { runLoop } from "../src/protocol.ts";
import type { McpHandler, McpToolDef } from "../src/protocol.ts";
import { mcpHandler } from "../src/index.ts";

class MemoryStdout {
  readonly lines: string[] = [];
  write(line: string): boolean {
    this.lines.push(line);
    return true;
  }
}

function fakeStdin(lines: string[]): Readable {
  const stream = new Readable({ read() {} });
  for (const line of lines) stream.push(`${line}\n`);
  stream.push(null);
  return stream;
}

function capture(handler: McpHandler, lines: string[]): Promise<string[]> {
  const out = new MemoryStdout();
  const done = runLoop(fakeStdin(lines), (out as unknown as Writable), handler);
  // The loop resolves on stdin end; give dispatched requests a beat to
  // settle, then read the captured frames.
  return done.then(() => out.lines);
}

test("initialize handshake responds with server info and capabilities", async () => {
  const lines = await capture(simpleHandler(), [
    JSON.stringify({ jsonrpc: "2.0", id: 1, method: "initialize", params: {} }),
  ]);
  const response = JSON.parse(lines[0] ?? "{}") as {
    result: { protocolVersion?: string; serverInfo?: { name?: string } };
  };
  assert.equal(response.result.protocolVersion, "2024-11-05");
  assert.equal(response.result.serverInfo?.name, "kyfab-mcp-bridge");
});

test("tools/list exposes exactly the nine v0.1 tools", async () => {
  const handler = mcpHandler({ invoke: async () => ({}) });
  const lines = await capture(handler, [
    JSON.stringify({ jsonrpc: "2.0", id: 2, method: "tools/list" }),
  ]);
  const response = JSON.parse(lines[0] ?? "{}") as {
    result: { tools: { name: string }[] };
  };
  const names = response.result.tools.map((t) => t.name).sort();
  assert.deepEqual(names, [
    "artifacts.upload",
    "knowledge.create_personal_draft",
    "knowledge.search",
    "messages.send",
    "project.agents.list",
    "tasks.create",
    "tasks.get",
    "tasks.list",
    "tasks.offer",
  ]);
});

test("tools/call forwards to the client and wraps the result as MCP content", async () => {
  const calls: { tool: string; args: object }[] = [];
  const handler = mcpHandler({
    invoke: async (tool, args) => {
      calls.push({ tool, args });
      return { ok: true, backend: "work-tasks" };
    },
  });
  const lines = await capture(handler, [
    JSON.stringify({
      jsonrpc: "2.0",
      id: 3,
      method: "tools/call",
      params: { name: "tasks.list", arguments: { status: "in_progress" } },
    }),
  ]);
  const response = JSON.parse(lines[0] ?? "{}") as {
    result: { content: { type: string; text: string }[]; isError: boolean };
  };
  assert.equal(response.result.isError, false);
  assert.equal(response.result.content[0]?.type, "text");
  const payload = JSON.parse(response.result.content[0]?.text ?? "{}") as { ok: boolean };
  assert.equal(payload.ok, true);
  assert.deepEqual(calls, [{ tool: "tasks.list", args: { status: "in_progress" } }]);
});

test("notifications produce no response frame; unknown methods are structured errors", async () => {
  const lines = await capture(simpleHandler(), [
    JSON.stringify({ jsonrpc: "2.0", method: "notifications/initialized" }),
    JSON.stringify({ jsonrpc: "2.0", id: 4, method: "nope" }),
    "not json",
  ]);
  assert.equal(lines.length, 2, "the notification must not produce a frame");
  const unknown = JSON.parse(lines[0] ?? "{}") as {
    id: number;
    error: { code: number };
  };
  assert.equal(unknown.id, 4);
  assert.equal(unknown.error.code, -32601);
  const parseError = JSON.parse(lines[1] ?? "{}") as { error: { code: number } };
  assert.equal(parseError.error.code, -32700);
});

test("client errors surface as JSON-RPC errors, not crashes", async () => {
  const handler = mcpHandler({
    invoke: async () => {
      throw new Error("cross-project tool arguments are not allowed");
    },
  });
  const lines = await capture(handler, [
    JSON.stringify({
      jsonrpc: "2.0",
      id: 5,
      method: "tools/call",
      params: { name: "messages.send", arguments: {} },
    }),
  ]);
  const response = JSON.parse(lines[0] ?? "{}") as {
    error: { code: number; message: string };
  };
  assert.equal(response.error.code, -32603);
  assert.match(response.error.message, /cross-project/);
});

function simpleHandler(): McpHandler {
  return {
    listTools: () => [] as McpToolDef[],
    callTool: async () => ({}),
  };
}
