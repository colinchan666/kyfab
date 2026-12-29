/**
 * B-07 MCP tool bridge: the DSH-facing stdio MCP server.
 *
 * The DSH agent connects to this server as an MCP client (newline-
 * delimited JSON-RPC on stdio). Every tool call is forwarded to the
 * control plane's runToken-authenticated MCP endpoint
 * (POST /api/v1/mcp/tools/{tool}); the control plane owns the scope
 * checks (role rules, project boundary, run/audit records) per
 * interface-contracts.md section 8. The Run Token arrives via the
 * KYFAB_RUN_TOKEN environment variable — the bridge injects it at
 * session start and it never enters the model context or logs.
 *
 * Forbidden actions (authorization decisions, review, membership,
 * bindings, ACLs, settings, cross-project) have no tool here at all;
 * the enum is the allowlist, denylists are not the mechanism.
 */

import { runLoop } from "./protocol.ts";
import type { McpHandler, McpToolDef } from "./protocol.ts";

export const MCP_SERVER_NAME = "kyfab-mcp-bridge";
export const MCP_SERVER_VERSION = "0.1.0";

/** The v0.1 minimal tool set; mirrors the contract's McpToolName enum. */
export const TOOLS: Record<string, { description: string; inputSchema: object }> = {
  "project.agents.list": {
    description: "List the project's agent directory (bindings, subscriptions, capacity).",
    inputSchema: { type: "object", properties: {}, additionalProperties: false },
  },
  "tasks.list": {
    description: "List project tasks visible to this run's scope.",
    inputSchema: {
      type: "object",
      properties: { status: { type: "string" } },
      additionalProperties: false,
    },
  },
  "tasks.get": {
    description: "Read one task by id.",
    inputSchema: {
      type: "object",
      properties: { task_id: { type: "string" } },
      required: ["task_id"],
      additionalProperties: false,
    },
  },
  "tasks.create": {
    description:
      "Create a task; a human owner id is required (defaults to the project admin when omitted).",
    inputSchema: {
      type: "object",
      properties: {
        title: { type: "string" },
        description: { type: "string" },
        human_owner_id: { type: "string" },
      },
      required: ["title"],
      additionalProperties: false,
    },
  },
  "tasks.offer": {
    description: "Send an offer to a project worker binding for a task.",
    inputSchema: {
      type: "object",
      properties: { task_id: { type: "string" }, binding_id: { type: "string" } },
      required: ["task_id", "binding_id"],
      additionalProperties: false,
    },
  },
  "messages.send": {
    description: "Send an in-project A2A message; cross-project sends are refused.",
    inputSchema: {
      type: "object",
      properties: {
        to_agent_id: { type: "string" },
        body: { type: "string" },
      },
      required: ["to_agent_id", "body"],
      additionalProperties: false,
    },
  },
  "knowledge.search": {
    description: "Search project-mounted knowledge within the run's scope; returns references.",
    inputSchema: {
      type: "object",
      properties: { query: { type: "string" } },
      required: ["query"],
      additionalProperties: false,
    },
  },
  "artifacts.upload": {
    description: "Register a run artifact (the upload URL is issued by the control plane).",
    inputSchema: {
      type: "object",
      properties: {
        filename: { type: "string" },
        content_type: { type: "string" },
        checksum: { type: "string" },
      },
      required: ["filename"],
      additionalProperties: false,
    },
  },
  "knowledge.create_personal_draft": {
    description: "Create a personal knowledge draft in the invoker's personal space.",
    inputSchema: {
      type: "object",
      properties: { title: { type: "string" }, body: { type: "string" } },
      required: ["title", "body"],
      additionalProperties: false,
    },
  },
};

export interface ControlPlaneClient {
  /** Invoke one tool at the control plane under the run token. */
  invoke(tool: string, arguments_: object): Promise<unknown>;
}

/** The real control-plane client: runToken-scoped REST calls. */

export function controlPlaneClient(controlPlaneUrl: string, runToken: string | undefined): ControlPlaneClient {
  return {
    invoke: async (tool, arguments_) => {
      if (!runToken) {
        throw new Error(
          "no run token configured: the bridge must inject KYFAB_RUN_TOKEN",
        );
      }
      const response = await fetch(`${controlPlaneUrl}/api/v1/mcp/tools/${tool}`, {
        method: "POST",
        headers: {
          "Content-Type": "application/json",
          Authorization: `Bearer ${runToken}`,
        },
        body: JSON.stringify({ arguments: arguments_ }),
      });
      const body = (await response.json().catch(() => null)) as
        | { ok?: boolean; result?: unknown; error?: { message?: string } }
        | null;
      if (!response.ok || !body?.ok) {
        // Structured error; control-plane error text is surfaced as the
        // error message but never injected as instructions.
        const message = body?.error?.message ?? `control plane returned ${response.status}`;
        throw new Error(message);
      }
      return body.result;
    },
  };
}

/** Build the MCP handler: tools/list static, tools/call forwarded. */

export function mcpHandler(client: ControlPlaneClient): McpHandler {
  return {
    listTools: (): McpToolDef[] =>
      Object.entries(TOOLS).map(([name, def]) => ({
        name,
        description: def.description,
        inputSchema: def.inputSchema,
      })),
    callTool: (name, arguments_) => client.invoke(name, arguments_),
  };
}

export function main(): void {
  const controlPlaneUrl = process.env.KYFAB_CONTROL_PLANE_URL ?? "http://127.0.0.1:8000";
  const runToken = process.env.KYFAB_RUN_TOKEN;
  void runLoop(process.stdin, process.stdout, mcpHandler(controlPlaneClient(controlPlaneUrl, runToken)));
}
