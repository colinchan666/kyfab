"""A-09 notification payload validation and creation helper."""

from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.ext.asyncio import AsyncSession

from kyfab.modules.platform.models import Notification

NotificationType = Literal[
    "task.execution_authorization_requested",
    "task.review_requested",
    "task.human_offer",
    "run.failed",
    "agent.error",
    "quota.warning",
    "schedule.timeout",
    "system.notice",
]
NOTIFICATION_TYPES = frozenset(
    {
        "task.execution_authorization_requested",
        "task.review_requested",
        "task.human_offer",
        "run.failed",
        "agent.error",
        "quota.warning",
        "schedule.timeout",
        "system.notice",
    }
)


class NotificationPayload(BaseModel):
    """Short, non-sensitive display data plus navigation references."""

    model_config = ConfigDict(extra="allow")

    title: str = Field(min_length=1, max_length=200)
    summary: str | None = Field(default=None, max_length=500)
    project_id: UUID | None = None
    resource_type: str | None = Field(default=None, max_length=80)
    resource_id: str | None = Field(default=None, max_length=200)


def validate_notification_type(notification_type: str) -> None:
    if notification_type not in NOTIFICATION_TYPES:
        raise ValueError("Unsupported notification type")


def append_notification(
    session: AsyncSession,
    *,
    enterprise_id: str,
    user_id: str,
    notification_type: str,
    payload: Mapping[str, Any] | NotificationPayload,
    created_at: datetime | None = None,
    read_at: datetime | None = None,
) -> Notification:
    """Add a notification to the caller's transaction (the caller commits)."""

    validate_notification_type(notification_type)
    validated_payload = (
        payload
        if isinstance(payload, NotificationPayload)
        else NotificationPayload.model_validate(payload)
    )
    notification = Notification(
        enterprise_id=enterprise_id,
        user_id=user_id,
        type=notification_type,
        payload=validated_payload.model_dump(mode="json"),
        created_at=created_at or datetime.now(UTC),
        read_at=read_at,
    )
    session.add(notification)
    return notification
