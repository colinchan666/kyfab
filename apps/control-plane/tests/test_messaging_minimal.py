"""B-13 minimal message path tests.

message.send persistence with validation and per-project idempotency,
and message.deliver dispatch with delivered-once semantics — all
without a database (the FakeSession pattern from the gateway tests).
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any
from uuid import uuid4

import pytest

from kyfab.api.errors import AppError
from kyfab.modules.agent.gateway import NodeConnection
from kyfab.modules.messaging.models import Message
from kyfab.modules.messaging.service import dispatch_message_deliver, handle_message_send

PROJECT_ID = str(uuid4())
FROM_AGENT = str(uuid4())
TO_AGENT = str(uuid4())
TASK_ID = str(uuid4())


class FakeSession:
    def __init__(self) -> None:
        self.objects: dict[tuple[type, str], Any] = {}
        self.added: list[Any] = []
        self._select_results: list[Any] = []

    def add(self, obj: Any) -> None:
        self.added.append(obj)

    async def flush(self) -> None:
        for obj in self.added:
            table = Message if isinstance(obj, Message) else type(obj)
            key = (
                str(obj.message_id)
                if isinstance(obj, Message)
                else str(getattr(obj, "command_id", ""))
            )
            self.objects[(table, key)] = obj
        self.added.clear()

    async def get(self, model: type, key: Any) -> Any:
        return self.objects.get((model, str(key)))

    async def scalar(self, *_args: Any, **_kwargs: Any) -> Any:
        return self._select_results.pop(0) if self._select_results else None


class FakeCredentials:
    pass


def _connection() -> tuple[NodeConnection, list[dict[str, Any]]]:
    sent: list[dict[str, Any]] = []

    async def send_json(frame: dict[str, Any]) -> None:
        sent.append(frame)

    connection = NodeConnection(
        runtime=None,  # type: ignore[arg-type]
        credential_service=FakeCredentials(),  # type: ignore[arg-type]
        send_json=send_json,
    )
    return connection, sent


def _message_payload(**overrides: Any) -> dict[str, Any]:
    message: dict[str, Any] = {
        "message_id": str(uuid4()),
        "project_id": PROJECT_ID,
        "task_id": TASK_ID,
        "from": {"type": "agent", "id": FROM_AGENT},
        "to": {"type": "agent", "id": TO_AGENT},
        "type": "task.progress",
        "protocol_version": 1,
        "correlation_id": None,
        "idempotency_key": f"idem-{uuid4()}",
        "created_at": datetime.now(UTC).isoformat(),
        "payload": {"text": "half done"},
    }
    message.update(overrides)
    return message


async def test_message_send_persists_a_valid_message() -> None:
    session = FakeSession()
    connection, _ = _connection()
    result = await handle_message_send(session, connection, {"message": _message_payload()})
    assert result["duplicate"] is False
    # handle_message_send flushes internally: the row is in objects.
    stored = next(row for row in session.objects.values() if isinstance(row, Message))
    assert stored.type == "task.progress"
    assert stored.to_agent_id == TO_AGENT
    assert stored.from_type == "agent"


async def test_message_send_rejects_invalid_shapes() -> None:
    session = FakeSession()
    connection, _ = _connection()
    for payload in (
        {},
        {"message": {}},
        {"message": _message_payload(to={"type": "human", "id": TO_AGENT})},
        {"message": _message_payload(type="task.approve")},
        {"message": _message_payload(project_id="not-a-uuid")},
        {"message": _message_payload(message_id="not-a-uuid")},
    ):
        with pytest.raises(AppError):
            await handle_message_send(session, connection, payload)


async def test_message_send_dedups_by_project_and_idempotency_key() -> None:
    session = FakeSession()
    connection, _ = _connection()
    message = _message_payload()
    await handle_message_send(session, connection, {"message": message})
    await session.flush()

    # Replay the same message: duplicate ack, no second row.
    stored = next(row for row in session.objects.values() if isinstance(row, Message))
    session._select_results.append(stored)
    result = await handle_message_send(session, connection, {"message": message})
    assert result["duplicate"] is True
    assert len([row for row in session.objects.values() if isinstance(row, Message)]) == 1


async def test_message_deliver_dispatches_once_and_marks_delivered() -> None:
    session = FakeSession()
    row = Message(
        message_id=str(uuid4()),
        project_id=PROJECT_ID,
        task_id=TASK_ID,
        from_type="agent",
        from_id=FROM_AGENT,
        to_agent_id=TO_AGENT,
        type="task.progress",
        protocol_version=1,
        idempotency_key=f"idem-{uuid4()}",
        payload={"text": "half done"},
        created_at=datetime.now(UTC),
    )
    session.objects[(Message, str(row.message_id))] = row
    connection, sent = _connection()

    frame = await dispatch_message_deliver(session, connection, message_id=str(row.message_id))
    assert frame is not None
    assert frame["type"] == "message.deliver"
    assert frame["command_id"]
    assert sent and sent[0]["type"] == "message.deliver"
    # Contract shape (GatewayMessageDeliver): the payload message is
    # the A2AMessage itself, not double-nested (REV-02 regression).
    assert sent[0]["payload"]["message"]["message_id"] == str(row.message_id)
    assert sent[0]["payload"]["message"]["to"]["id"] == TO_AGENT
    assert "message" not in sent[0]["payload"]["message"]
    assert row.delivered_at is not None
    assert row.delivery_command_id == frame["command_id"]

    # Second dispatch: already delivered.
    again = await dispatch_message_deliver(session, connection, message_id=str(row.message_id))
    assert again is None


async def test_message_deliver_rejects_unknown_messages() -> None:
    session = FakeSession()
    connection, _ = _connection()
    with pytest.raises(AppError):
        await dispatch_message_deliver(session, connection, message_id=str(uuid4()))
