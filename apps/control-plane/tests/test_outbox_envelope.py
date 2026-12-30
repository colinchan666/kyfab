import json
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from unittest.mock import Mock

import pytest
from jsonschema import Draft202012Validator, FormatChecker

from kyfab.modules.platform.envelope import LEGACY_ACTOR, build_domain_envelope
from kyfab.modules.platform.models import OutboxEvent
from kyfab.modules.platform.outbox import MAX_ACTOR_ID_LENGTH, append_outbox_event

SCHEMAS = (
    Path(__file__).resolve().parents[3] / "packages" / "protocol" / "generated" / "json-schema"
)
ENVELOPE_SCHEMA = json.loads(
    (SCHEMAS / "DomainEventEnvelope.schema.json").read_text(encoding="utf-8")
)
TASK_DATA_SCHEMA = json.loads((SCHEMAS / "TaskEventData.schema.json").read_text(encoding="utf-8"))

ENTERPRISE_ID = "0193f60f-0600-73ba-8dba-25e5d557e71d"
PROJECT_ID = "0193f60f-0600-7000-8000-000000000001"
TASK_ID = "0193f60f-0600-7000-8000-000000000011"
USER_ID = "0193f60f-0600-782e-a20d-ac88d8caede3"
EVENT_ID = "0193f60f-0600-744b-b609-89bcaa9e0d31"


def _assert_envelope_schema(value: dict[str, Any]) -> None:
    Draft202012Validator(ENVELOPE_SCHEMA, format_checker=FormatChecker()).validate(value)


def _outbox_event(**overrides: Any) -> OutboxEvent:
    fields: dict[str, Any] = {
        "id": EVENT_ID,
        "enterprise_id": ENTERPRISE_ID,
        "aggregate_type": "task",
        "aggregate_id": TASK_ID,
        "type": "task.execution_authorized",
        "version": 1,
        "actor_type": "user",
        "actor_id": USER_ID,
        "payload": {
            "task_id": TASK_ID,
            "project_id": PROJECT_ID,
            "from_state": "pending_authorization",
            "to_state": "authorized",
            "state_version": 3,
        },
        "occurred_at": datetime(2026, 12, 18, 8, 4, tzinfo=UTC),
    }
    fields.update(overrides)
    return OutboxEvent(**fields)


def test_append_outbox_event_stores_actor() -> None:
    session = Mock()
    event = append_outbox_event(
        session,
        enterprise_id=ENTERPRISE_ID,
        aggregate_type="task",
        aggregate_id=TASK_ID,
        event_type="task.created",
        payload={"task_id": TASK_ID},
        actor_type="agent",
        actor_id="agent-1",
    )

    assert event.actor_type == "agent"
    assert event.actor_id == "agent-1"
    session.add.assert_called_once_with(event)


def test_append_outbox_event_without_actor_keeps_columns_null() -> None:
    session = Mock()
    event = append_outbox_event(
        session,
        enterprise_id=ENTERPRISE_ID,
        aggregate_type="task",
        aggregate_id=TASK_ID,
        event_type="task.created",
        payload={"task_id": TASK_ID},
    )

    assert event.actor_type is None
    assert event.actor_id is None
    session.add.assert_called_once_with(event)


def test_append_outbox_event_accepts_max_length_actor_id() -> None:
    session = Mock()
    actor_id = "a" * MAX_ACTOR_ID_LENGTH
    event = append_outbox_event(
        session,
        enterprise_id=ENTERPRISE_ID,
        aggregate_type="task",
        aggregate_id=TASK_ID,
        event_type="task.created",
        payload={},
        actor_type="system",
        actor_id=actor_id,
    )

    assert event.actor_id == actor_id


@pytest.mark.parametrize(
    ("actor_type", "actor_id", "message"),
    [
        ("user", None, "must be provided together"),
        (None, USER_ID, "must be provided together"),
        ("bot", "agent-1", "actor_type must be one of"),
        ("user", "", "actor_id must contain"),
        ("user", "a" * (MAX_ACTOR_ID_LENGTH + 1), "actor_id must contain"),
    ],
)
def test_append_outbox_event_rejects_invalid_actor(
    actor_type: str | None,
    actor_id: str | None,
    message: str,
) -> None:
    session = Mock()
    with pytest.raises(ValueError, match=message):
        append_outbox_event(
            session,
            enterprise_id=ENTERPRISE_ID,
            aggregate_type="task",
            aggregate_id=TASK_ID,
            event_type="task.created",
            payload={},
            actor_type=actor_type,
            actor_id=actor_id,
        )
    session.add.assert_not_called()


def test_build_domain_envelope_maps_outbox_row() -> None:
    event = _outbox_event(attempts=2, last_error="retry")
    payload = event.payload
    original_payload = dict(payload)

    envelope = build_domain_envelope(event)

    assert envelope == {
        "event_id": EVENT_ID,
        "type": "task.execution_authorized",
        "version": 1,
        "occurred_at": "2026-12-18T08:04:00Z",
        "enterprise_id": ENTERPRISE_ID,
        "project_id": PROJECT_ID,
        "actor": {"type": "user", "id": USER_ID},
        "subject": {"type": "task", "id": TASK_ID},
        "correlation_id": None,
        "causation_id": None,
        "data": original_payload,
    }
    assert envelope["data"] is not payload
    assert "actor" not in envelope["data"]
    assert payload == original_payload
    _assert_envelope_schema(envelope)
    Draft202012Validator(TASK_DATA_SCHEMA, format_checker=FormatChecker()).validate(
        envelope["data"]
    )


def test_build_domain_envelope_carries_correlation_and_causation() -> None:
    envelope = build_domain_envelope(
        _outbox_event(),
        correlation_id="correlation-1",
        causation_id="causation-1",
    )

    assert envelope["correlation_id"] == "correlation-1"
    assert envelope["causation_id"] == "causation-1"
    _assert_envelope_schema(envelope)


def test_build_domain_envelope_falls_back_to_legacy_system_actor() -> None:
    event = _outbox_event(actor_type=None, actor_id=None)

    envelope = build_domain_envelope(event)

    assert LEGACY_ACTOR == {"type": "system", "id": "legacy"}
    assert envelope["actor"] == {"type": "system", "id": "legacy"}
    assert envelope["actor"] is not LEGACY_ACTOR
    assert "actor" not in envelope["data"]
    _assert_envelope_schema(envelope)
    Draft202012Validator(TASK_DATA_SCHEMA, format_checker=FormatChecker()).validate(
        envelope["data"]
    )


@pytest.mark.parametrize(
    ("actor_type", "actor_id"),
    [("user", USER_ID), ("agent", "agent-1"), ("system", "control-plane"), (None, None)],
)
def test_cancelled_task_envelope_and_data_match_contracts(
    actor_type: str | None,
    actor_id: str | None,
) -> None:
    payload = {
        "task_id": TASK_ID,
        "project_id": PROJECT_ID,
        "from_state": "authorized",
        "to_state": "cancelled",
        "state_version": 4,
        "reason": "project archived",
    }
    event = _outbox_event(
        type="task.cancelled", payload=payload, actor_type=actor_type, actor_id=actor_id
    )

    envelope = build_domain_envelope(event)

    assert envelope["data"] == payload
    assert "actor" not in payload
    assert envelope["actor"] == (
        {"type": actor_type, "id": actor_id} if actor_type is not None else LEGACY_ACTOR
    )
    _assert_envelope_schema(envelope)
    Draft202012Validator(TASK_DATA_SCHEMA, format_checker=FormatChecker()).validate(
        envelope["data"]
    )


def test_build_domain_envelope_rejects_unflushed_event_without_session_side_effects() -> None:
    session = Mock()
    event = append_outbox_event(
        session,
        enterprise_id=ENTERPRISE_ID,
        aggregate_type="task",
        aggregate_id=TASK_ID,
        event_type="task.created",
        payload={"task_id": TASK_ID},
    )

    with pytest.raises(ValueError, match="event must be flushed"):
        build_domain_envelope(event)

    assert event.id is None
    session.add.assert_called_once_with(event)
    session.flush.assert_not_called()
    session.commit.assert_not_called()


@pytest.mark.parametrize(
    "project_id",
    ["not-a-uuid", 123, None],
)
def test_build_domain_envelope_ignores_invalid_project_id(project_id: object) -> None:
    envelope = build_domain_envelope(
        _outbox_event(payload={"task_id": TASK_ID, "project_id": project_id})
    )

    assert envelope["project_id"] is None
    _assert_envelope_schema(envelope)


@pytest.mark.parametrize(
    ("occurred_at", "expected"),
    [
        (
            datetime(2026, 12, 18, 10, 4, tzinfo=timezone(timedelta(hours=2))),
            "2026-12-18T08:04:00Z",
        ),
        (
            datetime(2026, 12, 18, 8, 4, 0, 123456, tzinfo=UTC),
            "2026-12-18T08:04:00.123456Z",
        ),
        (
            datetime(2026, 12, 18, 8, 4),
            "2026-12-18T08:04:00Z",
        ),
    ],
)
def test_build_domain_envelope_formats_occurred_at_in_utc(
    occurred_at: datetime,
    expected: str,
) -> None:
    envelope = build_domain_envelope(_outbox_event(occurred_at=occurred_at))

    assert envelope["occurred_at"] == expected
    _assert_envelope_schema(envelope)
