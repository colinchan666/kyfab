"""A-09 current-user inbox and notification read-state endpoints."""

from datetime import UTC, datetime
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Header, Query, Response
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from kyfab.api.dependencies import get_current_principal, get_db_session
from kyfab.api.errors import AppError
from kyfab.api.idempotency import replay_idempotent_response
from kyfab.api.pagination import cursor_offset, next_cursor
from kyfab.modules.iam.service import AuthPrincipal
from kyfab.modules.platform.idempotency import (
    claim_idempotency,
    request_fingerprint,
    store_idempotency_result,
)
from kyfab.modules.platform.models import Notification
from kyfab.modules.platform.notifications import NotificationPayload, NotificationType

router = APIRouter(tags=["notifications"])

IdempotencyHeader = Annotated[str, Header(alias="Idempotency-Key", min_length=1, max_length=255)]


class NotificationResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    type: NotificationType
    payload: NotificationPayload
    created_at: datetime
    read_at: datetime | None


class NotificationListResponse(BaseModel):
    items: list[NotificationResponse]
    next_cursor: str | None
    unread_count: int


@router.get(
    "/me/inbox",
    operation_id="listInbox",
    response_model=NotificationListResponse,
)
async def list_inbox(
    principal: Annotated[AuthPrincipal, Depends(get_current_principal)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
    limit: int = Query(default=50, ge=1, le=200),
    cursor: str | None = None,
    unread_only: bool = False,
) -> NotificationListResponse:
    """Return the authenticated user's notification inbox, newest first."""

    offset = cursor_offset(cursor)
    unread_count = int(
        await session.scalar(
            select(func.count())
            .select_from(Notification)
            .where(
                Notification.enterprise_id == principal.enterprise_id,
                Notification.user_id == principal.user_id,
                Notification.read_at.is_(None),
            )
        )
        or 0
    )
    query = select(Notification).where(
        Notification.enterprise_id == principal.enterprise_id,
        Notification.user_id == principal.user_id,
    )
    if unread_only:
        query = query.where(Notification.read_at.is_(None))
    rows = list(
        await session.scalars(
            query.order_by(Notification.created_at.desc(), Notification.id.desc())
            .limit(limit + 1)
            .offset(offset)
        )
    )
    items = [NotificationResponse.model_validate(item) for item in rows[:limit]]
    return NotificationListResponse(
        items=items,
        next_cursor=next_cursor(offset, limit, len(rows)),
        unread_count=unread_count,
    )


@router.post(
    "/me/inbox/{notification_id}/read",
    operation_id="markInboxNotificationRead",
    response_model=NotificationResponse,
)
async def mark_notification_read(
    notification_id: UUID,
    idempotency_key: IdempotencyHeader,
    principal: Annotated[AuthPrincipal, Depends(get_current_principal)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> Response:
    """Mark one notification owned by the current user as read."""

    claim = await claim_idempotency(
        session,
        enterprise_id=principal.enterprise_id,
        actor_id=principal.user_id,
        scope=f"me.inbox.read:{notification_id}",
        key=idempotency_key,
        request_hash=request_fingerprint(None),
    )
    if not claim.is_new:
        return replay_idempotent_response(claim)

    notification = await session.scalar(
        select(Notification).where(
            Notification.id == str(notification_id),
            Notification.enterprise_id == principal.enterprise_id,
            Notification.user_id == principal.user_id,
        )
    )
    if notification is None:
        raise AppError("not_found", "Resource not found", status_code=404)
    if notification.read_at is None:
        notification.read_at = datetime.now(UTC)
        await session.flush()
    body = NotificationResponse.model_validate(notification).model_dump(mode="json")
    await store_idempotency_result(session, claim, status_code=200, body=body)
    await session.commit()
    return JSONResponse(status_code=200, content=body)
