"""A-07 quota policy administration endpoints."""

from datetime import UTC, datetime
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Header, Query, Response
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from kyfab.api.dependencies import get_current_principal, get_db_session
from kyfab.api.errors import AppError
from kyfab.api.idempotency import replay_idempotent_response
from kyfab.api.pagination import cursor_offset, next_cursor
from kyfab.core.ids import new_id
from kyfab.modules.iam.authorization import AuthorizationService
from kyfab.modules.iam.models import Team, User
from kyfab.modules.iam.service import AuthPrincipal
from kyfab.modules.platform.audit import append_audit_event
from kyfab.modules.platform.idempotency import (
    claim_idempotency,
    request_fingerprint,
    store_idempotency_result,
)
from kyfab.modules.platform.models import QuotaPolicy
from kyfab.modules.platform.quotas import QuotaScopeType, validate_quota_key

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


async def _validate_scope_target(
    session: AsyncSession,
    enterprise_id: UUID,
    payload: QuotaPolicyUpsertRequest,
) -> None:
    enterprise_id_str = str(enterprise_id)
    scope_id_str = str(payload.scope_id)
    if payload.scope_type == "enterprise":
        if scope_id_str != enterprise_id_str:
            raise _not_found()
    elif payload.scope_type == "team":
        team_id = await session.scalar(
            select(Team.id).where(Team.id == scope_id_str, Team.enterprise_id == enterprise_id_str)
        )
        if team_id is None:
            raise _not_found()
    else:
        user_id = await session.scalar(
            select(User.id).where(User.id == scope_id_str, User.enterprise_id == enterprise_id_str)
        )
        if user_id is None:
            raise _not_found()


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
    claim = await claim_idempotency(
        session,
        enterprise_id=principal.enterprise_id,
        actor_id=principal.user_id,
        scope=f"enterprise.quota-policies.put:{enterprise_id}:{key}",
        key=idempotency_key,
        request_hash=request_fingerprint(payload),
    )
    if not claim.is_new:
        return replay_idempotent_response(claim)

    await _validate_scope_target(session, enterprise_id, payload)
    now = _utcnow()
    policy = await session.scalar(
        select(QuotaPolicy).where(
            QuotaPolicy.enterprise_id == str(enterprise_id),
            QuotaPolicy.scope_type == payload.scope_type,
            QuotaPolicy.scope_id == str(payload.scope_id),
            QuotaPolicy.key == key,
        )
    )
    previous_value = policy.value if policy is not None else None
    if policy is None:
        policy = QuotaPolicy(
            id=new_id(),
            enterprise_id=str(enterprise_id),
            scope_type=payload.scope_type,
            scope_id=str(payload.scope_id),
            key=key,
            value=payload.value,
            updated_by_user_id=principal.user_id,
            updated_at=now,
        )
        session.add(policy)
    else:
        policy.value = payload.value
        policy.updated_by_user_id = principal.user_id
        policy.updated_at = now
    await session.flush()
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
    await store_idempotency_result(session, claim, status_code=200, body=body)
    await session.commit()
    return JSONResponse(status_code=200, content=body)
