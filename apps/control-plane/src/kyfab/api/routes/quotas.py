"""A-07 quota policy administration endpoints."""

from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Header, Query, Response
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from kyfab.api.dependencies import get_current_principal, get_db_session
from kyfab.api.errors import AppError
from kyfab.api.idempotency import begin_idempotent_write, complete_idempotent_write
from kyfab.api.pagination import cursor_offset, next_cursor
from kyfab.modules.iam.authorization import AuthorizationService
from kyfab.modules.iam.models import Team, User
from kyfab.modules.iam.service import AuthPrincipal
from kyfab.modules.platform.audit import append_audit_event
from kyfab.modules.platform.idempotency import request_fingerprint
from kyfab.modules.platform.models import QuotaPolicy
from kyfab.modules.platform.quotas import (
    QuotaScopeType,
    upsert_quota_policy,
    validate_quota_key,
)

router = APIRouter(tags=["quotas"])

IdempotencyHeader = Annotated[str, Header(alias="Idempotency-Key", min_length=1, max_length=255)]


class QuotaPolicyUpsertRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    scope_type: QuotaScopeType
    scope_id: UUID
    value: int = Field(ge=0)


class QuotaPolicyResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    enterprise_id: str
    scope_type: QuotaScopeType
    scope_id: str
    key: str
    value: int
    updated_by_user_id: str
    updated_at: datetime


class QuotaPolicyListResponse(BaseModel):
    items: list[QuotaPolicyResponse]
    next_cursor: str | None


def _not_found() -> AppError:
    return AppError("not_found", "Resource not found", status_code=404)


def _utcnow() -> datetime:
    return datetime.now(UTC)


async def _validate_enterprise_scope(
    session: AsyncSession,
    enterprise_id: str,
    scope_id: str,
) -> None:
    if scope_id != enterprise_id:
        raise _not_found()


async def _validate_team_scope(
    session: AsyncSession,
    enterprise_id: str,
    scope_id: str,
) -> None:
    team_id = await session.scalar(
        select(Team.id).where(Team.id == scope_id, Team.enterprise_id == enterprise_id)
    )
    if team_id is None:
        raise _not_found()


async def _validate_user_scope(
    session: AsyncSession,
    enterprise_id: str,
    scope_id: str,
) -> None:
    user_id = await session.scalar(
        select(User.id).where(User.id == scope_id, User.enterprise_id == enterprise_id)
    )
    if user_id is None:
        raise _not_found()


ScopeValidator = Callable[[AsyncSession, str, str], Awaitable[None]]
SCOPE_TARGET_VALIDATORS: dict[QuotaScopeType, ScopeValidator] = {
    "enterprise": _validate_enterprise_scope,
    "team": _validate_team_scope,
    "user": _validate_user_scope,
}


async def _validate_scope_target(
    session: AsyncSession,
    enterprise_id: UUID,
    payload: QuotaPolicyUpsertRequest,
) -> None:
    validator = SCOPE_TARGET_VALIDATORS.get(payload.scope_type)
    if validator is None:
        raise _not_found()
    await validator(session, str(enterprise_id), str(payload.scope_id))


@router.get(
    "/enterprises/{enterprise_id}/quota-policies",
    operation_id="listQuotaPolicies",
    response_model=QuotaPolicyListResponse,
)
async def list_quota_policies(
    enterprise_id: UUID,
    principal: Annotated[AuthPrincipal, Depends(get_current_principal)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
    limit: int = Query(default=50, ge=1, le=200),
    cursor: str | None = None,
    scope_type: QuotaScopeType | None = None,
    scope_id: UUID | None = None,
    key: str | None = None,
) -> QuotaPolicyListResponse:
    """List explicit quota-policy overrides (enterprise owner/admin only)."""

    await AuthorizationService(session).require(
        principal,
        action="enterprise.manage",
        resource_type="enterprise",
        resource_id=str(enterprise_id),
    )
    if key is not None:
        validate_quota_key(key)
    offset = cursor_offset(cursor)
    query = select(QuotaPolicy).where(QuotaPolicy.enterprise_id == str(enterprise_id))
    if scope_type is not None:
        query = query.where(QuotaPolicy.scope_type == scope_type)
    if scope_id is not None:
        query = query.where(QuotaPolicy.scope_id == str(scope_id))
    if key is not None:
        query = query.where(QuotaPolicy.key == key)
    rows = list(
        await session.scalars(
            query.order_by(
                QuotaPolicy.key,
                QuotaPolicy.scope_type,
                QuotaPolicy.scope_id,
                QuotaPolicy.id,
            )
            .limit(limit + 1)
            .offset(offset)
        )
    )
    items = [QuotaPolicyResponse.model_validate(policy) for policy in rows[:limit]]
    return QuotaPolicyListResponse(
        items=items,
        next_cursor=next_cursor(offset, limit, len(rows)),
    )


@router.put(
    "/enterprises/{enterprise_id}/quota-policies/{key}",
    operation_id="setQuotaPolicy",
    response_model=QuotaPolicyResponse,
)
async def set_quota_policy(
    enterprise_id: UUID,
    key: str,
    payload: QuotaPolicyUpsertRequest,
    idempotency_key: IdempotencyHeader,
    principal: Annotated[AuthPrincipal, Depends(get_current_principal)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> Response:
    """Upsert one quota policy override; requires owner/admin and a key header."""

    await AuthorizationService(session).require(
        principal,
        action="enterprise.manage",
        resource_type="enterprise",
        resource_id=str(enterprise_id),
    )
    validate_quota_key(key)
    claim = await begin_idempotent_write(
        session,
        enterprise_id=principal.enterprise_id,
        actor_id=principal.user_id,
        scope=f"enterprise.quota-policies.put:{enterprise_id}:{key}",
        key=idempotency_key,
        request_hash=request_fingerprint(payload),
    )
    if isinstance(claim, Response):
        return claim

    await _validate_scope_target(session, enterprise_id, payload)
    now = _utcnow()
    upserted = await upsert_quota_policy(
        session,
        enterprise_id=str(enterprise_id),
        scope_type=payload.scope_type,
        scope_id=str(payload.scope_id),
        key=key,
        value=payload.value,
        updated_by_user_id=principal.user_id,
        now=now,
    )
    policy = upserted.policy
    previous_value = upserted.previous_value
    append_audit_event(
        session,
        enterprise_id=str(enterprise_id),
        actor_id=principal.user_id,
        action="quota.policy_updated",
        resource_type="quota_policy",
        resource_id=policy.id,
        metadata={
            "key": key,
            "scope_type": payload.scope_type,
            "scope_id": str(payload.scope_id),
            "previous_value": previous_value,
            "value": policy.value,
        },
    )
    body = QuotaPolicyResponse.model_validate(policy).model_dump(mode="json")
    return await complete_idempotent_write(claim, status_code=200, body=body)
