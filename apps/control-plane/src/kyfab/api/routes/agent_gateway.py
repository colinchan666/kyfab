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
from typing import Any

from fastapi import APIRouter, WebSocket, WebSocketDisconnect

from kyfab.core.database import Database
from kyfab.modules.agent.gateway import (
    GatewayError,
    GatewayService,
    NodeConnection,
    parse_frame,
)
from kyfab.modules.iam.service_credentials import ServiceCredentialService

logger = logging.getLogger(__name__)

router = APIRouter(tags=["agent-gateway"])


@router.websocket("/agent-gateway")
async def agent_gateway(websocket: WebSocket) -> None:
    """Accept a node connection and run the frame loop to disconnect."""

    await websocket.accept()
    database: Database = websocket.app.state.infrastructure.database
    credentials = ServiceCredentialService(_settings(websocket))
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
                # Unknown node-originated frame types (message.send is
                # B-13 minimal scope): ignore for forward compatibility.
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
    from kyfab.modules.agent.models import Runtime

    async with database.session_factory() as session:
        row = await session.get(Runtime, str(runtime_id))
        if row is not None and row.status == "online":
            row.status = "offline"
            await session.commit()


def _optional_str(value: Any) -> str | None:
    return value if isinstance(value, str) and value else None


def _settings(websocket: WebSocket) -> Any:
    return websocket.app.state.settings
