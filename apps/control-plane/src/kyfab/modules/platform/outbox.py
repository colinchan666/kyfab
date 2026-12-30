"""Transactional outbox helpers for domain events."""

from datetime import UTC, datetime
from typing import Any

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from kyfab.core.config import get_settings
from kyfab.modules.platform.models import OutboxEvent

ACTOR_TYPES: frozenset[str] = frozenset({"user", "agent", "system"})
MAX_ACTOR_ID_LENGTH = 200


def _utcnow() -> datetime:
    return datetime.now(UTC)


def _validate_actor(
    actor_type: str | None,
    actor_id: str | None,
) -> tuple[str | None, str | None]:
    if actor_type is None and actor_id is None:
        return None, None
    if actor_type is None or actor_id is None:
        raise ValueError("actor_type and actor_id must be provided together")
    if actor_type not in ACTOR_TYPES:
        raise ValueError(f"actor_type must be one of {sorted(ACTOR_TYPES)}")
    if not actor_id or len(actor_id) > MAX_ACTOR_ID_LENGTH:
        raise ValueError(f"actor_id must contain 1-{MAX_ACTOR_ID_LENGTH} characters")
    return actor_type, actor_id


def append_outbox_event(
    session: AsyncSession,
    *,
    enterprise_id: str,
    aggregate_type: str,
    aggregate_id: str,
    event_type: str,
    payload: dict[str, Any],
    version: int = 1,
    occurred_at: datetime | None = None,
    actor_type: str | None = None,
    actor_id: str | None = None,
) -> OutboxEvent:
    """Add an event to the caller's business transaction (the caller commits)."""

    actor_type, actor_id = _validate_actor(actor_type, actor_id)
    event = OutboxEvent(
        enterprise_id=enterprise_id,
        aggregate_type=aggregate_type,
        aggregate_id=aggregate_id,
        type=event_type,
        version=version,
        actor_type=actor_type,
        actor_id=actor_id,
        payload=payload,
        occurred_at=occurred_at or _utcnow(),
        attempts=0,
    )
    session.add(event)
    return event


async def claim_pending_outbox_events(
    session: AsyncSession,
    *,
    limit: int | None = None,
) -> list[OutboxEvent]:
    """Select a batch of unpublished events for a worker.

    The caller's transaction holds row locks while it works. Keep processing
    short and commit after marking the outcome; delivery is at-least-once, so
    consumers must deduplicate by event id. A crash before marking may deliver
    the event again.
    """

    if limit is None:
        limit = get_settings().outbox_batch_size
    if limit <= 0:
        return []
    rows = await session.scalars(
        select(OutboxEvent)
        .where(OutboxEvent.published_at.is_(None))
        .order_by(OutboxEvent.occurred_at, OutboxEvent.id)
        .limit(limit)
        .with_for_update(skip_locked=True)
    )
    return list(rows)


def mark_outbox_published(event: OutboxEvent, *, published_at: datetime | None = None) -> None:
    """Mark an event as published before the worker commits its transaction."""

    event.published_at = published_at or _utcnow()


def mark_outbox_failed(event: OutboxEvent, *, error: str) -> None:
    """Record a failed publish attempt for a later retry."""

    event.attempts = (event.attempts or 0) + 1
    event.last_error = error[:2000]


async def purge_published_outbox_events(
    session: AsyncSession,
    *,
    before: datetime,
) -> int:
    """Delete already-published events older than a retention cutoff."""

    result = await session.execute(
        delete(OutboxEvent).where(
            OutboxEvent.published_at.is_not(None),
            OutboxEvent.published_at < before,
        )
    )
    return int(getattr(result, "rowcount", 0) or 0)
