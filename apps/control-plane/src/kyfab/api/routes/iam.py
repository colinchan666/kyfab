"""A-04 enterprise, team, membership, and audit governance APIs."""

from datetime import UTC, datetime
from typing import Annotated, Any, Literal, cast
from uuid import UUID

from fastapi import APIRouter, Depends, Header, Query, Response, status
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from kyfab.api.dependencies import get_current_principal, get_db_session
from kyfab.api.errors import AppError
from kyfab.api.routes.me import UserProfile
from kyfab.core.ids import new_id
from kyfab.modules.iam.authorization import AuthorizationService
from kyfab.modules.iam.models import Enterprise, Team, TeamMembership, User
from kyfab.modules.iam.service import AuthPrincipal
from kyfab.modules.platform.audit import append_audit_event
from kyfab.modules.platform.idempotency import (
    IdempotencyClaim,
    claim_idempotency,
    request_fingerprint,
    store_idempotency_result,
)
from kyfab.modules.platform.models import AuditEvent

router = APIRouter(tags=["iam"])

TeamRole = Literal["owner", "admin", "member"]
EnterpriseRole = Literal["owner", "admin", "member"]
UserStatus = Literal["active", "disabled"]
IdempotencyHeader = Annotated[str, Header(alias="Idempotency-Key", min_length=1, max_length=255)]


class EnterpriseResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    name: str
    slug: str
    status: str
    settings: dict[str, Any]
    created_at: datetime
    updated_at: datetime


class EnterpriseUpdateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str | None = Field(default=None, min_length=1, max_length=200)
    settings: dict[str, Any] | None = None


class EnterpriseUserResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    enterprise_id: str
    email: str
    display_name: str
    enterprise_role: EnterpriseRole
    status: UserStatus
    created_at: datetime
    updated_at: datetime


class EnterpriseUserListResponse(BaseModel):
    items: list[EnterpriseUserResponse]
    next_cursor: str | None


class EnterpriseUserUpdateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    enterprise_role: EnterpriseRole | None = None
    status: UserStatus | None = None

    @model_validator(mode="after")
    def require_change(self) -> "EnterpriseUserUpdateRequest":
        if self.enterprise_role is None and self.status is None:
            raise ValueError("At least one of enterprise_role or status is required")
        return self


class TeamCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=200)
    slug: str = Field(min_length=1, max_length=80, pattern=r"^[a-z0-9][a-z0-9-]*$")


class TeamUpdateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str | None = Field(default=None, min_length=1, max_length=200)
    status: Literal["active", "archived"] | None = None

    @model_validator(mode="after")
    def require_change(self) -> "TeamUpdateRequest":
        if self.name is None and self.status is None:
            raise ValueError("At least one of name or status is required")
        return self


class TeamResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    enterprise_id: str
    name: str
    slug: str
    status: str
    created_at: datetime


class TeamListResponse(BaseModel):
    items: list[TeamResponse]
    next_cursor: str | None


class TeamMemberCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    user_id: UUID
    role: TeamRole = "member"


class TeamMemberUpdateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    role: TeamRole


class TeamMemberResponse(BaseModel):
    id: str
    enterprise_id: str
    team_id: str
    user_id: str
    role: TeamRole
    created_at: datetime
    user: UserProfile


class TeamMemberListResponse(BaseModel):
    items: list[TeamMemberResponse]
    next_cursor: str | None


class AuditEventResponse(BaseModel):
    id: str
    enterprise_id: str
    team_id: str | None
    project_id: str | None
    actor_type: str
    actor_id: str
    action: str
    resource_type: str
    resource_id: str
    result: str
    metadata: dict[str, Any]
    occurred_at: datetime


class AuditEventListResponse(BaseModel):
    items: list[AuditEventResponse]
    next_cursor: str | None


def _not_found() -> AppError:
    return AppError("not_found", "Resource not found", status_code=404)


def _utcnow() -> datetime:
    return datetime.now(UTC)


def _cursor_offset(cursor: str | None) -> int:
    if cursor is None:
        return 0
    try:
        offset = int(cursor)
    except ValueError as exc:
        raise AppError("validation_failed", "Invalid cursor", status_code=400) from exc
    if offset < 0:
        raise AppError("validation_failed", "Invalid cursor", status_code=400)
    return offset


def _next_cursor(offset: int, limit: int, row_count: int) -> str | None:
    return str(offset + limit) if row_count > limit else None


async def _get_enterprise(
    session: AsyncSession,
    principal: AuthPrincipal,
    enterprise_id: UUID,
) -> Enterprise:
    enterprise_id_str = str(enterprise_id)
    if enterprise_id_str != principal.enterprise_id:
        raise _not_found()
    enterprise = await session.get(Enterprise, enterprise_id_str)
    if enterprise is None:
        raise _not_found()
    return enterprise


async def _get_team(
    session: AsyncSession,
    principal: AuthPrincipal,
    team_id: UUID,
) -> Team:
    team = await session.scalar(
        select(Team).where(Team.id == str(team_id), Team.enterprise_id == principal.enterprise_id)
    )
    if team is None:
        raise _not_found()
    return team


async def _get_membership(
    session: AsyncSession,
    team_id: str,
    user_id: str,
) -> TeamMembership | None:
    return await session.scalar(
        select(TeamMembership).where(
            TeamMembership.team_id == team_id,
            TeamMembership.user_id == user_id,
        )
    )


def _user_profile(user: User) -> UserProfile:
    return UserProfile(
        id=user.id,
        enterprise_id=user.enterprise_id,
        email=user.email,
        display_name=user.display_name,
        enterprise_role=user.enterprise_role,
    )


def _enterprise_user_response(user: User) -> EnterpriseUserResponse:
    return EnterpriseUserResponse(
        id=user.id,
        enterprise_id=user.enterprise_id,
        email=user.email,
        display_name=user.display_name,
        enterprise_role=cast(EnterpriseRole, user.enterprise_role),
        status=cast(UserStatus, user.status),
        created_at=user.created_at,
        updated_at=user.updated_at,
    )


async def _ensure_active_owner_remains(
    session: AsyncSession,
    *,
    enterprise_id: str,
    user: User,
    new_role: str,
    new_status: str,
) -> None:
    if user.enterprise_role != "owner" or user.status != "active":
        return
    if new_role == "owner" and new_status == "active":
        return
    active_owners = list(
        await session.scalars(
            select(User)
            .where(
                User.enterprise_id == enterprise_id,
                User.enterprise_role == "owner",
                User.status == "active",
            )
            .with_for_update()
        )
    )
    if len(active_owners) <= 1:
        raise AppError(
            "state_conflict",
            "An enterprise must retain at least one active owner",
            status_code=409,
        )


def _team_member_response(
    membership: TeamMembership,
    user: User,
) -> TeamMemberResponse:
    return TeamMemberResponse(
        id=membership.id,
        enterprise_id=membership.enterprise_id,
        team_id=membership.team_id,
        user_id=membership.user_id,
        role=cast(TeamRole, membership.role),
        created_at=membership.created_at,
        user=_user_profile(user),
    )


def _audit_event_response(event: AuditEvent) -> AuditEventResponse:
    return AuditEventResponse(
        id=event.id,
        enterprise_id=event.enterprise_id,
        team_id=event.team_id,
        project_id=event.project_id,
        actor_type=event.actor_type,
        actor_id=event.actor_id,
        action=event.action,
        resource_type=event.resource_type,
        resource_id=event.resource_id,
        result=event.result,
        metadata=event.metadata_,
        occurred_at=event.occurred_at,
    )


def _replay_idempotent(claim: IdempotencyClaim) -> Response:
    if claim.record.response_status is None:
        raise AppError(
            "idempotency_conflict",
            "Idempotency request is still in progress",
            status_code=409,
        )
    if claim.record.response_status == status.HTTP_204_NO_CONTENT:
        return Response(status_code=status.HTTP_204_NO_CONTENT)
    if claim.record.response_body is None:
        raise AppError(
            "idempotency_conflict",
            "Idempotency response is unavailable",
            status_code=409,
        )
    return JSONResponse(
        status_code=claim.record.response_status,
        content=claim.record.response_body,
    )


@router.get("/enterprises/{enterprise_id}", response_model=EnterpriseResponse)
async def get_enterprise(
    enterprise_id: UUID,
    principal: Annotated[AuthPrincipal, Depends(get_current_principal)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> EnterpriseResponse:
    """Read an enterprise to any active member of that enterprise."""

    enterprise = await _get_enterprise(session, principal, enterprise_id)
    AuthorizationService(session).require_enterprise(principal, enterprise, "enterprise.read")
    return EnterpriseResponse.model_validate(enterprise)


@router.patch("/enterprises/{enterprise_id}", response_model=EnterpriseResponse)
async def update_enterprise(
    enterprise_id: UUID,
    payload: EnterpriseUpdateRequest,
    idempotency_key: IdempotencyHeader,
    principal: Annotated[AuthPrincipal, Depends(get_current_principal)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> Response:
    """Update the enterprise name or settings (owner/admin only)."""

    enterprise = await _get_enterprise(session, principal, enterprise_id)
    AuthorizationService(session).require_enterprise(principal, enterprise, "enterprise.manage")
    claim = await claim_idempotency(
        session,
        enterprise_id=principal.enterprise_id,
        actor_id=principal.user_id,
        scope=f"enterprise.patch:{enterprise.id}",
        key=idempotency_key,
        request_hash=request_fingerprint(payload),
    )
    if not claim.is_new:
        return _replay_idempotent(claim)

    changed: list[str] = []
    if payload.name is not None:
        enterprise.name = payload.name
        changed.append("name")
    if payload.settings is not None:
        enterprise.settings = payload.settings
        changed.append("settings")
    enterprise.updated_at = _utcnow()
    append_audit_event(
        session,
        enterprise_id=principal.enterprise_id,
        actor_id=principal.user_id,
        action="enterprise.updated",
        resource_type="enterprise",
        resource_id=enterprise.id,
        metadata={"fields": changed},
    )
    await session.flush()
    body = EnterpriseResponse.model_validate(enterprise).model_dump(mode="json")
    await store_idempotency_result(session, claim, status_code=200, body=body)
    await session.commit()
    return JSONResponse(status_code=200, content=body)


@router.get(
    "/enterprises/{enterprise_id}/users",
    response_model=EnterpriseUserListResponse,
)
async def list_enterprise_users(
    enterprise_id: UUID,
    principal: Annotated[AuthPrincipal, Depends(get_current_principal)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
    limit: int = Query(default=50, ge=1, le=200),
    cursor: str | None = None,
) -> EnterpriseUserListResponse:
    """List enterprise users for any active member of the enterprise."""

    enterprise = await _get_enterprise(session, principal, enterprise_id)
    AuthorizationService(session).require_enterprise(principal, enterprise, "enterprise.read")
    offset = _cursor_offset(cursor)
    rows = list(
        await session.scalars(
            select(User)
            .where(User.enterprise_id == enterprise.id)
            .order_by(User.created_at, User.id)
            .limit(limit + 1)
            .offset(offset)
        )
    )
    items = [_enterprise_user_response(user) for user in rows[:limit]]
    return EnterpriseUserListResponse(
        items=items,
        next_cursor=_next_cursor(offset, limit, len(rows)),
    )


@router.patch(
    "/enterprises/{enterprise_id}/users/{user_id}",
    response_model=EnterpriseUserResponse,
)
async def update_enterprise_user(
    enterprise_id: UUID,
    user_id: UUID,
    payload: EnterpriseUserUpdateRequest,
    idempotency_key: IdempotencyHeader,
    principal: Annotated[AuthPrincipal, Depends(get_current_principal)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> Response:
    """Update an enterprise user's role or status (enterprise owner/admin only)."""

    enterprise = await _get_enterprise(session, principal, enterprise_id)
    AuthorizationService(session).require_enterprise(
        principal, enterprise, "enterprise.user.manage"
    )
    claim = await claim_idempotency(
        session,
        enterprise_id=principal.enterprise_id,
        actor_id=principal.user_id,
        scope=f"enterprise.users.update:{enterprise.id}:{user_id}",
        key=idempotency_key,
        request_hash=request_fingerprint(payload),
    )
    if not claim.is_new:
        return _replay_idempotent(claim)

    user = await session.scalar(
        select(User).where(User.id == str(user_id), User.enterprise_id == enterprise.id)
    )
    if user is None:
        raise _not_found()

    new_role = (
        payload.enterprise_role if payload.enterprise_role is not None else user.enterprise_role
    )
    new_status = payload.status if payload.status is not None else user.status
    await _ensure_active_owner_remains(
        session,
        enterprise_id=enterprise.id,
        user=user,
        new_role=new_role,
        new_status=new_status,
    )

    changed: list[str] = []
    if payload.enterprise_role is not None:
        user.enterprise_role = payload.enterprise_role
        changed.append("enterprise_role")
    if payload.status is not None:
        user.status = payload.status
        changed.append("status")
    user.updated_at = _utcnow()
    await session.flush()
    append_audit_event(
        session,
        enterprise_id=enterprise.id,
        actor_id=principal.user_id,
        action="enterprise.user_updated",
        resource_type="enterprise_user",
        resource_id=user.id,
        metadata={
            "user_id": user.id,
            "fields": changed,
            "enterprise_role": user.enterprise_role,
            "status": user.status,
        },
    )
    body = _enterprise_user_response(user).model_dump(mode="json")
    await store_idempotency_result(session, claim, status_code=200, body=body)
    await session.commit()
    return JSONResponse(status_code=200, content=body)


@router.get(
    "/enterprises/{enterprise_id}/teams",
    response_model=TeamListResponse,
)
async def list_teams(
    enterprise_id: UUID,
    principal: Annotated[AuthPrincipal, Depends(get_current_principal)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
    limit: int = Query(default=50, ge=1, le=200),
    cursor: str | None = None,
) -> TeamListResponse:
    """List teams in the caller's enterprise with offset cursor pagination."""

    enterprise = await _get_enterprise(session, principal, enterprise_id)
    AuthorizationService(session).require_enterprise(principal, enterprise, "enterprise.read")
    offset = _cursor_offset(cursor)
    rows = list(
        await session.scalars(
            select(Team)
            .where(Team.enterprise_id == enterprise.id)
            .order_by(Team.created_at, Team.id)
            .limit(limit + 1)
            .offset(offset)
        )
    )
    items = [TeamResponse.model_validate(team) for team in rows[:limit]]
    return TeamListResponse(
        items=items,
        next_cursor=_next_cursor(offset, limit, len(rows)),
    )


@router.post(
    "/enterprises/{enterprise_id}/teams",
    status_code=status.HTTP_201_CREATED,
    response_model=TeamResponse,
)
async def create_team(
    enterprise_id: UUID,
    payload: TeamCreateRequest,
    idempotency_key: IdempotencyHeader,
    principal: Annotated[AuthPrincipal, Depends(get_current_principal)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> Response:
    """Create a team and make its creator the first team owner."""

    enterprise = await _get_enterprise(session, principal, enterprise_id)
    AuthorizationService(session).require_enterprise(principal, enterprise, "team.create")
    claim = await claim_idempotency(
        session,
        enterprise_id=principal.enterprise_id,
        actor_id=principal.user_id,
        scope=f"enterprise.teams.create:{enterprise.id}",
        key=idempotency_key,
        request_hash=request_fingerprint(payload),
    )
    if not claim.is_new:
        return _replay_idempotent(claim)

    existing = await session.scalar(
        select(Team).where(
            Team.enterprise_id == enterprise.id,
            Team.slug == payload.slug,
        )
    )
    if existing is not None:
        raise AppError("conflict", "Team slug already exists", status_code=409)

    team = Team(
        id=new_id(),
        enterprise_id=enterprise.id,
        name=payload.name,
        slug=payload.slug,
        status="active",
    )
    session.add(team)
    try:
        await session.flush()
    except IntegrityError as exc:
        raise AppError("conflict", "Team slug already exists", status_code=409) from exc
    session.add(
        TeamMembership(
            id=new_id(),
            enterprise_id=enterprise.id,
            team_id=team.id,
            user_id=principal.user_id,
            role="owner",
        )
    )
    await session.flush()
    append_audit_event(
        session,
        enterprise_id=enterprise.id,
        team_id=team.id,
        actor_id=principal.user_id,
        action="team.created",
        resource_type="team",
        resource_id=team.id,
        metadata={"slug": team.slug},
    )
    body = TeamResponse.model_validate(team).model_dump(mode="json")
    await store_idempotency_result(session, claim, status_code=201, body=body)
    await session.commit()
    return JSONResponse(status_code=201, content=body)


@router.patch("/teams/{team_id}", response_model=TeamResponse)
async def update_team(
    team_id: UUID,
    payload: TeamUpdateRequest,
    idempotency_key: IdempotencyHeader,
    principal: Annotated[AuthPrincipal, Depends(get_current_principal)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> Response:
    """Update a team's name or status (team owner/admin only)."""

    team = await _get_team(session, principal, team_id)
    await AuthorizationService(session).require(
        principal, action="team.manage", resource_type="team", resource_id=team.id
    )
    claim = await claim_idempotency(
        session,
        enterprise_id=principal.enterprise_id,
        actor_id=principal.user_id,
        scope=f"team.update:{team.id}",
        key=idempotency_key,
        request_hash=request_fingerprint(payload),
    )
    if not claim.is_new:
        return _replay_idempotent(claim)

    changed: list[str] = []
    if payload.name is not None:
        team.name = payload.name
        changed.append("name")
    if payload.status is not None:
        team.status = payload.status
        changed.append("status")
    await session.flush()
    append_audit_event(
        session,
        enterprise_id=principal.enterprise_id,
        team_id=team.id,
        actor_id=principal.user_id,
        action="team.updated",
        resource_type="team",
        resource_id=team.id,
        metadata={"fields": changed},
    )
    body = TeamResponse.model_validate(team).model_dump(mode="json")
    await store_idempotency_result(session, claim, status_code=200, body=body)
    await session.commit()
    return JSONResponse(status_code=200, content=body)


@router.get(
    "/teams/{team_id}/members",
    response_model=TeamMemberListResponse,
)
async def list_team_members(
    team_id: UUID,
    principal: Annotated[AuthPrincipal, Depends(get_current_principal)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
    limit: int = Query(default=50, ge=1, le=200),
    cursor: str | None = None,
) -> TeamMemberListResponse:
    """List team memberships for members of the team."""

    team = await _get_team(session, principal, team_id)
    await AuthorizationService(session).require(
        principal, action="team.member.read", resource_type="team", resource_id=team.id
    )
    offset = _cursor_offset(cursor)
    rows = list(
        await session.execute(
            select(TeamMembership, User)
            .join(User, User.id == TeamMembership.user_id)
            .where(TeamMembership.team_id == team.id)
            .order_by(TeamMembership.created_at, TeamMembership.id)
            .limit(limit + 1)
            .offset(offset)
        )
    )
    items = [_team_member_response(membership, user) for membership, user in rows[:limit]]
    return TeamMemberListResponse(
        items=items,
        next_cursor=_next_cursor(offset, limit, len(rows)),
    )


@router.post(
    "/teams/{team_id}/members",
    status_code=status.HTTP_201_CREATED,
    response_model=TeamMemberResponse,
)
async def add_team_member(
    team_id: UUID,
    payload: TeamMemberCreateRequest,
    idempotency_key: IdempotencyHeader,
    principal: Annotated[AuthPrincipal, Depends(get_current_principal)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> Response:
    """Add an active user from the same enterprise to a team."""

    team = await _get_team(session, principal, team_id)
    await AuthorizationService(session).require(
        principal, action="team.member.manage", resource_type="team", resource_id=team.id
    )
    claim = await claim_idempotency(
        session,
        enterprise_id=principal.enterprise_id,
        actor_id=principal.user_id,
        scope=f"team.members.create:{team.id}",
        key=idempotency_key,
        request_hash=request_fingerprint(payload),
    )
    if not claim.is_new:
        return _replay_idempotent(claim)

    user = await session.scalar(
        select(User).where(
            User.id == str(payload.user_id),
            User.enterprise_id == principal.enterprise_id,
            User.status == "active",
        )
    )
    if user is None:
        raise _not_found()
    existing = await _get_membership(session, team.id, user.id)
    if existing is not None:
        raise AppError("conflict", "User is already a team member", status_code=409)

    membership = TeamMembership(
        id=new_id(),
        enterprise_id=team.enterprise_id,
        team_id=team.id,
        user_id=user.id,
        role=payload.role,
    )
    session.add(membership)
    try:
        await session.flush()
    except IntegrityError as exc:
        raise AppError("conflict", "User is already a team member", status_code=409) from exc
    append_audit_event(
        session,
        enterprise_id=principal.enterprise_id,
        team_id=team.id,
        actor_id=principal.user_id,
        action="team.member_added",
        resource_type="team_membership",
        resource_id=membership.id,
        metadata={"user_id": user.id, "role": membership.role},
    )
    body = _team_member_response(membership, user).model_dump(mode="json")
    await store_idempotency_result(session, claim, status_code=201, body=body)
    await session.commit()
    return JSONResponse(status_code=201, content=body)


@router.patch(
    "/teams/{team_id}/members/{user_id}",
    response_model=TeamMemberResponse,
)
async def update_team_member(
    team_id: UUID,
    user_id: UUID,
    payload: TeamMemberUpdateRequest,
    idempotency_key: IdempotencyHeader,
    principal: Annotated[AuthPrincipal, Depends(get_current_principal)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> Response:
    """Change a team member's role (team owner/admin only)."""

    team = await _get_team(session, principal, team_id)
    await AuthorizationService(session).require(
        principal, action="team.member.manage", resource_type="team", resource_id=team.id
    )
    claim = await claim_idempotency(
        session,
        enterprise_id=principal.enterprise_id,
        actor_id=principal.user_id,
        scope=f"team.members.update:{team.id}:{user_id}",
        key=idempotency_key,
        request_hash=request_fingerprint(payload),
    )
    if not claim.is_new:
        return _replay_idempotent(claim)

    membership = await _get_membership(session, team.id, str(user_id))
    if membership is None:
        raise _not_found()
    user = await session.get(User, membership.user_id)
    if user is None:
        raise _not_found()
    previous_role = membership.role
    membership.role = payload.role
    await session.flush()
    append_audit_event(
        session,
        enterprise_id=principal.enterprise_id,
        team_id=team.id,
        actor_id=principal.user_id,
        action="team.member_role_changed",
        resource_type="team_membership",
        resource_id=membership.id,
        metadata={
            "user_id": membership.user_id,
            "from": previous_role,
            "to": membership.role,
        },
    )
    body = _team_member_response(membership, user).model_dump(mode="json")
    await store_idempotency_result(session, claim, status_code=200, body=body)
    await session.commit()
    return JSONResponse(status_code=200, content=body)


@router.delete(
    "/teams/{team_id}/members/{user_id}",
    status_code=status.HTTP_204_NO_CONTENT,
)
async def remove_team_member(
    team_id: UUID,
    user_id: UUID,
    idempotency_key: IdempotencyHeader,
    principal: Annotated[AuthPrincipal, Depends(get_current_principal)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> Response:
    """Remove one user from a team (team owner/admin only)."""

    team = await _get_team(session, principal, team_id)
    await AuthorizationService(session).require(
        principal, action="team.member.manage", resource_type="team", resource_id=team.id
    )
    claim = await claim_idempotency(
        session,
        enterprise_id=principal.enterprise_id,
        actor_id=principal.user_id,
        scope=f"team.members.delete:{team.id}:{user_id}",
        key=idempotency_key,
        request_hash=request_fingerprint(None),
    )
    if not claim.is_new:
        return _replay_idempotent(claim)

    membership = await _get_membership(session, team.id, str(user_id))
    if membership is None:
        raise _not_found()
    await session.delete(membership)
    append_audit_event(
        session,
        enterprise_id=principal.enterprise_id,
        team_id=team.id,
        actor_id=principal.user_id,
        action="team.member_removed",
        resource_type="team_membership",
        resource_id=membership.id,
        metadata={"user_id": membership.user_id},
    )
    await store_idempotency_result(session, claim, status_code=204, body=None)
    await session.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get(
    "/enterprises/{enterprise_id}/audit-events",
    response_model=AuditEventListResponse,
)
async def list_audit_events(
    enterprise_id: UUID,
    principal: Annotated[AuthPrincipal, Depends(get_current_principal)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
    limit: int = Query(default=50, ge=1, le=200),
    cursor: str | None = None,
) -> AuditEventListResponse:
    """List enterprise audit events for enterprise owners/admins."""

    enterprise = await _get_enterprise(session, principal, enterprise_id)
    AuthorizationService(session).require_enterprise(principal, enterprise, "enterprise.audit.read")
    offset = _cursor_offset(cursor)
    rows = list(
        await session.scalars(
            select(AuditEvent)
            .where(AuditEvent.enterprise_id == enterprise.id)
            .order_by(AuditEvent.occurred_at, AuditEvent.id)
            .limit(limit + 1)
            .offset(offset)
        )
    )
    items = [_audit_event_response(event) for event in rows[:limit]]
    return AuditEventListResponse(
        items=items,
        next_cursor=_next_cursor(offset, limit, len(rows)),
    )
