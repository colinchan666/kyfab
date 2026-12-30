"""Assemble transactional outbox rows into the shared DomainEventEnvelope."""

from datetime import UTC, datetime
from typing import Any
from uuid import UUID

from kyfab.modules.platform.models import OutboxEvent

LEGACY_ACTOR: dict[str, str] = {"type": "system", "id": "legacy"}


def _format_occurred_at(value: datetime) -> str:
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    return value.astimezone(UTC).isoformat().replace("+00:00", "Z")


def _uuid_or_none(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    try:
        return str(UUID(value))
    except ValueError:
        return None


def _envelope_actor(event: OutboxEvent) -> dict[str, str]:
    if event.actor_type is not None and event.actor_id is not None:
        return {"type": event.actor_type, "id": event.actor_id}
    return dict(LEGACY_ACTOR)


def build_domain_envelope(
    event: OutboxEvent,
    *,
    correlation_id: str | None = None,
    causation_id: str | None = None,
) -> dict[str, Any]:
    """Build an envelope from a flushed row; missing actors use the legacy system actor."""

    if event.id is None:
        raise ValueError("event must be flushed before building a domain envelope")
    payload = dict(event.payload or {})
    return {
        "event_id": str(event.id),
        "type": event.type,
        "version": event.version,
        "occurred_at": _format_occurred_at(event.occurred_at),
        "enterprise_id": str(event.enterprise_id),
        "project_id": _uuid_or_none(payload.get("project_id")),
        "actor": _envelope_actor(event),
        "subject": {"type": event.aggregate_type, "id": event.aggregate_id},
        "correlation_id": correlation_id,
        "causation_id": causation_id,
        "data": payload,
    }
