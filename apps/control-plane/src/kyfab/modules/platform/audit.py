"""Append-only audit-event helpers for A-owned mutations."""

from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from kyfab.modules.platform.models import AuditEvent


def append_audit_event(
    session: AsyncSession,
    *,
    enterprise_id: str,
    actor_id: str,
    action: str,
    resource_type: str,
    resource_id: str,
    team_id: str | None = None,
    project_id: str | None = None,
    result: str = "success",
    metadata: dict[str, Any] | None = None,
) -> AuditEvent:
    """Add an audit row to the caller's transaction (the caller commits)."""

    event = AuditEvent(
        enterprise_id=enterprise_id,
        team_id=team_id,
        project_id=project_id,
        actor_type="user",
        actor_id=actor_id,
        action=action,
        resource_type=resource_type,
        resource_id=resource_id,
        result=result,
        metadata_=metadata or {},
    )
    session.add(event)
    return event
