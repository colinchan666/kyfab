"""Unit tests for the C-owned task outbox writer seam (no database needed)."""

from typing import Any

import pytest

from kyfab.modules.platform.models import OutboxEvent
from kyfab.modules.work.events import append_task_outbox_event


class _FakeSession:
    def __init__(self) -> None:
        self.added: list[OutboxEvent] = []

    def add(self, instance: OutboxEvent) -> None:
        self.added.append(instance)


def test_append_task_outbox_event_stores_actor_columns_outside_payload() -> None:
    session = _FakeSession()
    payload: dict[str, Any] = {
        "task_id": "task-1",
        "project_id": "proj-1",
        "from_state": "open",
        "to_state": "cancelled",
        "state_version": 2,
        "reason": "project archived",
    }

    event = append_task_outbox_event(
        session,  # type: ignore[arg-type]
        enterprise_id="ent-1",
        aggregate_id="task-1",
        event_type="task.cancelled",
        payload=payload,
        actor_type="user",
        actor_id="admin-user-1",
    )

    assert session.added == [event]
    assert event.aggregate_type == "task"
    assert event.aggregate_id == "task-1"
    assert event.type == "task.cancelled"
    assert event.actor_type == "user"
    assert event.actor_id == "admin-user-1"
    assert event.payload == payload
    assert "actor" not in event.payload
    assert "actor_type" not in event.payload
    assert "actor_id" not in event.payload
    assert "cancelled_by" not in event.payload


def test_append_task_outbox_event_defaults_to_control_plane_system_actor() -> None:
    session = _FakeSession()
    event = append_task_outbox_event(
        session,  # type: ignore[arg-type]
        enterprise_id="ent-1",
        aggregate_id="task-1",
        event_type="task.offer_expired",
        payload={},
    )
    assert event.actor_type == "system"
    assert event.actor_id == "control-plane"


@pytest.mark.parametrize("actor_id", ["", "   "])
def test_append_task_outbox_event_rejects_blank_actor_id(actor_id: str) -> None:
    with pytest.raises(ValueError, match="actor_id"):
        append_task_outbox_event(
            _FakeSession(),  # type: ignore[arg-type]
            enterprise_id="ent-1",
            aggregate_id="task-1",
            event_type="task.cancelled",
            payload={},
            actor_type="user",
            actor_id=actor_id,
        )


def test_append_task_outbox_event_rejects_unknown_actor_type() -> None:
    with pytest.raises(ValueError, match="actor type"):
        append_task_outbox_event(
            _FakeSession(),  # type: ignore[arg-type]
            enterprise_id="ent-1",
            aggregate_id="task-1",
            event_type="task.cancelled",
            payload={},
            actor_type="robot",  # type: ignore[arg-type]
            actor_id="robot-1",
        )


def test_append_task_outbox_event_enforces_a08_actor_id_max_length() -> None:
    with pytest.raises(ValueError):
        append_task_outbox_event(
            _FakeSession(),  # type: ignore[arg-type]
            enterprise_id="ent-1",
            aggregate_id="task-1",
            event_type="task.cancelled",
            payload={},
            actor_type="user",
            actor_id="x" * 201,
        )
