import hashlib
from datetime import UTC, datetime
from unittest.mock import Mock

from pydantic import BaseModel

from kyfab.modules.platform.audit import append_audit_event
from kyfab.modules.platform.idempotency import request_fingerprint
from kyfab.modules.platform.models import OutboxEvent
from kyfab.modules.platform.outbox import (
    append_outbox_event,
    mark_outbox_failed,
    mark_outbox_published,
)


class _FingerprintPayload(BaseModel):
    name: str
    description: str | None = None
    settings: dict[str, int] | None = None


def test_request_fingerprint_distinguishes_omitted_from_explicit_null() -> None:
    omitted = _FingerprintPayload.model_validate({"name": "X"})
    explicit_null = _FingerprintPayload.model_validate({"name": "X", "description": None})

    assert request_fingerprint(omitted) != request_fingerprint(explicit_null)


def test_request_fingerprint_matches_equivalent_payloads() -> None:
    first = _FingerprintPayload.model_validate(
        {"name": "X", "description": None, "settings": {"a": 1}}
    )
    second = _FingerprintPayload.model_validate(
        {"settings": {"a": 1}, "description": None, "name": "X"}
    )

    assert request_fingerprint(first) == request_fingerprint(second)


def test_request_fingerprint_never_replays_legacy_defaults() -> None:
    legacy = hashlib.sha256(b'{"description":null,"name":"X","settings":null}').hexdigest()
    for payload in (
        _FingerprintPayload(name="X"),
        _FingerprintPayload(name="X", description=None, settings=None),
    ):
        assert request_fingerprint(payload) != legacy
    assert (
        request_fingerprint(_FingerprintPayload(name="X"))
        == hashlib.sha256(b'v2:{"name":"X"}').hexdigest()
    )


def test_request_fingerprint_none_is_stable() -> None:
    assert request_fingerprint(None) == hashlib.sha256(b"null").hexdigest()
    assert request_fingerprint(None) != request_fingerprint(
        _FingerprintPayload.model_validate({"name": "X"})
    )


def test_outbox_event_is_added_to_the_callers_session() -> None:
    session = Mock()
    event = append_outbox_event(
        session,
        enterprise_id="enterprise-id",
        aggregate_type="task",
        aggregate_id="task-id",
        event_type="task.created",
        payload={"task_id": "task-id"},
    )

    assert isinstance(event, OutboxEvent)
    assert event.type == "task.created"
    assert event.version == 1
    assert event.payload == {"task_id": "task-id"}
    assert event.occurred_at is not None
    assert event.published_at is None
    assert event.attempts == 0
    session.add.assert_called_once_with(event)


def test_outbox_publish_and_failure_markers_do_not_change_other_fields() -> None:
    event = OutboxEvent(
        enterprise_id="enterprise-id",
        aggregate_type="task",
        aggregate_id="task-id",
        type="task.created",
        version=1,
        payload={},
    )
    original_id = event.id

    mark_outbox_published(event, published_at=datetime(2026, 12, 22, tzinfo=UTC))
    mark_outbox_failed(event, error="worker unavailable")

    assert event.published_at == datetime(2026, 12, 22, tzinfo=UTC)
    assert event.attempts == 1
    assert event.last_error == "worker unavailable"
    assert event.id == original_id


def test_audit_event_accepts_agent_and_system_actors() -> None:
    session = Mock()
    event = append_audit_event(
        session,
        enterprise_id="enterprise-id",
        actor_type="agent",
        actor_id="agent-id",
        action="project.agent.enrolled",
        resource_type="project_agent_binding",
        resource_id="binding-id",
    )
    session.add.assert_called_once_with(event)
    assert event.actor_type == "agent"
    assert event.result == "success"
