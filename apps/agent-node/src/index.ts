/**
 * B-05 local Agent Node bridge public surface.
 *
 * Exports the DSH process driver, the contract event mapping, and the
 * bridge session. Networking (the authenticated outbound WebSocket to
 * the control-plane gateway) is intentionally not part of this module;
 * it lands with B-04/B-06 integration per the X-02 vertical slice.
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
export { BridgeSession } from "./bridge-session.ts";
export type {
  GatewayFrame,
  RunLeasePayload,
  BridgeCallbacks,
  RunEventPayload,
  RunCompletedPayload,
  RunFailedPayload,
  RunCancelledPayload,
  RunDriver,
} from "./bridge-session.ts";
