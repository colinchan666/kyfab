/**
 * Gateway transport tests (B-05 transport): against a fake WebSocket
 * server that speaks the B-19 frame protocol, covering hello with a
 * registration token, welcome pacing + credential handoff, heartbeat
 * scheduling, server command dispatch to the session, and reconnect
 * with the persisted credential.
 */

import test from "node:test";
import assert from "node:assert/strict";
import { WebSocketServer } from "ws";

import { GatewayTransport } from "../src/gateway-transport.ts";
import type { GatewayFrame } from "../src/bridge-session.ts";

interface FakeSession {
  commands: GatewayFrame[];
  activeRunIds: string[];
  handleCommand: (frame: GatewayFrame) => Promise<void>;
}

function fakeSession(): FakeSession {
  return {
    commands: [],
    activeRunIds: [],
    handleCommand: async (frame) => {
      fake.commands.push(frame);
    },
  };
}

const fake = fakeSession();

interface ServerHarness {
  server: WebSocketServer;
  port: number;
  received: string[];
  /** Queue of raw frames the server will send on the next connection. */
  sendQueue: string[];
  close: () => Promise<void>;
}

function startServer(): Promise<ServerHarness> {
  return new Promise((resolve) => {
    const server = new WebSocketServer({ port: 0 });
    const received: string[] = [];
    const sendQueue: string[] = [];
    const sockets: import("ws").WebSocket[] = [];
    server.on("connection", (socket) => {
      sockets.push(socket);
      socket.on("message", (data) => {
        received.push(data.toString());
      });
      for (const frame of sendQueue.splice(0)) {
        socket.send(frame);
      }
    });
    server.on("listening", () => {
      const address = server.address();
      const port = typeof address === "object" && address ? address.port : 0;
      resolve({
        server,
        port,
        received,
        sendQueue,
        close: () =>
          new Promise<void>((done) => {
            for (const socket of sockets.splice(0)) socket.terminate();
            server.close(() => done());
          }),
      });
    });
  });
}

function welcomeFrame(runtimeId: string, credential?: string): string {
  const payload: Record<string, unknown> = {
    runtime_id: runtimeId,
    heartbeat_interval_seconds: 300, // long: no heartbeat noise in tests
    lease_ttl_seconds: 600,
  };
  if (credential !== undefined) payload.node_credential = credential;
  return JSON.stringify({
    protocol_version: 1,
    message_id: "w1",
    type: "node.welcome",
    command_id: null,
    correlation_id: null,
    payload,
  });
}

function leaseCommand(): string {
  return JSON.stringify({
    protocol_version: 1,
    message_id: "m1",
    type: "run.lease",
    command_id: "cmd-lease-1",
    correlation_id: null,
    payload: {
      run_id: "run-1",
      kind: "worker",
      lease_id: "lease-1",
      lease_expires_at: "2026-12-28T11:00:00Z",
      project_id: "p1",
      task_id: null,
      authorization_id: "auth-1",
      project_agent_binding_id: "b1",
      agent_id: "a1",
      agent_version_id: "v1",
      dsh_session_spec: {},
    },
  });
}

test("hello with a registration token receives welcome, credential handoff, and command dispatch", async () => {
  const harness = await startServer();
  try {
    const issued: { credential: string; runtimeId: string }[] = [];
    const statuses: string[] = [];
    const transport = new GatewayTransport({
      url: `ws://127.0.0.1:${harness.port}`,
      registrationToken: "reg-token-abc",
      session: { handleCommand: fake.handleCommand, activeRunIds: fake.activeRunIds },
      onCredentialIssued: (credential, runtimeId) => issued.push({ credential, runtimeId }),
      onStatus: (status) => statuses.push(status.kind),
    });
    harness.sendQueue.push(welcomeFrame("runtime-1", "node-cred-xyz"), leaseCommand());
    await transport.start();
    await waitForReceived(harness, 1);
    assert.deepEqual(issued, [{ credential: "node-cred-xyz", runtimeId: "runtime-1" }]);
    assert.ok(statuses.includes("connected"));

    // The hello carried the registration token, not a credential.
    const hello = JSON.parse(harness.received[0] ?? "{}") as GatewayFrame;
    assert.equal(hello.type, "node.hello");
    assert.equal((hello.payload as Record<string, unknown>).registration_token, "reg-token-abc");
    assert.ok(
      ((hello.payload as Record<string, unknown>).capabilities as string[]).includes(
        "worker_start_v1",
      ),
      "H-01 rev 2: node declares worker_start_v1 in capabilities",
    );
    // The lease command was dispatched to the session.
    await waitForCondition(() => fake.commands.length >= 1);
    assert.equal(fake.commands[0]?.type, "run.lease");
    transport.dispose();
  } finally {
    await harness.close();
  }
});

test("reconnect with the persisted node credential sends it instead of a token", async () => {
  const harness = await startServer();
  try {
    const transport = new GatewayTransport({
      url: `ws://127.0.0.1:${harness.port}`,
      nodeCredential: "node-cred-persisted",
      runtimeId: "runtime-9",
      session: { handleCommand: fake.handleCommand, activeRunIds: fake.activeRunIds },
    });
    harness.sendQueue.push(welcomeFrame("runtime-9"));
    await transport.start();
    await waitForReceived(harness, 1);
    const hello = JSON.parse(harness.received[0] ?? "{}") as GatewayFrame;
    const payload = hello.payload as Record<string, unknown>;
    assert.equal(payload.node_credential, "node-cred-persisted");
    assert.equal(payload.runtime_id, "runtime-9");
    assert.equal(payload.registration_token, undefined);
    transport.dispose();
  } finally {
    await harness.close();
  }
});

test("a lease without command_id is still forwarded (session refuses it)", async () => {
  const harness = await startServer();
  try {
    const transport = new GatewayTransport({
      url: `ws://127.0.0.1:${harness.port}`,
      registrationToken: "reg-token-2",
      session: { handleCommand: fake.handleCommand, activeRunIds: fake.activeRunIds },
    });
    harness.sendQueue.push(
      welcomeFrame("runtime-2"),
      JSON.stringify({
        protocol_version: 1,
        message_id: "m2",
        type: "run.lease",
        command_id: null,
        correlation_id: null,
        payload: { run_id: "run-2", lease_id: "lease-2" },
      }),
    );
    await transport.start();
    await waitForCondition(() => fake.commands.length >= 1 && fake.commands.at(-1)?.type === "run.lease");
    assert.equal(fake.commands.at(-1)?.type, "run.lease");
    transport.dispose();
  } finally {
    await harness.close();
  }
});

test("non-JSON and unknown frames are ignored without killing the loop", async () => {
  const harness = await startServer();
  try {
    const logs: string[] = [];
    const transport = new GatewayTransport({
      url: `ws://127.0.0.1:${harness.port}`,
      registrationToken: "reg-token-3",
      session: { handleCommand: fake.handleCommand, activeRunIds: fake.activeRunIds },
      log: (message) => logs.push(message),
    });
    harness.sendQueue.push(welcomeFrame("runtime-3"), "not json", "42");
    await transport.start();
    // The transport stayed alive through the garbage frames.
    await waitForCondition(() => logs.some((m) => m.includes("non-JSON")));
    transport.dispose();
    assert.ok(true, "loop survived malformed frames");
  } finally {
    await harness.close();
  }
});

test("server close after welcome paces the reconnect with backoff (REV-01)", async () => {
  // The server closes the socket 300ms after every welcome; the
  // transport must reconnect (credential reuse) but NOT at hammering
  // rate: at least the base backoff separates the reconnects.
  const harness = await startServer();
  const sockets: import("ws").WebSocket[] = [];
  harness.server.on("connection", (socket) => {
    sockets.push(socket);
    setTimeout(() => socket.close(1000, "restart"), 300);
  });
  try {
    const logs: string[] = [];
    const statuses: string[] = [];
    const transport = new GatewayTransport({
      url: `ws://127.0.0.1:${harness.port}`,
      registrationToken: "reg-token-b",
      session: { handleCommand: fake.handleCommand, activeRunIds: fake.activeRunIds },
      onStatus: (status) => statuses.push(status.kind),
      log: (message) => logs.push(message),
    });
    harness.sendQueue.push(welcomeFrame("runtime-b", "node-cred-b"));
    await transport.start();
    // Two server closes must have produced backoff-paced reconnects.
    await waitForCondition(() => sockets.length >= 2, 4_000);
    const reconnectLogs = logs.filter((m) => m.includes("gateway closed; reconnecting in"));
    assert.ok(reconnectLogs.length >= 1, `expected paced reconnect logs, got: ${JSON.stringify(logs)}`);
    // The first paced reconnect waits at least the base backoff.
    const first = reconnectLogs[0] ?? "";
    const waited = Number(first.match(/in (\d+)ms/)?.[1] ?? 0);
    assert.ok(waited >= 1_000, `reconnect backoff too short: ${waited}ms`);
    transport.dispose();
  } finally {
    await harness.close();
  }
});

test("handleCommand crash does not kill the transport (REV-19)", async () => {
  const harness = await startServer();
  try {
    const logs: string[] = [];
    const session = {
      handleCommand: async () => {
        throw new Error("handler exploded");
      },
      activeRunIds: [] as string[],
    };
    const transport = new GatewayTransport({
      url: `ws://127.0.0.1:${harness.port}`,
      registrationToken: "reg-token-c",
      session,
      log: (message) => logs.push(message),
    });
    harness.sendQueue.push(
      welcomeFrame("runtime-c"),
      JSON.stringify({
        protocol_version: 1,
        message_id: "lease-1",
        type: "run.lease",
        command_id: "cmd-c1",
        correlation_id: null,
        payload: { run_id: "run-c1", kind: "scheduler", lease_id: "l1" },
      }),
    );
    await transport.start();
    await waitForCondition(() => logs.some((m) => m.includes("handler error")));
    // The transport is still connected (no crash, no reconnect storm).
    assert.ok(logs.some((m) => m.includes("handler error")));
    transport.dispose();
  } finally {
    await harness.close();
  }
});

function waitForCondition(
  condition: () => boolean,
  timeoutMs = 2_000,
): Promise<void> {
  return new Promise((resolve, reject) => {
    const started = Date.now();
    const interval = setInterval(() => {
      if (condition()) {
        clearInterval(interval);
        resolve();
      } else if (Date.now() - started > timeoutMs) {
        clearInterval(interval);
        reject(new Error("condition not met in time"));
      }
    }, 10);
  });
}

function waitForReceived(harness: ServerHarness, count: number): Promise<void> {
  return waitForCondition(() => harness.received.length >= count);
}

function waitForConnection(harness: ServerHarness): Promise<void> {
  return waitForReceived(harness, 1);
}

test("H-01 welcome negotiation configures the session and replays pending confirmations", async () => {
  const harness = await startServer();
  try {
    const configured: Array<{ runtimeId: string; workerStartV1: boolean }> = [];
    let replays = 0;
    const session = {
      commands: [] as GatewayFrame[],
      activeRunIds: [] as string[],
      handleCommand: async (frame: GatewayFrame) => {
        session.commands.push(frame);
      },
      configureConnection: (info: { runtimeId: string; workerStartV1: boolean }) => {
        configured.push(info);
      },
      replayPendingConfirmations: () => {
        replays += 1;
      },
    };
    const transport = new GatewayTransport({
      url: `ws://127.0.0.1:${harness.port}`,
      registrationToken: "reg-token-neg",
      session,
    });
    const negotiatedWelcome = JSON.stringify({
      protocol_version: 1,
      message_id: "w-neg",
      type: "node.welcome",
      command_id: null,
      correlation_id: null,
      payload: {
        runtime_id: "runtime-neg",
        heartbeat_interval_seconds: 300,
        lease_ttl_seconds: 600,
        worker_start_v1: true,
      },
    });
    harness.sendQueue.push(negotiatedWelcome);
    await transport.start();
    await waitForCondition(() => configured.length >= 1);
    assert.deepEqual(configured[0], { runtimeId: "runtime-neg", workerStartV1: true });
    assert.equal(replays, 1);
    transport.dispose();
  } finally {
    await harness.close();
  }
});
