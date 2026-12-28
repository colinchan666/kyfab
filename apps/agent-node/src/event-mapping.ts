/**
 * B-05 bridge event mapping: DSH headless NDJSON events to the B-19
 * RunEvent contract payloads (docs/architecture/interface-contracts.md
 * section 7.3; ADR 0005).
 *
 * The mapping is the adapter contract ADR 0005 records: DSH event
 * types map onto RunStreamEventType values, tool calls correlate by
 * callId, and the bridge (not DSH) owns the contract-level monotonic
 * seq.
 */

/** Raw DSH headless NDJSON event as parsed from stdout. */
export interface DshStreamEvent {
  type: string;
  sessionId?: string;
  turn?: number;
  step?: number;
  phase?: string;
  text?: string;
  thinking?: string;
  callId?: string;
  tool?: string;
  status?: string;
  message?: string;
  reason?: { kind?: string } | null;
  /** Everything else is kept verbatim for diagnostics. */
  [key: string]: unknown;
}

/** B-19 RunStreamEventType values. */
export type RunStreamEventType =
  | "status"
  | "message"
  | "tool.call"
  | "tool.result"
  | "approval.requested"
  | "artifact.uploaded"
  | "log";

/** One mapped run-stream record (before seq/occurred_at are assigned). */
export type MappedRunEvent =
  | { type: "status"; data: { status: string } }
  | { type: "message"; data: { summary: string } }
  | {
      type: "tool.call";
      data: { tool: string; call_id: string; argv_summary?: string };
    }
  | {
      type: "tool.result";
      data: { call_id: string; summary: string; exit_code?: number | null };
    }
  | { type: "approval.requested"; data: { tool_call_id: string; tool: string } }
  | {
      type: "artifact.uploaded";
      data: {
        name: string;
        object_key: string;
        bytes: number;
        sha256: string;
      };
    }
  | { type: "log"; data: { level: "debug" | "info" | "warn" | "error"; message: string } };

/** How a DSH run terminated, per ADR 0005 exit mapping. */
export type DshRunOutcome =
  | { kind: "completed"; text: string }
  | { kind: "failed"; code: string; message: string }
  | { kind: "cancelled" };

const ARGV_SUMMARY_LIMIT = 500;
const SUMMARY_LIMIT = 10_000;

function truncate(value: string, limit: number): string {
  return value.length <= limit ? value : value.slice(0, limit);
}

/**
 * Legal RunStatus enum values from the B-19 contract
 * (RunEventStatusData.status → RunStatus). Only these may appear in a
 * status record's data payload.
 */
const RUN_STATUS = new Set([
  "queued",
  "leased",
  "running",
  "waiting_approval",
  "completed",
  "failed",
  "cancelled",
  "lost",
] as const);

/**
 * Map one DSH stream event to run-stream records.
 *
 * DSH event types observed on the v0.3.0-rc.4 headless surface (ADR
 * 0005): session, status, thinking, text, tool_call, tool_result,
 * error, final. `session` has no contract counterpart (its id is
 * consumed by the driver); `thinking` is folded into a message
 * summary; DSH `status` phase/turn/step counters are diagnostics and
 * become a log record — the status record's payload must carry a
 * legal RunStatus value, and the bridge only knows the run is running
 * while DSH is streaming (approval-requested states surface as
 * approval.requested records, per ADR 0005 the headless surface has no
 * interactive approval channel).
 */
export function mapDshEvent(event: DshStreamEvent): MappedRunEvent[] {
  switch (event.type) {
    case "status": {
      // turn/step/phase are driver diagnostics, not run state.
      const label = [
        event.phase ?? "status",
        event.turn !== undefined ? `turn ${event.turn}` : null,
        event.step !== undefined ? `step ${event.step}` : null,
      ]
        .filter((part) => part !== null)
        .join(" ");
      return [
        {
          type: "log",
          data: { level: "info", message: truncate(label, SUMMARY_LIMIT) },
        },
      ];
    }
    case "run_status": {
      // Bridge-synthesized lifecycle statuses (see
      // DshProcessDriver.runStatusEvent): the real DSH headless surface
      // has no run-status event of its own, so the driver emits
      // { type: "run_status", status } at lifecycle nodes and the
      // mapping validates them against the RunStatus contract enum.
      const status = typeof event.status === "string" ? event.status : "";
      if (!RUN_STATUS.has(status as never)) return [];
      return [{ type: "status", data: { status } }];
    }
    case "text": {
      const text = event.text ?? "";
      if (!text) return [];
      return [{ type: "message", data: { summary: truncate(text, SUMMARY_LIMIT) } }];
    }
    case "thinking": {
      const text = event.thinking ?? "";
      if (!text) return [];
      return [
        {
          type: "message",
          data: { summary: truncate(`[thinking] ${text}`, SUMMARY_LIMIT) },
        },
      ];
    }
    case "tool_call": {
      const tool = typeof event.tool === "string" ? event.tool : "unknown";
      const callId = typeof event.callId === "string" ? event.callId : "";
      if (!callId) {
        return [
          {
            type: "log",
            data: { level: "warn", message: "tool_call without callId; dropped correlation" },
          },
        ];
      }
      const argv =
        typeof (event as unknown as { argv_summary?: unknown }).argv_summary === "string"
          ? truncate((event as unknown as { argv_summary: string }).argv_summary, ARGV_SUMMARY_LIMIT)
          : undefined;
      const record: MappedRunEvent = {
        type: "tool.call",
        data: argv === undefined ? { tool, call_id: callId } : { tool, call_id: callId, argv_summary: argv },
      };
      return [record];
    }
    case "tool_result": {
      const callId = typeof event.callId === "string" ? event.callId : "";
      if (!callId) return [];
      const summarySource =
        typeof (event as unknown as { summary?: unknown }).summary === "string"
          ? (event as unknown as { summary: string }).summary
          : event.status ?? "tool finished";
      const record: MappedRunEvent = {
        type: "tool.result",
        data: {
          call_id: callId,
          summary: truncate(summarySource, SUMMARY_LIMIT),
        },
      };
      return [record];
    }
    default:
      return [];
  }
}

/**
 * Classify how the DSH process ended, per ADR 0005:
 * - a signal-driven exit (killed by SIGKILL escalation, or any other
 *   signal) → cancelled, never failed
 * - exit 0 + final.reason.kind === "completed" → completed
 * - SIGINT-driven self-exit (exit code 130, the documented convention)
 *   → cancelled (never failed)
 * - anything else → failed
 */
export function classifyOutcome(
  returncode: number | null,
  finalEvent: DshStreamEvent | null,
  errorEvent: DshStreamEvent | null,
  signal: string | null,
): DshRunOutcome {
  // ADR 0005: "The bridge treats a signal-triggered exit as
  // run.cancelled, not run.failed." This covers the SIGINT
  // self-exit convention (130) and the SIGKILL escalation when DSH
  // ignores SIGINT (IND-01): a signal-killed child reports
  // exitCode=null, which previously fell into the failed branch.
  if (signal !== null) return { kind: "cancelled" };
  if (returncode === null) return { kind: "failed", code: "dsh_unexpected_exit", message: "process has not exited" };
  if (returncode === 130) return { kind: "cancelled" };
  const finalKind = finalEvent?.reason?.kind ?? null;
  if (returncode === 0 && finalKind === "completed") {
    return { kind: "completed", text: finalEvent?.text ?? "" };
  }
  const message =
    errorEvent?.message ??
    (finalKind ? `final reason ${finalKind}` : `exit code ${returncode}`);
  return { kind: "failed", code: "dsh_run_failed", message };
}
