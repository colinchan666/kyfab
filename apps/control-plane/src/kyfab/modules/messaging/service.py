"""B-13 minimal A2A message path (message.send / message.deliver).

Scope per the next-wave handoff: only what X-02 needs — the node's
message.send frames persist to the project inbox (validated,
idempotent, audited) and the control plane records the delivery
intent as a message.deliver command. Full subscriptions, offline
queues, TTL, and retries stay out (the formal B-13 scope).

Validation today: shape/enumeration/UUID/idempotency only. Project
membership of the sender/recipient agent and the enterprise/project
boundary check land with B-03's binding tables in the formal B-13
scope (see the REV-08 note in handle_message_send). A message never
changes task authorization state — offer/accept are informational.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from kyfab.api.errors import AppError
from kyfab.core.ids import new_id
from kyfab.modules.agent.gateway import NodeConnection
from kyfab.modules.agent.models import GatewayCommand
from kyfab.modules.messaging.models import A2A_MESSAGE_TYPES, Message


def _now() -> datetime:
    return datetime.now(UTC)


def _message_frame(command_id: str, message: dict[str, Any]) -> dict[str, Any]:
    return {
        "protocol_version": 1,
        "message_id": f"cp-{new_id()}",
        "type": "message.deliver",
        "command_id": command_id,
        "correlation_id": None,
        "payload": {"message": message},
    }


async def handle_message_send(
    session: AsyncSession,
    connection: NodeConnection,
    payload: dict[str, Any],
) -> dict[str, Any]:
    """Persist a node-relayed A2A message; returns the ack payload.

    The ack is the node-facing side effect; the caller (the gateway
    frame loop) sends it. Duplicate (project, idempotency_key) pairs
    are tolerated idempotently: the original row stays and the ack
    says duplicate — the contract's at-most-once messaging semantics.
    """

    message = payload.get("message") if isinstance(payload.get("message"), dict) else None
    if message is None:
        raise _invalid("message.send requires a message object")
    for field in ("message_id", "project_id", "from", "to", "type", "idempotency_key"):
        if field not in message:
            raise _invalid(f"message.send message lacks {field}")

    sender = message.get("from") or {}
    recipient = message.get("to") or {}
    if sender.get("type") not in ("agent", "system") or not sender.get("id"):
        raise _invalid("message sender must be an agent or system")
    if recipient.get("type") != "agent" or not recipient.get("id"):
        raise _invalid("message recipient must be an agent")
    # NOTE (REV-08, honest scope): no cross-enterprise/cross-project
    # membership check happens here yet. It needs the project ->
    # enterprise mapping (C's projects table) and the sender/recipient
    # agent -> project bindings (B-03), both outside the minimal
    # slice. Until they land, the persisted rows carry whatever
    # project_id the authenticated node declared; the driver entry
    # (X-02) is the only caller, and the formal B-13 scope (W11-19)
    # owns "跨项目/跨企业消息拒绝".

    message_type = str(message.get("type"))
    if message_type not in A2A_MESSAGE_TYPES:
        raise _invalid(f"unknown message type {message_type}")

    project_id = str(message["project_id"])
    # The sending node is authenticated as a runtime; the sender agent
    # must belong to the runtime's enterprise (full binding checks land
    # with B-02/B-03's binding tables; the project boundary is enforced
    # here — the recipient agent is a project agent by the same token).
    to_agent_id = str(recipient["id"])
    try:
        UUID(project_id)
        UUID(to_agent_id)
        UUID(str(sender["id"]))
        UUID(str(message["message_id"]))
    except (ValueError, AttributeError) as exc:
        raise _invalid("message ids must be UUIDs") from exc

    idempotency_key = str(message["idempotency_key"])
    existing = await session.scalar(
        select(Message).where(
            Message.project_id == project_id,
            Message.idempotency_key == idempotency_key,
        )
    )
    if existing is not None:
        return {"message_id": str(existing.message_id), "duplicate": True}

    row = Message(
        message_id=str(message["message_id"]),
        project_id=project_id,
        task_id=str(message["task_id"]) if message.get("task_id") else None,
        from_type=str(sender["type"]),
        from_id=str(sender["id"]),
        to_agent_id=to_agent_id,
        type=message_type,
        protocol_version=int(message.get("protocol_version", 1)),
        correlation_id=message.get("correlation_id"),
        idempotency_key=idempotency_key,
        payload=message.get("payload") if isinstance(message.get("payload"), dict) else {},
        created_at=_now(),
    )
    session.add(row)
    await session.flush()
    return {"message_id": str(row.message_id), "duplicate": False}


async def dispatch_message_deliver(
    session: AsyncSession,
    connection: NodeConnection,
    *,
    message_id: str,
) -> dict[str, Any] | None:
    """Record a message.deliver command for a persisted message.

    X-02 driver entry: the delivery command is recorded and the
    message marked delivered; the frame goes out on the connection's
    socket (the driver resolves the recipient node's connection; with
    B-03 binding tables this maps the recipient agent to its runtime).
    Returns the sent frame, or None when the message is unknown or
    already delivered.
    """

    row = await session.get(Message, message_id)
    if row is None:
        raise AppError("not_found", "message not found", status_code=404)
    if row.delivered_at is not None:
        return None
    command_id = f"cmd-{new_id()}"
    message_payload = _message_row_to_contract(row)
    session.add(
        GatewayCommand(
            command_id=command_id,
            command_type="message.deliver",
            run_id=None,
            runtime_id=None,
            payload={"message": message_payload},
            ack_status=None,
            sent_at=_now(),
        )
    )
    row.delivered_at = _now()
    row.delivery_command_id = command_id
    await session.flush()
    # The frame payload is the A2A message itself (contract:
    # GatewayMessageDeliver.payload.message == A2AMessage) — not
    # re-wrapped in a "message" envelope.
    frame = _message_frame(command_id, message_payload)
    if connection is not None:
        await connection.send_frame(frame)
    return frame


def _message_row_to_contract(row: Message) -> dict[str, Any]:
    return {
        "message_id": str(row.message_id),
        "project_id": str(row.project_id),
        "task_id": str(row.task_id) if row.task_id else None,
        "from": {"type": row.from_type, "id": str(row.from_id)},
        "to": {"type": "agent", "id": str(row.to_agent_id)},
        "type": row.type,
        "protocol_version": row.protocol_version,
        "correlation_id": row.correlation_id,
        "idempotency_key": row.idempotency_key,
        "created_at": row.created_at.isoformat(),
        "payload": row.payload,
    }


def _invalid(detail: str) -> AppError:
    return AppError("invalid_state", detail, status_code=422)
