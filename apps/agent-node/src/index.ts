/**
 * B-05 local Agent Node bridge public surface.
 *
 * Exports the DSH process driver, the contract event mapping, the
 * bridge session, the B-04 gateway transport (authenticated outbound
 * WebSocket with heartbeat/reconnect), and the D-13 bridge process
 * protocol (stdio JSON-RPC lifecycle surface).
 */

export { DshProcessDriver, DSH_SIGINT_EXIT_CODE } from "./dsh-driver.ts";
export type { DshRunSpec, DshRunResult, DriverCallbacks } from "./dsh-driver.ts";
export {
  mapDshEvent,
  classifyOutcome,
} from "./event-mapping.ts";
export type {
  DshStreamEvent,
  RunStreamEventType,
  MappedRunEvent,
  DshRunOutcome,
} from "./event-mapping.ts";
export { BridgeSession, WORKER_START_V1 } from "./bridge-session.ts";
export {
  FileExecutionJournal,
  MemoryExecutionJournal,
} from "./execution-journal.ts";
export type {
  ExecutionJournal,
  PendingConfirmation,
} from "./execution-journal.ts";
export type {
  GatewayFrame,
  RunLeasePayload,
  BridgeCallbacks,
  BridgeSessionOptions,
  RunEventPayload,
  RunCompletedPayload,
  RunFailedPayload,
  RunCancelledPayload,
  RunDriver,
  A2AMessage,
  MessageDeliverPayload,
} from "./bridge-session.ts";
export { GatewayTransport } from "./gateway-transport.ts";
export type {
  GatewayTransportOptions,
  GatewayTransportStatus,
} from "./gateway-transport.ts";
export {
  BridgeProcess,
  ProcessProtocolError,
  main as runBridgeProcessMain,
  runBridgeProcessLoop,
} from "./bridge-process.ts";
export type { Emitter } from "./bridge-process.ts";
