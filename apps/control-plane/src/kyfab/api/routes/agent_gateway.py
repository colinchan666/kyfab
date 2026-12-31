"""B-04 Agent Gateway WebSocket route at /api/v1/agent-gateway.

Node-initiated, authenticated with a runtime registration token or a
node credential carried on the node.hello frame (the contract puts the
credential in the hello handshake, not an HTTP header: the WS upgrade
carries no user session). Only the node's outbound connection is
accepted; the control plane never dials out. Every send/receive is a
JSON frame per the B-19 Gateway*Payload schemas.

The socket loop cannot use request-scoped FastAPI dependencies (the
WS handshake has no request DI graph), so each frame opens its own
session from the app infrastructure's session factory — the same
pattern the integration tests use.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from typing import Annotated, Any

from fastapi import APIRouter, Body, Depends, Request, WebSocket, WebSocketDisconnect
from sqlalchemy.exc import IntegrityError

from kyfab.api.dependencies import get_current_principal
from kyfab.api.errors import AppError
from kyfab.core.database import Database
from kyfab.modules.agent.gateway import (
    GatewayError,
    GatewayService,
    NodeConnection,
    parse_frame,
)
from kyfab.modules.agent.models import Run, Runtime
from kyfab.modules.agent.registry import build_registry_notifier, get_registry
from kyfab.modules.agent.worker_start import (
    WorkerStartCoordinator,
    WorkerStartReconciler,
    persist_attempt_and_send,
)
from kyfab.modules.iam.service import AuthPrincipal
from kyfab.modules.iam.service_credentials import ServiceCredentialService
from kyfab.modules.messaging.service import dispatch_message_deliver, handle_message_send
from kyfab.modules.work.worker_ports import WorkerAuthorizationPort

logger = logging.getLogger(__name__)

router = APIRouter(tags=["agent-gateway"])


def _worker_authorizations(app: Any) -> WorkerAuthorizationPort | None:
    """The app-assembled C-owned authorization port (None -> fail closed)."""

    port: WorkerAuthorizationPort | None = getattr(app.state, "worker_authorization_port", None)
    return port


def _start_coordinator(app: Any, database: Database) -> WorkerStartCoordinator:
    coordinator: WorkerStartCoordinator | None = getattr(
        app.state, "worker_start_coordinator", None
    )
    if coordinator is not None:
        return coordinator
    return WorkerStartCoordinator(
        database.session_factory,
        _worker_authorizations(app),
        build_registry_notifier(app),
    )


@router.websocket("/agent-gateway")
async def agent_gateway(websocket: WebSocket) -> None:
    """Accept a node connection and run the frame loop to disconnect."""

    await websocket.accept()
    database: Database = websocket.app.state.infrastructure.database
    credentials = ServiceCredentialService(_settings(websocket))
    registry = get_registry(websocket.app)
    runtime: Any = None
    try:
        raw = await _receive_hello(websocket)
        hello = parse_frame(raw)
        payload = hello.get("payload") or {}
        if hello.get("type") != "node.hello":
            await _refuse(websocket, "expected node.hello as the first frame")
            return
        async with database.session_factory() as session:
            service = GatewayService(
                session,
                credentials,
                authorizations=_worker_authorizations(websocket.app),
            )
            registration_token = _optional_str(payload.get("registration_token"))
            node_credential = _optional_str(payload.get("node_credential"))
            runtime_hint = _optional_str(payload.get("runtime_id"))
            # REV-17: the contract requires exactly one credential
            # field; a hello carrying both (or a reconnect without
            # runtime_id) is refused here rather than silently
            # ignoring one of them.
            if registration_token is not None and node_credential is not None:
                raise GatewayError(
                    "invalid_credentials",
                    "node.hello carries both credential kinds; exactly one is required",
                )
            if node_credential is not None and runtime_hint is not None:
                auth = await service.resolve_hello_reconnect(
                    node_credential_token=node_credential,
                    runtime_id=runtime_hint,
                )
            elif node_credential is not None and runtime_hint is None:
                raise GatewayError(
                    "invalid_credentials",
                    "node.hello reconnect requires runtime_id with node_credential",
                )
            elif registration_token is not None:
                auth = await service.resolve_hello_auth(
                    registration_token=registration_token,
                    node_credential_token=None,
                    enterprise_id="",
                    node_name=str(payload.get("node_name") or "unnamed-node"),
                )
            else:
                raise GatewayError(
                    "invalid_credentials",
                    "node.hello carries no credential",
                )
            connection = NodeConnection(
                runtime=auth.resolved_runtime,
                credential_service=credentials,
                send_json=lambda frame: websocket.send_json(frame),
            )
            await service.handle_node_hello(connection, payload, auth=auth)
            await session.commit()
            runtime = auth.resolved_runtime
            worker_start_v1 = connection.worker_start_v1
            registry.register(str(runtime.id), websocket, worker_start_v1=worker_start_v1)

        await _frame_loop(
            websocket,
            database,
            credentials,
            runtime,
            worker_start_v1=worker_start_v1,
        )
    except WebSocketDisconnect:
        logger.info("gateway: node disconnected")
    except GatewayError as exc:
        logger.warning("gateway protocol error: %s: %s", exc.code, exc.message)
        await _refuse(websocket, exc.message)
    except Exception:  # noqa: BLE001 — socket boundary
        logger.exception("gateway: unexpected connection failure")
        await _refuse(websocket, "internal gateway error")
    finally:
        if runtime is not None:
            registry.unregister(str(runtime.id))
        await _mark_offline(database, runtime)


async def _frame_loop(
    websocket: WebSocket,
    database: Database,
    credentials: ServiceCredentialService,
    runtime: Any,
    *,
    worker_start_v1: bool = False,
) -> None:
    """Process node frames until disconnect.

    Each frame runs in its own session/transaction: event persistence,
    acks, and heartbeat updates commit independently so one bad frame
    cannot roll back the stream before it.

    REV-05: a malformed or unprocessable frame is dropped (logged) —
    it must NOT kill the connection: the node may have in-flight runs
    whose event stream would be severed. Only mid-stream hello/welcome
    (protocol confusion) refuse the connection.
    """

    limiter = _FrameRateLimiter(
        rate_per_second=_settings(websocket).gateway_frame_rate_per_second,
        burst=_settings(websocket).gateway_frame_burst,
    )
    while True:
        raw = await websocket.receive_text()
        # REV-18: a flooding connection is refused at the socket
        # boundary — this is an abuse guard, not a frame-level error.
        if not limiter.allow():
            raise GatewayError("rate_limited", "frame rate limit exceeded")
        try:
            frame = parse_frame(raw)
        except GatewayError as exc:
            # Envelope-level rejection (REV-15 message_id, bad JSON,
            # unsupported protocol_version): drop the frame, keep the
            # connection — in-flight runs must keep reporting.
            logger.info("gateway: dropping invalid frame (%s): %s", exc.code, exc.message)
            continue
        frame_type = frame.get("type")
        payload = frame.get("payload") or {}
        if frame_type in ("node.hello", "node.welcome"):
            raise GatewayError("invalid_frame", f"{frame_type} is not valid mid-stream")
        if frame_type == "run.start_requested":
            # H-01 rev 2: the start decision owns its own transactions
            # (commit before send; refusal rollback + persisted denial).
            coordinator = _start_coordinator(websocket.app, database)
            try:
                await coordinator.handle_request(
                    str(runtime.id),
                    worker_start_v1=worker_start_v1,
                    frame=frame,
                )
            except GatewayError as exc:
                logger.info(
                    "gateway: dropping %s frame (%s): %s",
                    frame_type,
                    exc.code,
                    exc.message,
                )
            continue
        async with database.session_factory() as session:
            service = GatewayService(
                session,
                credentials,
                authorizations=_worker_authorizations(websocket.app),
            )
            connection = NodeConnection(
                runtime=runtime,
                credential_service=credentials,
                send_json=lambda f: websocket.send_json(f),
                worker_start_v1=worker_start_v1,
            )
            try:
                if frame_type == "node.heartbeat":
                    await service.handle_node_heartbeat(connection, payload)
                elif frame_type == "command.ack":
                    await service.handle_command_ack(payload, connection=connection)
                elif frame_type == "message.send":
                    # B-13 minimal: persist the A2A message. message.send is
                    # a node frame, not a command (no command_id): the
                    # contract defines no ack frame for it; persistence is
                    # the side effect and message.deliver is the reply path.
                    await handle_message_send(session, connection, payload)
                elif frame_type in (
                    "run.started",
                    "run.event",
                    "run.completed",
                    "run.cancelled",
                    "run.failed",
                ):
                    await service.handle_run_frame(connection, frame)
                else:
                    # Unknown node-originated frame types: ignore for
                    # forward compatibility.
                    logger.info("gateway: ignoring node frame type %s", frame_type)
                await session.commit()
            except AppError as exc:
                # Frame-level refusal (invalid payload, unknown ack
                # target, ...): drop the frame, keep the connection.
                logger.info(
                    "gateway: dropping %s frame (%s): %s",
                    frame_type,
                    exc.code,
                    exc.message,
                )
            except ValueError as exc:
                # Dirty input surfaced as a raw ValueError (e.g. a
                # non-numeric protocol_version in message.send): treat
                # as an invalid frame, not a connection failure.
                logger.warning("gateway: invalid %s frame payload: %r", frame_type, exc)
            except IntegrityError as exc:
                # A persistence constraint raced (duplicate message_id,
                # ...): the row already exists — idempotent enough.
                logger.info("gateway: duplicate-persistence on %s frame: %s", frame_type, exc)
            except GatewayError:
                # Protocol-level frame errors still refuse (e.g. run
                # frames without a lease context): the connection
                # state is no longer trustworthy.
                raise


async def _receive_hello(websocket: WebSocket) -> str:
    """Read the first frame; treat an immediate disconnect as refusal.

    REV-18: the hello must arrive within the configured timeout — an
    accepted socket that never speaks would otherwise hold a registry
    slot and a connection slot indefinitely.
    """

    timeout = _settings(websocket).gateway_hello_timeout_seconds
    try:
        return await asyncio.wait_for(websocket.receive_text(), timeout=timeout)
    except WebSocketDisconnect as exc:
        raise GatewayError("invalid_credentials", "connection closed before hello") from exc
    except TimeoutError as exc:
        raise GatewayError("invalid_credentials", "node.hello not received in time") from exc


class _FrameRateLimiter:
    """Per-connection token bucket over inbound frames (REV-18)."""

    def __init__(self, rate_per_second: float, burst: int) -> None:
        self._rate = rate_per_second
        self._capacity = float(burst)
        self._tokens = float(burst)
        self._updated_at = time.monotonic()

    def allow(self) -> bool:
        now = time.monotonic()
        self._tokens = min(self._capacity, self._tokens + (now - self._updated_at) * self._rate)
        self._updated_at = now
        if self._tokens < 1.0:
            return False
        self._tokens -= 1.0
        return True


async def _refuse(websocket: WebSocket, reason: str) -> None:
    """Close a refused connection with a protocol close code."""

    with contextlib.suppress(RuntimeError):
        await websocket.close(code=4400, reason=reason[:100])


async def _mark_offline(database: Database, runtime: Any) -> None:
    """On disconnect, flip the runtime row offline (idempotent)."""

    runtime_id = getattr(runtime, "id", None)
    if runtime_id is None:
        return
    async with database.session_factory() as session:
        row = await session.get(Runtime, str(runtime_id))
        if row is not None and row.status == "online":
            row.status = "offline"
            await session.commit()


def _optional_str(value: Any) -> str | None:
    return value if isinstance(value, str) and value else None


def _settings(websocket: WebSocket) -> Any:
    return websocket.app.state.settings


# REV-04: the dispatch driver entries must not be open HTTP surfaces.
# They carry a user-token dependency AND are environment-gated to
# local/test only — staging is a trusted deployment environment
# (config validates real credentials there) and stays closed.
PrincipalDep = Annotated[AuthPrincipal, Depends(get_current_principal)]


def _require_driver_environment(request: Request) -> None:
    """The X-02/B-10 driver entries exist only in local/test."""

    settings = request.app.state.settings
    if settings.environment not in ("local", "test"):
        raise AppError("not_found", "Resource not found", status_code=404)


def _required_str(payload: dict[str, Any], key: str) -> str:
    value = payload.get(key)
    if not isinstance(value, str) or not value:
        raise AppError("invalid_state", f"{key} required", status_code=422)
    return value


def _live_socket(request: Request, runtime_id: str) -> WebSocket:
    registry = get_registry(request.app)
    websocket = registry.get(runtime_id)
    if websocket is None:
        raise AppError("invalid_state", "node not connected", status_code=409)
    return websocket


def _registry_sender(request: Request) -> Any:
    """send_json routing frames to a runtime's live socket (if any).

    The runtime id is read at send time so a driver-provided
    runtime_id (message.deliver, queued-run lease) resolves like a
    bound one; B-03's binding tables will own the mapping later.
    """

    registry = get_registry(request.app)

    async def send_json(frame: dict[str, Any], runtime_id: str | None = None) -> None:
        websocket = registry.get(str(runtime_id)) if runtime_id else None
        if websocket is not None:
            await websocket.send_json(frame)

    return send_json


@router.post(
    "/agent-gateway/dispatch/run-lease",
    operation_id="dispatchRunLease",
)
async def dispatch_run_lease_endpoint(
    request: Request,
    _principal: PrincipalDep,
    payload: Annotated[dict[str, Any], Body(...)],
) -> dict[str, Any]:
    """Dispatch a run.lease to the run's connected node (driver entry).

    Authenticated (user token) and gated to local/test (REV-04). The
    run must already exist in agent.runs and carry an authorization
    for worker kind — the zero-unauthorized-run guard. REV-07: a
    queued run (no runtime bound yet) is dispatched to the
    runtime_id the driver names; the service layer then performs the
    queued -> leased transition.
    """

    _require_driver_environment(request)
    run_id = _required_str(payload, "run_id")
    database: Database = request.app.state.infrastructure.database
    registry = get_registry(request.app)
    async with database.session_factory() as session:
        run = await session.get(Run, run_id)
        if run is None:
            raise AppError("not_found", "run not found", status_code=404)
        runtime_id = _optional_str(run.runtime_id) or _optional_str(payload.get("runtime_id"))
        if runtime_id is None:
            raise AppError("invalid_state", "run is queued; runtime_id required", status_code=422)
        runtime = await session.get(Runtime, runtime_id)
        if runtime is None:
            raise AppError("not_found", "runtime not found", status_code=404)
        if registry.get(runtime_id) is None:
            raise AppError("invalid_state", "node not connected", status_code=409)
        credentials = ServiceCredentialService(request.app.state.settings)
        service = GatewayService(
            session,
            credentials,
            authorizations=_worker_authorizations(request.app),
        )
        send_json = _registry_sender(request)

        async def sender(frame: dict[str, Any]) -> None:
            await send_json(frame, runtime_id)

        connection = NodeConnection(
            runtime=runtime,
            credential_service=credentials,
            send_json=sender,
            worker_start_v1=registry.worker_start_v1(runtime_id),
        )
        # H-01 rev 2: stage the Run update + command, commit, persist the
        # delivery attempt, and only then send the frame. A refusal or failed
        # commit sends nothing; a send failure after commit leaves an
        # "attempted, unknown" record for the recovery sweep.
        frame = await service.dispatch_run_lease(
            connection,
            run_id=run_id,
            dsh_session_spec=payload.get("dsh_session_spec")
            if isinstance(payload.get("dsh_session_spec"), dict)
            else None,
        )
        await session.commit()
        await persist_attempt_and_send(
            database.session_factory,
            build_registry_notifier(request.app),
            command_id=str(frame.get("command_id")),
            runtime_id=runtime_id,
            frame=frame,
        )
        return {"dispatched": True, "command_id": frame.get("command_id")}


@router.post(
    "/agent-gateway/dispatch/run-cancel",
    operation_id="dispatchRunCancel",
)
async def dispatch_run_cancel_endpoint(
    request: Request,
    _principal: PrincipalDep,
    payload: Annotated[dict[str, Any], Body(...)],
) -> dict[str, Any]:
    """Dispatch a run.cancel to the run's connected node (driver entry).

    Authenticated and gated like the lease entry; the run must be
    non-terminal (service layer refuses terminal runs) and its node
    connected.
    """

    _require_driver_environment(request)
    run_id = _required_str(payload, "run_id")
    database: Database = request.app.state.infrastructure.database
    registry = get_registry(request.app)
    async with database.session_factory() as session:
        run = await session.get(Run, run_id)
        if run is None or run.runtime_id is None:
            raise AppError("not_found", "run not found", status_code=404)
        runtime = await session.get(Runtime, str(run.runtime_id))
        if runtime is None:
            raise AppError("not_found", "runtime not found", status_code=404)
        if registry.get(str(run.runtime_id)) is None:
            raise AppError("invalid_state", "node not connected", status_code=409)
        reason_code = payload.get("reason_code")
        if not isinstance(reason_code, str) or not reason_code:
            reason_code = "owner_abort"
        detail = payload.get("detail") if isinstance(payload.get("detail"), str) else None
        credentials = ServiceCredentialService(request.app.state.settings)
        service = GatewayService(session, credentials)
        send_json = _registry_sender(request)

        async def sender(frame: dict[str, Any]) -> None:
            await send_json(frame, str(run.runtime_id))

        connection = NodeConnection(
            runtime=runtime,
            credential_service=credentials,
            send_json=sender,
        )
        frame = await service.dispatch_run_cancel(
            connection,
            run_id=run_id,
            reason_code=reason_code,
            detail=detail,
        )
        await session.commit()
        await persist_attempt_and_send(
            database.session_factory,
            build_registry_notifier(request.app),
            command_id=str(frame.get("command_id")),
            runtime_id=str(run.runtime_id),
            frame=frame,
        )
        return {"dispatched": True, "command_id": frame.get("command_id")}


@router.post(
    "/agent-gateway/dispatch/worker-start-reconcile",
    operation_id="reconcileWorkerStarts",
)
async def reconcile_worker_starts_endpoint(
    request: Request,
    _principal: PrincipalDep,
) -> dict[str, Any]:
    """Run one H-01 recovery sweep now (driver entry, local/test only)."""

    _require_driver_environment(request)
    reconciler: WorkerStartReconciler | None = getattr(
        request.app.state, "worker_start_reconciler", None
    )
    if reconciler is None:
        raise AppError(
            "dependency_unavailable",
            "worker start reconciler is not assembled",
            status_code=503,
        )
    report = await reconciler.reconcile_once()
    return report.as_dict()


@router.post(
    "/agent-gateway/dispatch/message-deliver",
    operation_id="dispatchMessageDeliver",
)
async def dispatch_message_deliver_endpoint(
    request: Request,
    _principal: PrincipalDep,
    payload: Annotated[dict[str, Any], Body(...)],
) -> dict[str, Any]:
    """Dispatch a message.deliver to a connected node (driver entry).

    Authenticated and gated like the other driver entries. B-13
    minimal: records the delivery command, marks the message
    delivered, and sends the frame on the recipient node's live
    WebSocket (the driver names the runtime; B-03 binding tables own
    the mapping later).
    """

    _require_driver_environment(request)
    message_id = _required_str(payload, "message_id")
    runtime_id = _optional_str(payload.get("runtime_id"))
    database: Database = request.app.state.infrastructure.database
    async with database.session_factory() as session:
        credentials = ServiceCredentialService(request.app.state.settings)
        registry = get_registry(request.app)

        async def sender(frame: dict[str, Any]) -> None:
            websocket = registry.get(str(runtime_id)) if runtime_id else None
            if websocket is not None:
                await websocket.send_json(frame)

        connection = NodeConnection(
            runtime=object.__new__(Runtime),  # stand-in, unread by the service
            credential_service=credentials,
            send_json=sender,
        )
        frame = await dispatch_message_deliver(session, connection, message_id=message_id)
        await session.commit()
        if frame is None:
            return {"dispatched": False, "reason": "already delivered"}
        return {"dispatched": True, "command_id": frame.get("command_id")}
