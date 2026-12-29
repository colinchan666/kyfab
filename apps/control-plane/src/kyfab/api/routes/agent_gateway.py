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

import contextlib
import logging
from typing import Annotated, Any

from fastapi import APIRouter, Body, Request, WebSocket, WebSocketDisconnect

from kyfab.api.errors import AppError
from kyfab.core.database import Database
from kyfab.modules.agent.gateway import (
    GatewayError,
    GatewayService,
    NodeConnection,
    parse_frame,
)
from kyfab.modules.agent.models import Run, Runtime
from kyfab.modules.agent.registry import get_registry
from kyfab.modules.iam.service_credentials import ServiceCredentialService
from kyfab.modules.messaging.service import dispatch_message_deliver, handle_message_send

logger = logging.getLogger(__name__)

router = APIRouter(tags=["agent-gateway"])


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
            service = GatewayService(session, credentials)
            registration_token = _optional_str(payload.get("registration_token"))
            node_credential = _optional_str(payload.get("node_credential"))
            runtime_hint = _optional_str(payload.get("runtime_id"))
            if node_credential is not None and runtime_hint is not None:
                auth = await service.resolve_hello_reconnect(
                    node_credential_token=node_credential,
                    runtime_id=runtime_hint,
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
            registry.register(str(runtime.id), websocket)

        await _frame_loop(websocket, database, credentials, runtime)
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
) -> None:
    """Process node frames until disconnect.

    Each frame runs in its own session/transaction: event persistence,
    acks, and heartbeat updates commit independently so one bad frame
    cannot roll back the stream before it.
    """

    while True:
        raw = await websocket.receive_text()
        frame = parse_frame(raw)
        frame_type = frame.get("type")
        payload = frame.get("payload") or {}
        async with database.session_factory() as session:
            service = GatewayService(session, credentials)
            connection = NodeConnection(
                runtime=runtime,
                credential_service=credentials,
                send_json=lambda f: websocket.send_json(f),
            )
            if frame_type == "node.heartbeat":
                await service.handle_node_heartbeat(connection, payload)
            elif frame_type == "command.ack":
                await service.handle_command_ack(payload)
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
            elif frame_type in ("node.hello", "node.welcome"):
                raise GatewayError("invalid_frame", f"{frame_type} is not valid mid-stream")
            else:
                # Unknown node-originated frame types: ignore for forward
                # compatibility.
                logger.info("gateway: ignoring node frame type %s", frame_type)
            await session.commit()


async def _receive_hello(websocket: WebSocket) -> str:
    """Read the first frame; treat an immediate disconnect as refusal."""

    try:
        return await websocket.receive_text()
    except WebSocketDisconnect as exc:
        raise GatewayError("invalid_credentials", "connection closed before hello") from exc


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


@router.post(
    "/agent-gateway/dispatch/run-lease",
    operation_id="dispatchRunLease",
)
async def dispatch_run_lease_endpoint(
    request: Request,
    payload: Annotated[dict[str, Any], Body(...)],
) -> dict[str, Any]:
    """Dispatch a run.lease to the run's connected node (driver entry).

    Gated to non-production environments: this is the X-02/B-10
    integration driver, not a public run-creation surface (there is
    deliberately none). The run must already exist in agent.runs and
    carry an authorization for worker kind — the
    zero-unauthorized-run guard. The dispatch reuses the live
    connection registry; the GatewayService validates and records the
    command, and the frame goes out on the connected WebSocket.
    """
    assert request is not None
    settings = request.app.state.settings
    if settings.environment == "production":
        raise AppError("not_found", "Resource not found", status_code=404)
    run_id = payload.get("run_id")
    if not isinstance(run_id, str) or not run_id:
        raise AppError("invalid_state", "run_id required", status_code=422)
    database: Database = request.app.state.infrastructure.database
    registry = get_registry(request.app)
    async with database.session_factory() as session:
        run = await session.get(Run, run_id)
        if run is None or run.runtime_id is None:
            raise AppError("not_found", "run not found", status_code=404)
        runtime = await session.get(Runtime, str(run.runtime_id))
        if runtime is None:
            raise AppError("not_found", "runtime not found", status_code=404)
        websocket = registry.get(str(runtime.id))
        if websocket is None:
            raise AppError("invalid_state", "node not connected", status_code=409)
        credentials = ServiceCredentialService(settings)
        service = GatewayService(session, credentials)

        async def send_json(frame: dict[str, Any]) -> None:
            await websocket.send_json(frame)

        connection = NodeConnection(
            runtime=runtime,
            credential_service=credentials,
            send_json=send_json,
        )
        frame = await service.dispatch_run_lease(
            connection,
            run_id=run_id,
            dsh_session_spec=payload.get("dsh_session_spec")
            if isinstance(payload.get("dsh_session_spec"), dict)
            else None,
        )
        await session.commit()
        return {"dispatched": True, "command_id": frame.get("command_id")}


@router.post(
    "/agent-gateway/dispatch/run-cancel",
    operation_id="dispatchRunCancel",
)
async def dispatch_run_cancel_endpoint(
    request: Request,
    payload: Annotated[dict[str, Any], Body(...)],
) -> dict[str, Any]:
    """Dispatch a run.cancel to the run's connected node (driver entry).

    Same gating and registry reuse as the lease dispatch: non-local
    environments get a 404; the run must be active (non-terminal) and
    its node connected.
    """

    settings = request.app.state.settings
    if settings.environment == "production":
        raise AppError("not_found", "Resource not found", status_code=404)
    run_id = payload.get("run_id")
    if not isinstance(run_id, str) or not run_id:
        raise AppError("invalid_state", "run_id required", status_code=422)
    reason_code = payload.get("reason_code")
    if not isinstance(reason_code, str) or not reason_code:
        reason_code = "owner_abort"
    detail = payload.get("detail") if isinstance(payload.get("detail"), str) else None
    database: Database = request.app.state.infrastructure.database
    registry = get_registry(request.app)
    async with database.session_factory() as session:
        run = await session.get(Run, run_id)
        if run is None or run.runtime_id is None:
            raise AppError("not_found", "run not found", status_code=404)
        runtime = await session.get(Runtime, str(run.runtime_id))
        if runtime is None:
            raise AppError("not_found", "runtime not found", status_code=404)
        websocket = registry.get(str(runtime.id))
        if websocket is None:
            raise AppError("invalid_state", "node not connected", status_code=409)
        credentials = ServiceCredentialService(settings)
        service = GatewayService(session, credentials)

        async def send_json(frame: dict[str, Any]) -> None:
            await websocket.send_json(frame)

        connection = NodeConnection(
            runtime=runtime,
            credential_service=credentials,
            send_json=send_json,
        )
        frame = await service.dispatch_run_cancel(
            connection,
            run_id=run_id,
            reason_code=reason_code,
            detail=detail,
        )
        await session.commit()
        return {"dispatched": True, "command_id": frame.get("command_id")}


@router.post(
    "/agent-gateway/dispatch/message-deliver",
    operation_id="dispatchMessageDeliver",
)
async def dispatch_message_deliver_endpoint(
    request: Request,
    payload: Annotated[dict[str, Any], Body(...)],
) -> dict[str, Any]:
    """Dispatch a message.deliver to a connected node (driver entry).

    B-13 minimal: records the delivery command, marks the message
    delivered, and (when the recipient node is connected) sends the
    frame on its live WebSocket. Gated to non-production environments
    like the other driver entries.
    """

    settings = request.app.state.settings
    if settings.environment == "production":
        raise AppError("not_found", "Resource not found", status_code=404)
    message_id = payload.get("message_id")
    if not isinstance(message_id, str) or not message_id:
        raise AppError("invalid_state", "message_id required", status_code=422)
    database: Database = request.app.state.infrastructure.database
    registry = get_registry(request.app)
    async with database.session_factory() as session:
        credentials = ServiceCredentialService(settings)

        async def send_json(frame: dict[str, Any]) -> None:
            # The recipient's node: with B-03 binding tables this maps
            # the recipient agent to its runtime; until then the driver
            # passes runtime_id explicitly.
            runtime_id = payload.get("runtime_id")
            websocket = registry.get(str(runtime_id)) if isinstance(runtime_id, str) else None
            if websocket is not None:
                await websocket.send_json(frame)

        connection = NodeConnection(
            runtime=Runtime(id="driver-entry"),  # placeholder; service checks none
            credential_service=credentials,
            send_json=send_json,
        )
        frame = await dispatch_message_deliver(session, connection, message_id=message_id)
        await session.commit()
        if frame is None:
            return {"dispatched": False, "reason": "already delivered"}
        return {"dispatched": True, "command_id": frame.get("command_id")}
