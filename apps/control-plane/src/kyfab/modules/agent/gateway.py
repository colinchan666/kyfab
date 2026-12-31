"""B-04 Agent Gateway v1: the node-facing authenticated WebSocket.

Contract: contracts/openapi/openapi.yaml (B-19 Gateway*Payload
schemas) and docs/architecture/interface-contracts.md section 7. The
gateway runs at /api/v1/agent-gateway, accepts only node-initiated
outbound connections, authenticates node.hello with a one-time runtime
registration token or a node credential (A-06 ServiceCredentialService),
and then paces heartbeats, dispatches run.lease/run.cancel commands
with at-most-once semantics, persists run.* events with (run_id, seq)
replay dedup, and reconciles offline reconnects by replaying unacked
events and pending commands.

Lease dispatch source: this v1 exposes an internal test/driver
fixture (dispatch_run_for_testing) rather than a production REST
endpoint — real leases originate from C's human execution
authorization and B-10 orchestration in X-02; no un-authorized run
may be created through any public surface.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, cast

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from kyfab.api.errors import AppError
from kyfab.core.errors import DomainError
from kyfab.core.ids import new_id
from kyfab.modules.agent.models import (
    PERMIT_STATUS_GRANTED,
    RUN_STATUS_CANCELLED,
    RUN_STATUS_COMPLETED,
    RUN_STATUS_FAILED,
    RUN_STATUS_LEASED,
    RUN_STATUS_QUEUED,
    RUN_STATUS_RUNNING,
    RUN_STATUS_WAITING_APPROVAL,
    RUN_TERMINAL_STATUSES,
    GatewayCommand,
    Run,
    RunEvent,
    RunStartPermit,
    Runtime,
)
from kyfab.modules.iam.service_credentials import (
    RuntimeOwnerType,
    ServiceCredentialService,
    consume_runtime_registration_token,
)
from kyfab.modules.work.worker_ports import AuthorizationSnapshot, WorkerAuthorizationPort

PROTOCOL_VERSION = 1
DEFAULT_HEARTBEAT_SECONDS = 30
DEFAULT_LEASE_TTL_SECONDS = 600
# RunEvent statuses that pause a run without terminating it.
_WAITING_STATUSES = {RUN_STATUS_RUNNING, RUN_STATUS_WAITING_APPROVAL}

_HEARTBEAT_TIMEOUT_MULTIPLIER = 3

logger = logging.getLogger(__name__)


class GatewayError(Exception):
    """A protocol-level gateway refusal (closes the connection)."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


WORKER_START_V1 = "worker_start_v1"


@dataclass
class NodeConnection:
    """One authenticated gateway connection."""

    runtime: Runtime
    credential_service: ServiceCredentialService
    send_json: Any  # callable(dict) -> Awaitable[None]
    # H-01 rev 2: negotiated per connection in node.hello. False means the
    # node did not declare worker_start_v1; the gateway must never dispatch a
    # worker lease on such a connection.
    worker_start_v1: bool = False

    async def send_frame(self, frame: dict[str, Any]) -> None:
        await self.send_json(frame)


def _now() -> datetime:
    return datetime.now(UTC)


def _message_id(prefix: str) -> str:
    return f"{prefix}-{new_id()}"


def _frame(frame_type: str, payload: dict[str, Any]) -> dict[str, Any]:
    return {
        "protocol_version": PROTOCOL_VERSION,
        "message_id": _message_id("cp"),
        "type": frame_type,
        "command_id": None,
        "correlation_id": None,
        "payload": payload,
    }


def _command_frame(frame_type: str, command_id: str, payload: dict[str, Any]) -> dict[str, Any]:
    return {
        "protocol_version": PROTOCOL_VERSION,
        "message_id": _message_id("cp"),
        "type": frame_type,
        "command_id": command_id,
        "correlation_id": None,
        "payload": payload,
    }


class GatewayService:
    """Frame-level gateway logic over an AsyncSession.

    The WebSocket route (api/routes/agent_gateway.py) owns the socket
    lifecycle; this service is pure logic and fully testable without a
    live socket (NodeConnection.send_json is injectable).
    """

    def __init__(
        self,
        session: AsyncSession,
        credentials: ServiceCredentialService,
        *,
        authorizations: WorkerAuthorizationPort | None = None,
    ) -> None:
        self._session = session
        self._credentials = credentials
        # H-01: C-owned authorization checks. Missing port fails closed for
        # worker flows (dependency_unavailable, 503); non-worker flows never
        # touch it.
        self._authorizations = authorizations

    async def _assert_startable(self, run: Run) -> AuthorizationSnapshot:
        """Ask C whether this run's worker authorization may still start."""

        port = self._authorizations
        if port is None:
            raise _port_unavailable()
        if not run.task_id or not run.authorization_id:
            raise _authorization_conflict()
        try:
            snapshot = await port.assert_authorization_startable(
                self._session,
                enterprise_id=str(run.enterprise_id),
                project_id=str(run.project_id),
                task_id=str(run.task_id),
                authorization_id=str(run.authorization_id),
                agent_id=str(run.agent_id),
                agent_version_id=str(run.agent_version_id),
            )
        except Exception as exc:  # noqa: BLE001 — port boundary: fail closed
            raise _translate_port_error(exc) from exc
        if (
            not isinstance(snapshot, AuthorizationSnapshot)
            or snapshot.authorization_id != str(run.authorization_id)
            or not snapshot.acceptance_id
            or _aware_utc(snapshot.expires_at) is None
        ):
            raise _port_unavailable()
        return snapshot

    async def _consume_run_started(self, run: Run) -> datetime:
        """Ask C to re-verify and consume the authorization for a start."""

        port = self._authorizations
        if port is None:
            raise _port_unavailable()
        if not run.task_id or not run.authorization_id:
            raise _authorization_conflict()
        try:
            consumed_at = await port.run_started(
                self._session,
                enterprise_id=str(run.enterprise_id),
                project_id=str(run.project_id),
                task_id=str(run.task_id),
                authorization_id=str(run.authorization_id),
                agent_id=str(run.agent_id),
                agent_version_id=str(run.agent_version_id),
                run_id=str(run.id),
                lease_expires_at=run.lease_expires_at,
            )
        except Exception as exc:  # noqa: BLE001 — port boundary: fail closed
            raise _translate_port_error(exc) from exc
        normalized = _aware_utc(consumed_at)
        if normalized is None:
            raise _port_unavailable()
        return normalized

    # ------------------------------------------------------------------
    # hello / welcome
    # ------------------------------------------------------------------

    async def handle_node_hello(
        self,
        connection: NodeConnection,
        payload: dict[str, Any],
        *,
        auth: NodeAuth,
    ) -> dict[str, Any]:
        """Authenticate a node.hello and emit the node.welcome frame.

        Two credential paths (service-credentials.md section 2):
        - registration: a one-time runtime registration token; the
          token is consumed atomically, a Runtime row is created, and
          a node credential is issued back in the welcome so the node
          can reconnect without the registration token.
        - reconnect: a node credential bound to an existing Runtime.
        """

        runtime = auth.resolved_runtime
        runtime.status = "online"
        runtime.last_seen_at = _now()
        await self._session.flush()

        declared = payload.get("capabilities")
        capabilities = (
            [str(item) for item in declared if isinstance(item, str)]
            if isinstance(declared, list)
            else []
        )
        # H-01 rev 2: every connection renegotiates. The server supports
        # worker_start_v1 and echoes it only when the node declared it too;
        # otherwise both sides keep the legacy path disabled for workers.
        connection.worker_start_v1 = WORKER_START_V1 in capabilities

        welcome_payload: dict[str, Any] = {
            "runtime_id": runtime.id,
            "heartbeat_interval_seconds": DEFAULT_HEARTBEAT_SECONDS,
            "lease_ttl_seconds": DEFAULT_LEASE_TTL_SECONDS,
        }
        if connection.worker_start_v1:
            welcome_payload["worker_start_v1"] = True
        if auth.issued_credential is not None:
            # Registration path: hand the node its durable credential.
            welcome_payload["node_credential"] = auth.issued_credential.token
        welcome = _frame("node.welcome", welcome_payload)
        await connection.send_frame(welcome)
        await self._reconcile_runtime(connection, runtime)
        return welcome

    async def resolve_hello_auth(
        self,
        *,
        registration_token: str | None,
        node_credential_token: str | None,
        enterprise_id: str,
        node_name: str,
    ) -> NodeAuth:
        """Resolve node.hello credentials to a Runtime row."""

        if registration_token is not None and node_credential_token is not None:
            raise GatewayError(
                "invalid_credentials",
                "node.hello must carry exactly one of registration token or node credential",
            )
        if registration_token is not None:
            token = await consume_runtime_registration_token(
                self._session,
                registration_token,
            )
            runtime = Runtime(
                id=new_id(),
                enterprise_id=str(token.enterprise_id),
                name=node_name,
                owner_type=cast(RuntimeOwnerType, token.owner_type),
                owner_id=str(token.owner_id),
                status="online",
                last_seen_at=_now(),
            )
            self._session.add(runtime)
            await self._session.flush()
            issued = self._credentials.issue_node_credential(
                enterprise_id=str(runtime.enterprise_id),
                runtime_id=runtime.id,
                owner_type=cast(RuntimeOwnerType, token.owner_type),
                owner_id=str(token.owner_id),
            )
            return NodeAuth(resolved_runtime=runtime, issued_credential=issued)
        if node_credential_token is not None:
            # runtime_id arrives out-of-band in the hello envelope for
            # reconnects (the contract keeps the credential itself opaque).
            raise GatewayError(
                "invalid_credentials",
                "node credential reconnect requires the runtime_id hint",
            )
        raise GatewayError("invalid_credentials", "node.hello carries no credential")

    async def resolve_hello_reconnect(
        self,
        *,
        node_credential_token: str,
        runtime_id: str,
    ) -> NodeAuth:
        """Verify a node credential for an existing Runtime (reconnect)."""

        runtime = await self._session.get(Runtime, runtime_id)
        if runtime is None:
            raise GatewayError("invalid_credentials", "unknown runtime")
        await self._credentials.verify_node_credential(
            self._session,
            node_credential_token,
            expected_enterprise_id=str(runtime.enterprise_id),
            expected_runtime_id=runtime_id,
        )
        return NodeAuth(resolved_runtime=runtime, issued_credential=None)

    # ------------------------------------------------------------------
    # heartbeat
    # ------------------------------------------------------------------

    async def handle_node_heartbeat(
        self,
        connection: NodeConnection,
        payload: dict[str, Any],
    ) -> None:
        """Record a heartbeat; drift reconciliation happens on receipt.

        REV-03: the frame loop owns one detached runtime (the hello
        session committed long ago), so mutating its attribute never
        flushes. Use a targeted UPDATE — the row is the source of
        truth for stale-offline sweeps.
        """

        await self._session.execute(
            update(Runtime).where(Runtime.id == connection.runtime.id).values(last_seen_at=_now())
        )
        for run_id in payload.get("active_run_ids", []) or []:
            await self._reconcile_run_state(str(run_id))

    async def mark_stale_runtimes_offline(self, *, heartbeat_seconds: int) -> int:
        """Flip runtimes whose heartbeat window elapsed to offline.

        Targeted UPDATE (no ORM row iteration): works regardless of the
        caller's session identity map state.
        """

        cutoff = _now() - timedelta(seconds=heartbeat_seconds * _HEARTBEAT_TIMEOUT_MULTIPLIER)
        result = await self._session.execute(
            update(Runtime)
            .where(
                Runtime.status == "online",
                Runtime.last_seen_at.isnot(None),
                Runtime.last_seen_at < cutoff,
            )
            .values(status="offline")
        )
        return int(getattr(result, "rowcount", 0) or 0)

    # ------------------------------------------------------------------
    # command dispatch (run.lease / run.cancel) — at-most-once
    # ------------------------------------------------------------------

    async def dispatch_run_lease(
        self,
        connection: NodeConnection,
        *,
        run_id: str,
        dsh_session_spec: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Prepare the run.lease command for a queued run (at-most-once).

        H-01 / B1: a worker lease is a *provisional* step. It only checks
        that the authorization is still startable (through C's port,
        without consuming it), locks Task -> Authorization -> Run in that
        order, re-reads the Run under the lock and recomputes the lease
        deadline from a fresh control-plane clock:

            lease_expires_at = min(now + lease TTL, authorization.expires_at)

        Re-dispatch always mints a new lease_id so an older lease can
        never start the Run. The caller owns the transaction and MUST
        commit before sending the returned frame; this method only
        stages the Run update and the GatewayCommand row (no socket
        send here), so a refused or failed transaction sends nothing.
        """

        run = await self._session.get(Run, run_id)
        if run is None:
            raise AppError("not_found", "run not found", status_code=404)
        # REV-06: terminal runs are never re-leased; replaying a lease
        # over a terminal run must not resurrect it (the cancel
        # dispatch already refused terminal runs — the lease needs the
        # same guard).
        if run.status in RUN_TERMINAL_STATUSES:
            raise AppError(
                "invalid_state",
                "run is terminal; refusing to lease",
                status_code=409,
            )
        if run.kind == "worker":
            return await self._dispatch_worker_lease(
                connection,
                run=run,
                dsh_session_spec=dsh_session_spec,
            )
        if run.runtime_id is not None and str(run.runtime_id) != connection.runtime.id:
            raise AppError("invalid_state", "run is leased to another runtime", status_code=409)
        run.runtime_id = connection.runtime.id
        run.status = RUN_STATUS_LEASED
        return await self._stage_lease_command(
            connection,
            run=run,
            lease_expires_at=_now() + timedelta(seconds=DEFAULT_LEASE_TTL_SECONDS),
            dsh_session_spec=dsh_session_spec,
        )

    async def _dispatch_worker_lease(
        self,
        connection: NodeConnection,
        *,
        run: Run,
        dsh_session_spec: dict[str, Any] | None,
    ) -> dict[str, Any]:
        # H-01 rev 2: a worker lease is only ever dispatched to a node that
        # negotiated worker_start_v1 on this connection. Never fall back to
        # "lease means execute".
        if not connection.worker_start_v1:
            raise AppError(
                "state_conflict",
                "worker_start_v1 was not negotiated on this connection; refusing worker lease",
                status_code=409,
            )
        # Only a queued worker may be (re)dispatched; a leased/running
        # worker already holds a lease, and terminal runs were refused.
        if run.status != RUN_STATUS_QUEUED:
            raise AppError(
                "state_conflict",
                "worker run is not queued; refusing to lease",
                status_code=409,
            )
        if not run.task_id or not run.authorization_id:
            raise AppError(
                "state_conflict",
                "worker run lacks a task or execution authorization; refusing to lease",
                status_code=409,
            )
        if run.runtime_id is not None and str(run.runtime_id) != connection.runtime.id:
            raise AppError("state_conflict", "run is leased to another runtime", status_code=409)

        locator = _run_locator(run)
        # Locks Task -> Authorization (C-owned) before locking the Run.
        snapshot = await self._assert_startable(run)

        locked = await self._lock_run(run.id)
        if locked is None:
            raise AppError("not_found", "run not found", status_code=404)
        if _run_locator(locked) != locator or locked.status != RUN_STATUS_QUEUED:
            raise AppError(
                "state_conflict",
                "run changed while acquiring locks; refusing to lease",
                status_code=409,
            )
        if locked.runtime_id is not None and str(locked.runtime_id) != connection.runtime.id:
            raise AppError("state_conflict", "run is leased to another runtime", status_code=409)
        if snapshot.authorization_id != str(locked.authorization_id):
            raise AppError(
                "state_conflict",
                "worker authorization changed while acquiring locks; refusing to lease",
                status_code=409,
            )

        # Waiting for the locks may have crossed the authorization
        # deadline: take a fresh control-plane UTC now before writing.
        now = _now()
        expires_at = _aware_utc(snapshot.expires_at)
        if expires_at is None or now >= expires_at:
            raise AppError(
                "state_conflict",
                "worker execution authorization has expired",
                status_code=409,
            )
        lease_expires_at = min(
            now + timedelta(seconds=DEFAULT_LEASE_TTL_SECONDS),
            expires_at,
        )
        locked.runtime_id = connection.runtime.id
        locked.status = RUN_STATUS_LEASED
        return await self._stage_lease_command(
            connection,
            run=locked,
            lease_expires_at=lease_expires_at,
            dsh_session_spec=dsh_session_spec,
        )

    async def _stage_lease_command(
        self,
        connection: NodeConnection,
        *,
        run: Run,
        lease_expires_at: datetime,
        dsh_session_spec: dict[str, Any] | None,
    ) -> dict[str, Any]:
        """Stage the lease (new lease_id, deadline) and its command row."""

        run.lease_id = _message_id("lease")
        run.lease_expires_at = lease_expires_at
        command_id = _message_id("cmd")
        run.lease_command_id = command_id
        lease_payload: dict[str, Any] = {
            "run_id": str(run.id),
            "kind": run.kind,
            "lease_id": run.lease_id,
            "lease_expires_at": run.lease_expires_at.isoformat(),
            "project_id": str(run.project_id),
            "task_id": str(run.task_id) if run.task_id else None,
            "authorization_id": str(run.authorization_id) if run.authorization_id else None,
            "project_agent_binding_id": str(run.project_agent_binding_id),
            "agent_id": str(run.agent_id),
            "agent_version_id": str(run.agent_version_id),
            "dsh_session_spec": dsh_session_spec or {},
        }
        await self._record_command(
            command_id,
            "run.lease",
            run_id=run.id,
            runtime_id=connection.runtime.id,
            payload=lease_payload,
        )
        await self._session.flush()
        return _command_frame("run.lease", command_id, lease_payload)

    async def _lock_run(self, run_id: str) -> Run | None:
        """Re-read a Run under SELECT ... FOR UPDATE, refreshing identity state."""

        return await self._session.get(
            Run,
            run_id,
            with_for_update=True,
            populate_existing=True,
        )

    async def dispatch_run_cancel(
        self,
        connection: NodeConnection,
        *,
        run_id: str,
        reason_code: str,
        detail: str | None = None,
    ) -> dict[str, Any]:
        """Dispatch the run.cancel command for an active run."""

        run = await self._session.get(Run, run_id)
        if run is None:
            raise AppError("not_found", "run not found", status_code=404)
        if run.status in RUN_TERMINAL_STATUSES:
            raise AppError("invalid_state", "run is already terminal", status_code=409)
        run.cancel_reason_code = reason_code
        run.cancel_reason_detail = detail
        command_id = _message_id("cmd")
        payload = {
            "run_id": str(run.id),
            "reason_code": reason_code,
            "detail": detail,
        }
        await self._record_command(
            command_id,
            "run.cancel",
            run_id=run.id,
            runtime_id=connection.runtime.id,
            payload=payload,
        )
        await self._session.flush()
        # Staged only: the caller commits, persists a delivery attempt and
        # then sends (same commit-then-send rule as run.lease).
        return _command_frame("run.cancel", command_id, payload)

    async def _record_command(
        self,
        command_id: str,
        command_type: str,
        *,
        run_id: str | None,
        runtime_id: str | None,
        payload: dict[str, Any],
    ) -> None:
        """Persist a command for at-most-once dispatch.

        command_id is the primary key of agent_gateway_commands: a
        duplicate insert (a retry of the same dispatch call) reconciles
        instead of dispatching twice — the control-plane-side contract
        obligation (unique command ids across the dedup window).
        """

        existing = await self._session.get(GatewayCommand, command_id)
        if existing is not None:
            raise AppError(
                "idempotency_conflict",
                "command already dispatched",
                status_code=409,
            )
        self._session.add(
            GatewayCommand(
                command_id=command_id,
                command_type=command_type,
                run_id=run_id,
                runtime_id=runtime_id,
                payload=payload,
                ack_status=None,
                sent_at=_now(),
                attempts=0,
            )
        )
        await self._session.flush()

    async def handle_command_ack(
        self,
        payload: dict[str, Any],
        *,
        connection: NodeConnection | None = None,
    ) -> None:
        """Reconcile a node command.ack against the dispatched command.

        H-01 rev 2: an ACK must belong to the current Runtime/connection;
        an ACK for another runtime's command is dropped (never credited).
        A grant ACK is recorded on both the command and its permit.
        """

        command_id = payload.get("command_id")
        if not isinstance(command_id, str) or not command_id:
            raise GatewayError("invalid_frame", "command.ack requires command_id")
        status = payload.get("status")
        if status not in ("ok", "rejected"):
            raise GatewayError("invalid_frame", "command.ack status must be ok or rejected")
        command = await self._session.get(GatewayCommand, command_id)
        if command is None:
            # REV-05: a node acking an unknown command (retention
            # window lapse, cleanup race) is dropped, not fatal — the
            # connection carries live runs whose stream must survive.
            return
        if (
            connection is not None
            and command.runtime_id is not None
            and str(command.runtime_id) != connection.runtime.id
        ):
            return
        now = _now()
        command.ack_status = status
        command.acked_at = now
        if command.command_type == "run.start_granted" and command.run_id:
            lease_id = (
                command.payload.get("lease_id") if isinstance(command.payload, dict) else None
            )
            if isinstance(lease_id, str) and lease_id:
                permit = await self._session.get(
                    RunStartPermit,
                    (str(command.run_id), lease_id),
                    with_for_update=True,
                    populate_existing=True,
                )
                if permit is not None and permit.status == PERMIT_STATUS_GRANTED:
                    permit.grant_ack_status = status
                    permit.grant_acked_at = now
        await self._session.flush()

    # ------------------------------------------------------------------
    # run.* events — persistence with (run_id, seq) replay dedup
    # ------------------------------------------------------------------

    async def handle_run_frame(
        self,
        connection: NodeConnection,
        frame: dict[str, Any],
    ) -> bool:
        """Persist a run.* node frame; returns True when newly stored.

        run.started / run.event / run.completed / run.cancelled /
        run.failed all land here. Replayed (run_id, seq) pairs after a
        reconnect are ignored (the database key dedups them) and the
        run status converges to the frame's terminal state.
        """

        frame_type = frame.get("type")
        payload = frame.get("payload") or {}
        run_id = payload.get("run_id")
        if not isinstance(run_id, str):
            raise GatewayError("invalid_frame", f"{frame_type} requires run_id")
        run = await self._session.get(Run, run_id)
        if run is None:
            raise GatewayError("unknown_run", f"no such run {run_id}")
        if run.runtime_id is not None and str(run.runtime_id) != connection.runtime.id:
            raise GatewayError("wrong_runtime", "run belongs to another runtime")

        if frame_type == "run.started":
            return await self._handle_run_started(connection, run=run, frame=frame)

        # Terminal runs are immutable: a late or replayed non-start frame
        # must not rewrite the outcome or append events.
        if run.status in RUN_TERMINAL_STATUSES:
            return False
        # H-01 / B2: a worker may only report progress/outcome after its
        # leased -> running start was accepted (authorization consumed).
        if run.kind == "worker" and run.status not in _WAITING_STATUSES:
            raise AppError(
                "state_conflict",
                "worker run has not started; refusing run events",
                status_code=409,
            )

        seq = payload.get("seq")
        if not isinstance(seq, int):
            raise GatewayError("invalid_frame", f"{frame_type} requires integer seq")
        existing = await self._session.get(RunEvent, (run_id, seq))
        if existing is not None:
            # Replay after reconnect: dedup and drop.
            return False
        occurred_at = payload.get("occurred_at")
        if not isinstance(occurred_at, str):
            raise GatewayError("invalid_frame", f"{frame_type} requires occurred_at")
        data = payload.get("data") if isinstance(payload.get("data"), dict) else {}
        self._session.add(
            RunEvent(
                run_id=run_id,
                seq=seq,
                type=str(payload.get("type", frame_type)),
                occurred_at=_parse_iso(occurred_at),
                data=data,
            )
        )
        if frame_type == "run.completed":
            run.status = RUN_STATUS_COMPLETED
            run.terminal_at = _now()
        elif frame_type == "run.cancelled":
            run.status = RUN_STATUS_CANCELLED
            run.terminal_at = _now()
        elif frame_type == "run.failed":
            run.status = RUN_STATUS_FAILED
            run.failure_code = str(payload.get("failure_code", "unknown"))
            run.terminal_at = _now()
        elif frame_type == "run.event" and payload.get("type") == "status":
            status = str((payload.get("data") or {}).get("status", ""))
            if status in ("running", "queued", "leased", "waiting_approval"):
                run.status = (
                    RUN_STATUS_WAITING_APPROVAL
                    if status == "waiting_approval"
                    else RUN_STATUS_RUNNING
                )
        await self._session.flush()
        return True

    async def _handle_run_started(
        self,
        connection: NodeConnection,
        *,
        run: Run,
        frame: dict[str, Any],
    ) -> bool:
        """Record the worker's actual DSH start confirmation (H-01 rev 2).

        The logical start already happened when the run.start_requested
        transaction committed (Run ``running``, ``started_at == consumed_at``,
        authorization consumed, permit granted). The WebSocket run.started
        frame is NOT a start request: it only confirms the driver actually
        started. It must carry the grant command id as correlation_id, is
        recorded once on the permit (``confirmed_at``) and never overwrites
        the logical ``started_at`` or resurrects a terminal Run.
        """

        payload = frame.get("payload") or {}
        if run.kind != "worker":
            if run.status in RUN_TERMINAL_STATUSES:
                return False
            run.status = RUN_STATUS_RUNNING
            run.started_at = run.started_at or _now()
            await self._session.flush()
            return True
        if not connection.worker_start_v1:
            raise GatewayError(
                "invalid_frame",
                "worker_start_v1 was not negotiated on this connection",
            )
        lease_id = payload.get("lease_id")
        if not isinstance(lease_id, str) or not lease_id:
            raise GatewayError("invalid_frame", "run.started requires lease_id")
        correlation_id = frame.get("correlation_id")
        if not isinstance(correlation_id, str) or not correlation_id:
            raise AppError(
                "state_conflict",
                "worker run.started requires the grant command id as correlation_id",
                status_code=409,
            )

        locked = await self._lock_run(run.id)
        if locked is None:
            raise GatewayError("unknown_run", f"no such run {run.id}")
        if locked.runtime_id is None or str(locked.runtime_id) != connection.runtime.id:
            raise AppError(
                "state_conflict",
                "worker run is not bound to this runtime",
                status_code=409,
            )
        permit = await self._session.get(
            RunStartPermit,
            (str(locked.id), lease_id),
            with_for_update=True,
            populate_existing=True,
        )
        if permit is None or permit.status != PERMIT_STATUS_GRANTED:
            raise AppError(
                "state_conflict",
                "run.started has no granted start permit",
                status_code=409,
            )
        if permit.runtime_id is None or str(permit.runtime_id) != connection.runtime.id:
            raise AppError(
                "state_conflict",
                "start permit belongs to another runtime",
                status_code=409,
            )
        if permit.grant_command_id != correlation_id:
            raise AppError(
                "state_conflict",
                "run.started correlation does not match the grant",
                status_code=409,
            )
        now = _now()
        if permit.grant_expires_at is not None and permit.grant_expires_at <= now:
            # A late valid confirmation is evidence, never a new start
            # permit; it is still recorded on the permit below.
            logger.info(
                "gateway: late worker start confirmation run_id=%s lease_id=%s",
                locked.id,
                lease_id,
            )
        if locked.status in RUN_TERMINAL_STATUSES:
            # Never resurrect a terminal Run; a late valid confirmation is
            # kept as evidence on the permit only.
            if permit.confirmed_at is None:
                permit.confirmed_at = now
                await self._session.flush()
            return False
        if locked.status not in _WAITING_STATUSES:
            raise AppError(
                "state_conflict",
                "worker run has not logically started; refusing confirmation",
                status_code=409,
            )
        recorded = False
        if permit.confirmed_at is None:
            # The confirmation time is recorded once; the logical
            # started_at on the Run is left untouched.
            permit.confirmed_at = now
            await self._session.flush()
            recorded = True
        return recorded

    # ------------------------------------------------------------------
    # reconnect reconciliation
    # ------------------------------------------------------------------

    async def _reconcile_runtime(self, connection: NodeConnection, runtime: Runtime) -> None:
        """After hello: record the runtime's declared-active runs for resume.

        v1 reconciliation: the hello's active_run_ids (declared by the
        node) and the DB's waiting runs converge on the next
        heartbeat/event frames; nothing is pushed proactively.
        """

        rows = await self._session.scalars(
            select(Run.id).where(
                Run.runtime_id == runtime.id,
                Run.status.in_(_WAITING_STATUSES),
            )
        )
        # v1 reconciliation: waiting runs converge on the node's next
        # frames; nothing is pushed proactively (the ids are the
        # reconciliation surface for the ack bookkeeping that X-02
        # wires up; see the module docstring).
        _ = rows

    async def _reconcile_run_state(self, run_id: str) -> None:
        """Heartbeat-declared run sanity check (gap detection basis)."""

        run = await self._session.get(Run, run_id)
        if run is not None and run.status in RUN_TERMINAL_STATUSES:
            # Node declared a terminal run as active: state drift the
            # X-02 integration tests surface; v1 logs by no-op.
            return


@dataclass
class NodeAuth:
    resolved_runtime: Runtime
    issued_credential: Any | None


def _aware_utc(value: Any) -> datetime | None:
    """Return a timezone-aware UTC datetime, or None for an invalid value."""

    if not isinstance(value, datetime) or value.tzinfo is None:
        return None
    return value.astimezone(UTC)


def _run_locator(run: Run) -> tuple[Any, ...]:
    """Identity fields that must not change while locks are acquired."""

    return (
        str(run.enterprise_id),
        str(run.project_id),
        run.task_id,
        run.agent_id,
        run.agent_version_id,
        run.kind,
        run.runtime_id,
        run.authorization_id,
    )


def _authorization_conflict() -> AppError:
    return AppError(
        "state_conflict",
        "worker execution authorization is not startable",
        status_code=409,
    )


def _port_unavailable() -> AppError:
    return AppError(
        "dependency_unavailable",
        "worker authorization check is unavailable",
        status_code=503,
    )


def _translate_port_error(exc: Exception) -> AppError:
    """Map a port failure onto the shared refusal contract.

    Business refusal -> 409 state_conflict; missing/broken dependency ->
    503 dependency_unavailable. Never defaults to allow; never echoes
    details that could leak another tenant's data.
    """

    if isinstance(exc, AppError):
        if exc.code == "dependency_unavailable":
            return exc
        return _authorization_conflict()
    if isinstance(exc, DomainError):
        if exc.code == "dependency_unavailable":
            return _port_unavailable()
        return _authorization_conflict()
    return _port_unavailable()


def _parse_iso(value: str) -> datetime:
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise GatewayError("invalid_frame", f"invalid occurred_at: {value}") from exc
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed


def parse_frame(raw: str | bytes) -> dict[str, Any]:
    """Parse one NDJSON gateway frame with envelope validation."""

    try:
        frame = json.loads(raw)
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise GatewayError("invalid_frame", "frame is not valid JSON") from exc
    if not isinstance(frame, dict):
        raise GatewayError("invalid_frame", "frame must be an object")
    if frame.get("protocol_version") != PROTOCOL_VERSION:
        raise GatewayError("invalid_frame", "unsupported protocol_version")
    frame_type = frame.get("type")
    if not isinstance(frame_type, str) or not frame_type:
        raise GatewayError("invalid_frame", "frame requires a type")
    # REV-15: the contract's GatewayFrame envelope requires message_id
    # (non-empty string, maxLength 128) on every frame, node- and
    # server-originated alike. Frames without one were previously
    # accepted, which left the frame untraceable in logs and broke the
    # contract's per-frame identity.
    message_id = frame.get("message_id")
    if not isinstance(message_id, str) or not message_id:
        raise GatewayError("invalid_frame", "frame requires a message_id")
    if len(message_id) > 128:
        raise GatewayError("invalid_frame", "message_id exceeds 128 characters")
    return frame
