import assert from "node:assert/strict";
import { test } from "node:test";
import { readFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";

import { mapDshEvent, type DshStreamEvent } from "../src/event-mapping.ts";

/**
 * B05-03 regression: every mapped run event must validate against the
 * actual generated B-19 JSON Schema for RunEvent, not just satisfy a
 * hand-written shape. The schema is the contract source of truth.
 */

const HERE = dirname(fileURLToPath(import.meta.url));
const RUN_EVENT_SCHEMA = JSON.parse(
  readFileSync(
    join(
      HERE,
      "../../../packages/protocol/generated/json-schema/RunEvent.schema.json",
    ),
    "utf8",
  ),
) as { $defs: Record<string, unknown> };
const COMMAND_ACK_SCHEMA = JSON.parse(
  readFileSync(
    join(
      HERE,
      "../../../packages/protocol/generated/json-schema/GatewayCommandAck.schema.json",
    ),
    "utf8",
  ),
) as { $defs: Record<string, unknown> };

interface ValidatorError {
  instancePath: string;
  message: string;
}

/** Minimal JSON Schema Draft 2020-12 subset validator (used for the
 * structures in RunEvent: object, string, integer, enum, oneOf, $ref,
 * required, additionalProperties, items, minLength/maxLength). */
function validate(schema: unknown, value: unknown, root: unknown, errors: ValidatorError[], path: string): void {
  if (schema === null || schema === undefined) return;
  if (typeof schema !== "object") return;
  const s = schema as Record<string, unknown>;
  if (typeof s.$ref === "string") {
    const name = s.$ref.split("/").pop() as string;
    validate((root as Record<string, Record<string, unknown>>).$defs?.[name], value, root, errors, path);
    return;
  }
  if (s.oneOf !== undefined) {
    const branchErrors: ValidatorError[][] = [];
    let matched = 0;
    for (const branch of s.oneOf as unknown[]) {
      const branchErrs: ValidatorError[] = [];
      validate(branch, value, root, branchErrs, path);
      if (branchErrs.length === 0) matched += 1;
      else branchErrors.push(branchErrs);
    }
    if (matched !== 1) {
      errors.push({ instancePath: path, message: "oneOf did not match exactly one branch" });
    }
    return;
  }
  if (s.allOf !== undefined) {
    // All branches are validated independently, and — per JSON Schema
    // semantics — the allOf constraints COMBINE with the owning
    // schema's own type/required/properties constraints, so there is
    // no early return here (B05-13 round 2): fall through to the
    // sibling keyword handling below.
    for (const branch of s.allOf as unknown[]) {
      validate(branch, value, root, errors, path);
    }
  }
  if (s.type === "object") {
    if (typeof value !== "object" || value === null || Array.isArray(value)) {
      errors.push({ instancePath: path, message: "expected object" });
      return;
    }
    const obj = value as Record<string, unknown>;
    for (const key of (s.required as string[] | undefined) ?? []) {
      if (!(key in obj)) {
        errors.push({ instancePath: path, message: `missing required property ${key}` });
      }
    }
    const props = (s.properties as Record<string, unknown> | undefined) ?? {};
    if (s.additionalProperties === false) {
      for (const key of Object.keys(obj)) {
        if (!(key in props)) {
          errors.push({ instancePath: path, message: `additional property ${key}` });
        }
      }
    }
    for (const [key, sub] of Object.entries(props)) {
      if (key in obj) validate(sub, obj[key], root, errors, `${path}/${key}`);
    }
    return;
  }
  if (s.type === "string") {
    if (typeof value !== "string") {
      errors.push({ instancePath: path, message: "expected string" });
      return;
    }
    if (typeof s.minLength === "number" && value.length < s.minLength) {
      errors.push({ instancePath: path, message: "string too short" });
    }
    if (typeof s.maxLength === "number" && value.length > s.maxLength) {
      errors.push({ instancePath: path, message: "string too long" });
    }
    if (Array.isArray(s.enum) && !(s.enum as unknown[]).includes(value)) {
      errors.push({ instancePath: path, message: `${value} not in enum [${(s.enum as unknown[]).join(", ")}]` });
    }
    return;
  }
  if (s.type === "integer") {
    if (typeof value !== "number" || !Number.isInteger(value)) {
      errors.push({ instancePath: path, message: "expected integer" });
      return;
    }
    if (typeof s.minimum === "number" && value < s.minimum) {
      errors.push({ instancePath: path, message: "integer below minimum" });
    }
    return;
  }
  if (s.type === "array") {
    if (!Array.isArray(value)) {
      errors.push({ instancePath: path, message: "expected array" });
      return;
    }
    (value as unknown[]).forEach((item, i) =>
      validate(s.items, item, root, errors, `${path}/${i}`),
    );
    return;
  }
}

function assertValidRunEvent(type: string, data: unknown): void {
  const errors: ValidatorError[] = [];
  validate(RUN_EVENT_SCHEMA.$defs?.RunEvent, { run_id: "x", seq: 1, type, occurred_at: "t", data }, RUN_EVENT_SCHEMA, errors, "");
  const carrierErrors: ValidatorError[] = [];
  validate(RUN_EVENT_SCHEMA.$defs?.RunEventDataUnion, data, RUN_EVENT_SCHEMA, carrierErrors, "");
  assert.deepEqual(
    [...errors.map((e) => `${e.instancePath}: ${e.message}`), ...carrierErrors.map((e) => `${e.instancePath}: ${e.message}`)],
    [],
    `run event type=${type} data=${JSON.stringify(data)} must validate against the B-19 RunEvent schema`,
  );
}

test("every mapDshEvent output payload validates against the B-19 RunEvent schema (B05-03)", () => {
  const dshEvents: DshStreamEvent[] = [
    { type: "status", phase: "step_start", turn: 1, step: 3 },
    { type: "run_status", status: "running" },
    { type: "run_status", status: "waiting_approval" },
    { type: "text", text: "hello world" },
    { type: "text", text: "y".repeat(20_000) },
    { type: "thinking", text: "planning" },
    { type: "tool_call", callId: "call-1", tool: "shell" },
    { type: "tool_call", callId: "call-1", tool: "shell", argv_summary: "pnpm test" },
    { type: "tool_result", callId: "call-1", status: "completed" },
  ];
  for (const event of dshEvents) {
    for (const mapped of mapDshEvent(event)) {
      assertValidRunEvent(mapped.type, mapped.data);
    }
  }
});

test("the pre-fix mapping shape (status with a free-text label) fails the contract schema", () => {
  // Guard against reintroducing the bug: a status payload carrying a
  // phase label instead of a RunStatus enum value must fail.
  const errors: ValidatorError[] = [];
  validate(
    RUN_EVENT_SCHEMA.$defs?.RunEventStatusData,
    { status: "step_start turn 1 step 3" },
    RUN_EVENT_SCHEMA,
    errors,
    "",
  );
  assert.ok(errors.length > 0, "free-text status labels must not validate");
});

test("type/data mismatch is rejected by the allOf carrier binding (B05-13)", () => {
  // The RunEvent schema binds type and data through allOf +
  // RunEvent*Record carriers; the validator must reject a status record
  // carrying a message payload.
  const errors: ValidatorError[] = [];
  validate(
    RUN_EVENT_SCHEMA.$defs?.RunEvent,
    {
      run_id: "x",
      seq: 1,
      type: "status",
      occurred_at: "t",
      data: { summary: "message payload" },
    },
    RUN_EVENT_SCHEMA,
    errors,
    "",
  );
  assert.ok(errors.length > 0, "type=status with a message payload must fail the carrier binding");
  // and the exact inverse
  const inverseErrors: ValidatorError[] = [];
  validate(
    RUN_EVENT_SCHEMA.$defs?.RunEvent,
    {
      run_id: "x",
      seq: 1,
      type: "message",
      occurred_at: "t",
      data: { status: "running" },
    },
    RUN_EVENT_SCHEMA,
    inverseErrors,
    "",
  );
  assert.ok(inverseErrors.length > 0, "type=message with a status payload must fail the carrier binding");
});

test("envelope constraints still apply alongside allOf carriers (B05-13 round 2)", () => {
  // A record missing envelope fields must fail even though its
  // (type, data) pair matches a carrier.
  const missing: ValidatorError[] = [];
  validate(
    RUN_EVENT_SCHEMA.$defs?.RunEvent,
    { type: "status", data: { status: "running" } },
    RUN_EVENT_SCHEMA,
    missing,
    "",
  );
  assert.ok(missing.some((e) => e.message.includes("missing required")), "missing envelope fields must fail");

  // A record with an additional envelope field must fail.
  const extra: ValidatorError[] = [];
  validate(
    RUN_EVENT_SCHEMA.$defs?.RunEvent,
    {
      run_id: "x",
      seq: 1,
      type: "status",
      occurred_at: "t",
      data: { status: "running" },
      extra_field: true,
    },
    RUN_EVENT_SCHEMA,
    extra,
    "",
  );
  assert.ok(extra.some((e) => e.message.includes("additional property")), "additional envelope fields must fail");
});

test("the generated schema declares the RunStatus enum the mapping must respect", () => {
  const statusData = RUN_EVENT_SCHEMA.$defs?.RunEventStatusData as Record<string, Record<string, unknown>> | undefined;
  const statusProp = statusData?.properties as Record<string, Record<string, unknown>> | undefined;
  const runStatusRef = statusProp?.status?.$ref as string | undefined;
  assert.equal(runStatusRef, "#/$defs/RunStatus");
  const runStatus = RUN_EVENT_SCHEMA.$defs?.RunStatus as Record<string, unknown> | undefined;
  assert.deepEqual(runStatus?.enum, [
    "queued",
    "leased",
    "running",
    "waiting_approval",
    "completed",
    "failed",
    "cancelled",
    "lost",
  ]);
});

test("bridge command.ack payloads validate against the B-19 GatewayCommandAck schema (IND-02)", () => {
  // an ok ack for a defined command id
  const okErrors: ValidatorError[] = [];
  validate(
    COMMAND_ACK_SCHEMA.$defs?.GatewayCommandAck,
    { command_id: "cmd-1", status: "ok", error_code: null },
    COMMAND_ACK_SCHEMA,
    okErrors,
    "",
  );
  assert.deepEqual(okErrors.map((e) => e.message), []);

  // a rejected ack carrying an error code
  const rejectedErrors: ValidatorError[] = [];
  validate(
    COMMAND_ACK_SCHEMA.$defs?.GatewayCommandAck,
    { command_id: "cmd-1", status: "rejected", error_code: "missing_authorization" },
    COMMAND_ACK_SCHEMA,
    rejectedErrors,
    "",
  );
  assert.deepEqual(rejectedErrors.map((e) => e.message), []);

  // a null command_id (the defensive path for command_id-less frames)
  // must fail the schema: the replay-confusion bug once let one
  // frame's rejected verdict be attributed to another frame.
  const nullErrors: ValidatorError[] = [];
  validate(
    COMMAND_ACK_SCHEMA.$defs?.GatewayCommandAck,
    { command_id: null, status: "ok", error_code: null },
    COMMAND_ACK_SCHEMA,
    nullErrors,
    "",
  );
  assert.ok(nullErrors.length > 0, "command_id: null must not validate against GatewayCommandAck");
});