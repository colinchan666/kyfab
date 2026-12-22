"""A-09 notification payload validation and creation helper."""

import hashlib
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from kyfab.core.ids import new_id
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


def notification_dedupe_key(
    *,
    event_id: str,
    user_id: str,
    notification_type: str,
    discriminator: str = "",
) -> str:
    """Build a stable per-recipient dedupe key for an event projection."""

    material = "\x1f".join([event_id, user_id, notification_type, discriminator])
    return hashlib.sha256(material.encode("utf-8")).hexdigest()


def append_notification(
    session: AsyncSession,
    *,
    enterprise_id: str,
    user_id: str,
    notification_type: str,
    payload: Mapping[str, Any] | NotificationPayload,
    dedupe_key: str | None = None,
    source_event_id: str | None = None,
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
        dedupe_key=dedupe_key,
        source_event_id=source_event_id,
        created_at=created_at or datetime.now(UTC),
        read_at=read_at,
    )
    session.add(notification)
    return notification


async def append_notification_once(
    session: AsyncSession,
    *,
    enterprise_id: str,
    user_id: str,
    notification_type: str,
    payload: Mapping[str, Any] | NotificationPayload,
    dedupe_key: str,
    source_event_id: str | None = None,
    created_at: datetime | None = None,
    read_at: datetime | None = None,
) -> Notification | None:
    """Insert a notification unless the per-user dedupe key already exists.

    Returns the inserted notification, or ``None`` for an idempotent duplicate.
    This is the worker write primitive: callers still own the transaction.
    """

    validate_notification_type(notification_type)
    if not dedupe_key or len(dedupe_key) > 255:
        raise ValueError("dedupe_key must contain 1-255 characters")
    validated_payload = (
        payload
        if isinstance(payload, NotificationPayload)
        else NotificationPayload.model_validate(payload)
    )
    notification_id = new_id()
    inserted_id = await session.scalar(
        pg_insert(Notification)
        .values(
            id=notification_id,
            enterprise_id=enterprise_id,
            user_id=user_id,
            type=notification_type,
            payload=validated_payload.model_dump(mode="json"),
            dedupe_key=dedupe_key,
            source_event_id=source_event_id,
            created_at=created_at or datetime.now(UTC),
            read_at=read_at,
        )
        .on_conflict_do_nothing(index_elements=["enterprise_id", "user_id", "dedupe_key"])
        .returning(Notification.id)
    )
    if inserted_id is None:
        return None
    return await session.get(Notification, inserted_id)
