"""C-owned outbox writer seam for task domain events.

All task events emitted by C (``TaskStateMachineService`` and the archive /
member-removal cascades in ``ProjectService``) funnel through
``append_task_outbox_event``. This keeps envelope actor attribution separate
from ``payload`` (``TaskEventData`` sets ``additionalProperties: false``) and
passes ``actor_type`` / ``actor_id`` to A-08's ``append_outbox_event`` so the
public outbox persists them and maps them onto envelope ``actor``.
"""

from typing import Any, Literal

from sqlalchemy.ext.asyncio import AsyncSession

from kyfab.modules.platform.models import OutboxEvent
from kyfab.modules.platform.outbox import append_outbox_event

EventActorType = Literal["user", "agent", "system"]
DEFAULT_SYSTEM_ACTOR_ID = "control-plane"
_VALID_ACTOR_TYPES = frozenset(("user", "agent", "system"))


def append_task_outbox_event(
    session: AsyncSession,
    *,
    enterprise_id: str,
    aggregate_id: str,
    event_type: str,
    payload: dict[str, Any],
    actor_type: EventActorType = "system",
    actor_id: str = DEFAULT_SYSTEM_ACTOR_ID,
) -> OutboxEvent:
    """Append a task event inside the caller's transaction with its actor.

    ``actor_type`` and ``actor_id`` describe who initiated the command and are
    never merged into ``payload``. They persist onto ``platform.outbox_events``
    through A-08's ``append_outbox_event`` (which also enforces pair/type/1-200
    constraints) and are surfaced by ``build_domain_envelope`` as ``actor``.
    """

    if actor_type not in _VALID_ACTOR_TYPES:
        raise ValueError(f"Unsupported event actor type: {actor_type!r}")
    if not actor_id or not actor_id.strip():
        raise ValueError("Event actor_id must be a non-empty string")

    return append_outbox_event(
        session,
        enterprise_id=enterprise_id,
        aggregate_type="task",
        aggregate_id=aggregate_id,
        event_type=event_type,
        payload=payload,
        actor_type=actor_type,
        actor_id=actor_id,
    )
