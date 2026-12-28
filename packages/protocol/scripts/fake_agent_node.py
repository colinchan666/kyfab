#!/usr/bin/env python3
"""Fake Agent Node adapter for the B-19 gateway frame protocol.

A protocol-level fake used by tests and by D/B components that need a
gateway-speaking counterpart before the real DSH adapter (B-05) exists.
It only produces and consumes schema-valid frames from the generated
contracts; it never starts a DSH session and never touches the network.

The fake seeds the B-05 bridge work: hello/registration, heartbeats,
per-run monotonic event sequences, command acking with duplicate-command
idempotency, and the worker-lease guard that rejects leases without an
authorization id (docs/architecture/interface-contracts.md section 7.3).
"""

from __future__ import annotations

import copy
import secrets
from dataclasses import dataclass, field

PROTOCOL_VERSION = 1


def _message_id(prefix: str) -> str:
    return f"{prefix}-{secrets.token_hex(8)}"


def _frame(
    frame_type: str,
    payload: dict,
    *,
    command_id: str | None = None,
    correlation_id: str | None = None,
) -> dict:
    return {
        "protocol_version": PROTOCOL_VERSION,
        "message_id": _message_id("frame"),
        "type": frame_type,
        "command_id": command_id,
        "correlation_id": correlation_id,
        "payload": payload,
    }


def run_lease_frame(
    run_id: str,
    authorization_id: str | None,
    *,
    kind: str = "worker",
    lease_id: str | None = None,
    project_id: str = "0193f60f-0600-7100-8000-000000000001",
    task_id: str | None = None,
    agent_id: str = "0193f60f-0600-7200-8000-000000000003",
    agent_version_id: str = "0193f60f-0600-7200-8000-000000000004",
    project_agent_binding_id: str = "0193f60f-0600-7300-8000-000000000002",
    dsh_session_spec: dict | None = None,
) -> dict:
    """Build a server-originated run.lease command for a node to consume."""
    payload = {
        "run_id": run_id,
        "kind": kind,
        "lease_id": lease_id or _message_id("lease"),
        "lease_expires_at": "2026-12-18T08:50:00Z",
        "project_id": project_id,
        "task_id": task_id,
        "authorization_id": authorization_id,
        "project_agent_binding_id": project_agent_binding_id,
        "agent_id": agent_id,
        "agent_version_id": agent_version_id,
        "dsh_session_spec": dsh_session_spec or {},
    }
    return _frame(
        "run.lease", payload, command_id=_message_id("cmd"), correlation_id=None
    )


@dataclass
class FakeAgentNode:
    """In-process fake agent node; speaks frames, executes nothing."""

    node_name: str
    dsh_version: str
    capabilities: list[str] = field(default_factory=list)
    os: str = "darwin"
    architecture: str = "arm64"
    max_concurrent_runs: int = 4
    runtime_id: str | None = None
    # Per-run monotonic event sequence counters (contract section 7.3).
    event_seqs: dict[str, int] = field(default_factory=dict)
    # command_id -> ack frame; duplicate commands replay the same ack.
    acked_commands: dict[str, dict] = field(default_factory=dict)

    commands_executed: int = 0

    def hello(self) -> dict:
        return _frame(
            "node.hello",
            {
                "node_name": self.node_name,
                "dsh_version": self.dsh_version,
                "os": self.os,
                "architecture": self.architecture,
                "capabilities": self.capabilities,
                "max_concurrent_runs": self.max_concurrent_runs,
                "active_run_ids": sorted(self.event_seqs),
            },
        )

    def welcome(self, runtime_id: str, heartbeat_interval_seconds: int = 30, lease_ttl_seconds: int = 600) -> dict:
        self.runtime_id = runtime_id
        return _frame(
            "node.welcome",
            {
                "runtime_id": runtime_id,
                "heartbeat_interval_seconds": heartbeat_interval_seconds,
                "lease_ttl_seconds": lease_ttl_seconds,
            },
        )

    def heartbeat(self, runtime_id: str, load: float = 0.0) -> dict:
        return _frame(
            "node.heartbeat",
            {
                "runtime_id": runtime_id,
                "active_run_ids": sorted(self.event_seqs),
                "load": load,
            },
        )

    def run_started(self, run_id: str, lease_id: str) -> dict:
        self.event_seqs.setdefault(run_id, 0)
        return _frame("run.started", {"run_id": run_id, "lease_id": lease_id})

    def run_event(
        self,
        run_id: str,
        lease_id: str,
        event_type: str,
        data: dict,
        occurred_at: str = "2026-12-18T08:24:41Z",
    ) -> dict:
        seq = self.event_seqs.get(run_id, 0) + 1
        self.event_seqs[run_id] = seq
        return _frame(
            "run.event",
            {
                "run_id": run_id,
                "seq": seq,
                "type": event_type,
                "occurred_at": occurred_at,
                "data": data,
            },
        )

    def run_completed(
        self,
        run_id: str,
        lease_id: str,
        summary: str | None,
        artifact_refs: list[dict],
    ) -> dict:
        return _frame(
            "run.completed",
            {
                "run_id": run_id,
                "lease_id": lease_id,
                "summary": summary,
                "artifact_refs": artifact_refs,
            },
        )

    def run_cancelled(
        self,
        run_id: str,
        lease_id: str,
        reason: str | None,
    ) -> dict:
        return _frame(
            "run.cancelled",
            {
                "run_id": run_id,
                "lease_id": lease_id,
                "reason": reason,
            },
        )

    def run_failed(
        self,
        run_id: str,
        lease_id: str,
        failure_code: str,
        recoverable: bool,
        log_ref: str | None = None,
    ) -> dict:
        return _frame(
            "run.failed",
            {
                "run_id": run_id,
                "lease_id": lease_id,
                "failure_code": failure_code,
                "recoverable": recoverable,
                "log_ref": log_ref,
            },
        )

    def message_send(self, message: dict) -> dict:
        return _frame("message.send", {"message": copy.deepcopy(message)})

    def ack(self, command_id: str) -> dict:
        """Ack a server command exactly once; duplicates replay the ack."""
        cached = self.acked_commands.get(command_id)
        if cached is not None:
            return copy.deepcopy(cached)
        self.commands_executed += 1
        frame = _frame(
            "command.ack",
            {"command_id": command_id, "status": "ok", "error_code": None},
            command_id=command_id,
        )
        self.acked_commands[command_id] = frame
        return copy.deepcopy(frame)

    @staticmethod
    def check_lease(lease_frame: dict) -> dict | None:
        """Apply the worker-lease guard from contract section 7.3.

        A worker lease without a valid authorization id must be rejected by
        the node; returns the rejection ack frame, or None when accepted.
        """
        if lease_frame.get("type") != "run.lease":
            return None
        payload = lease_frame["payload"]
        if payload.get("kind") == "worker" and not payload.get("authorization_id"):
            return _frame(
                "command.ack",
                {
                    "command_id": lease_frame["command_id"],
                    "status": "rejected",
                    "error_code": "missing_authorization",
                },
                command_id=lease_frame["command_id"],
            )
        return None
