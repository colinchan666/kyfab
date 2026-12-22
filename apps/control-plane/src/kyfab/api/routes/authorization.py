"""A-05 public permission-query endpoint."""

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.ext.asyncio import AsyncSession

from kyfab.api.dependencies import get_current_principal, get_db_session
from kyfab.modules.iam.authorization import (
    AuthorizationService,
    PermissionReason,
    PermissionRole,
)
from kyfab.modules.iam.service import AuthPrincipal

router = APIRouter(tags=["authorization"])


class PermissionResource(BaseModel):
    model_config = ConfigDict(extra="forbid")

    type: str = Field(min_length=1, max_length=80)
    id: UUID


class PermissionQueryRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    action: str = Field(
        min_length=3,
        max_length=160,
        pattern=r"^[a-z][a-z0-9-]*(\.[a-z][a-z0-9-]*)+$",
    )
    resource: PermissionResource


class PermissionDecisionResponse(BaseModel):
    allowed: bool
    action: str
    resource: PermissionResource
    reason: PermissionReason
    role: PermissionRole | None


@router.post(
    "/authz/query",
    operation_id="queryPermission",
    response_model=PermissionDecisionResponse,
)
async def query_permission(
    payload: PermissionQueryRequest,
    principal: Annotated[AuthPrincipal, Depends(get_current_principal)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> PermissionDecisionResponse:
    """Evaluate one action/resource permission for the authenticated actor."""

    result = await AuthorizationService(session).query(
        principal,
        action=payload.action,
        resource_type=payload.resource.type,
        resource_id=str(payload.resource.id),
    )
    return PermissionDecisionResponse(
        allowed=result.allowed,
        action=payload.action,
        resource=payload.resource,
        reason=result.reason,
        role=result.role,
    )
