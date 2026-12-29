"""C-owned outbox writer seam for task domain events.

All task events emitted by C (``TaskStateMachineService`` and the archive /
member-removal cascades in ``ProjectService``) funnel through
``append_task_outbox_event``. This keeps envelope actor attribution separate
from ``payload`` (``TaskEventData`` sets ``additionalProperties: false``) and
gives C a single point to pass ``actor_type`` / ``actor_id`` to
``append_outbox_event`` once A-08 adds those optional parameters.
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
    never merged into ``payload``. Persistence of the actor onto
    ``platform.outbox_events`` and into the top-level envelope ``actor`` is
    owned by A-08 (handoff A1/A2/A3); C must not work around it via payload.
    """

    if actor_type not in _VALID_ACTOR_TYPES:
        raise ValueError(f"Unsupported event actor type: {actor_type!r}")
    if not actor_id or not actor_id.strip():
        raise ValueError("Event actor_id must be a non-empty string")

    # TODO(A-08 handoff A2): pass actor_type=actor_type and actor_id=actor_id
    # once append_outbox_event accepts the optional actor parameters.
    return append_outbox_event(
        session,
        enterprise_id=enterprise_id,
        aggregate_type="task",
        aggregate_id=aggregate_id,
        event_type=event_type,
        payload=payload,
    )
