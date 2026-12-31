"""C-02 project and project-member APIs."""

from datetime import datetime
from typing import Annotated, Any, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, Header, Query, Response, status
from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictInt, model_validator
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from kyfab.api.dependencies import (
    get_current_principal,
    get_db_session,
    get_manager_binding_port,
)
from kyfab.api.idempotency import begin_idempotent_write, complete_idempotent_write
from kyfab.api.pagination import cursor_offset
from kyfab.api.routes.iam import _audit_event_response
from kyfab.api.routes.me import UserProfile
from kyfab.modules.iam.models import User
from kyfab.modules.iam.service import AuthPrincipal
from kyfab.modules.platform.idempotency import request_fingerprint
from kyfab.modules.platform.models import AuditEvent
from kyfab.modules.work.bindings import ManagerBindingInfo, ManagerBindingPort
from kyfab.modules.work.models import Project, ProjectMember
from kyfab.modules.work.projects import ProjectService
from kyfab.modules.work.settings import MAX_PROJECT_TTL_SECONDS

router = APIRouter(tags=["projects"])

ProjectStatus = Literal["active", "archived"]
ProjectRole = Literal["owner", "admin", "member", "viewer"]
IdempotencyHeader = Annotated[str, Header(alias="Idempotency-Key", min_length=1, max_length=255)]


class ProjectSettings(BaseModel):
    model_config = ConfigDict(extra="forbid")

    offer_ttl_seconds: StrictInt | None = Field(default=None, ge=1, le=MAX_PROJECT_TTL_SECONDS)
    execution_authorization_ttl_seconds: StrictInt | None = Field(
        default=None, ge=1, le=MAX_PROJECT_TTL_SECONDS
    )
    max_active_worker_runs: StrictInt | None = Field(default=None, ge=1)
    auto_accept_allowed: StrictBool | None = None
    tool_approval_ttl_seconds: StrictInt | None = Field(
        default=None, ge=1, le=MAX_PROJECT_TTL_SECONDS
    )

    @model_validator(mode="after")
    def reject_explicit_nulls(self) -> "ProjectSettings":
        # Contract properties are non-null integer/boolean; an explicit null is
        # invalid, not equivalent to omitting the key.
        for field in self.model_fields_set:
            if getattr(self, field) is None:
                raise ValueError(f"{field} must not be null")
        return self


class ProjectResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    enterprise_id: str
    team_id: str
    name: str
    description: str | None
    status: ProjectStatus
    state_version: int
    settings: dict[str, Any]
    created_by_user_id: str
    created_at: datetime
    updated_at: datetime


class ProjectCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=200)
    description: str | None = Field(default=None, max_length=2000)
    manager_agent_id: UUID
    manager_agent_version_id: UUID
    settings: ProjectSettings | None = None


class ProjectMemberResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    enterprise_id: str
    project_id: str
    user_id: str
    role: ProjectRole
    created_at: datetime
    user: UserProfile


class ProjectCreateResponse(BaseModel):
    project: ProjectResponse
    manager_binding_id: str
    membership: ProjectMemberResponse


class ManagerAgentReplaceRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    agent_id: UUID
    agent_version_id: UUID


class ProjectManagerBindingResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    enterprise_id: str
    project_id: str
    agent_id: str
    agent_version_id: str
    owner_user_id: str
    role: str
    status: str
    state_version: int
    auto_accept: bool
    max_concurrent_runs: int
    subscriptions: list[str]
    removed_at: datetime | None = None
    created_at: datetime
    updated_at: datetime


def _binding_response(binding: ManagerBindingInfo) -> ProjectManagerBindingResponse:
    return ProjectManagerBindingResponse(
        id=binding.id,
        enterprise_id=binding.enterprise_id,
        project_id=binding.project_id,
        agent_id=binding.agent_id,
        agent_version_id=binding.agent_version_id,
        owner_user_id=binding.owner_user_id,
        role=binding.role,
        status=binding.status,
        state_version=binding.state_version,
        auto_accept=binding.auto_accept,
        max_concurrent_runs=binding.max_concurrent_runs,
        subscriptions=list(binding.subscriptions),
        removed_at=binding.removed_at,
        created_at=binding.created_at,
        updated_at=binding.updated_at,
    )


class ProjectUpdateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    expected_version: int = Field(ge=1)
    name: str | None = Field(default=None, min_length=1, max_length=200)
    description: str | None = Field(default=None, max_length=2000)
    status: ProjectStatus | None = None
    settings: ProjectSettings | None = None

    @model_validator(mode="after")
    def require_change(self) -> "ProjectUpdateRequest":
        present = self.model_fields_set & {
            "name",
            "description",
            "status",
            "settings",
        }
        if not present:
            raise ValueError("At least one field is required")
        # Only description is nullable in the contract; name/status/settings
        # must carry real values when present.
        for field in present - {"description"}:
            if getattr(self, field) is None:
                raise ValueError(f"{field} must not be null")
        return self


class ProjectMemberListResponse(BaseModel):
    items: list[ProjectMemberResponse]
    next_cursor: str | None


class ProjectMemberAddRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    user_id: UUID
    role: ProjectRole = "member"


class ProjectMemberUpdateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    role: ProjectRole


def _project_response(project: Project) -> ProjectResponse:
    return ProjectResponse(
        id=project.id,
        enterprise_id=project.enterprise_id,
        team_id=project.team_id,
        name=project.name,
        description=project.description,
        status=project.status,  # type: ignore[arg-type]
        state_version=project.state_version,
        settings=project.settings,
        created_by_user_id=project.created_by_user_id,
        created_at=project.created_at,
        updated_at=project.updated_at,
    )


def _member_response(member: ProjectMember, user: User) -> ProjectMemberResponse:
    return ProjectMemberResponse(
        id=member.id,
        enterprise_id=member.enterprise_id,
        project_id=member.project_id,
        user_id=member.user_id,
        role=member.role,  # type: ignore[arg-type]
        created_at=member.created_at,
        user=UserProfile(
            id=user.id,
            enterprise_id=user.enterprise_id,
            email=user.email,
            display_name=user.display_name,
            enterprise_role=user.enterprise_role,
        ),
    )


async def _member_users(session: AsyncSession, members: list[ProjectMember]) -> dict[str, User]:
    users = list(
        await session.scalars(select(User).where(User.id.in_(member.user_id for member in members)))
    )
    return {user.id: user for user in users}


@router.post(
    "/teams/{team_id}/projects",
    status_code=status.HTTP_201_CREATED,
)
async def create_project(
    team_id: UUID,
    payload: ProjectCreateRequest,
    idempotency_key: IdempotencyHeader,
    principal: Annotated[AuthPrincipal, Depends(get_current_principal)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
    binding_port: Annotated[ManagerBindingPort | None, Depends(get_manager_binding_port)],
) -> Response:
    """Create a project and its manager binding in one transaction.

    Fail-closed until B-03's ``binding_port`` is mounted on
    ``app.state.manager_binding_port``: without it returns 503
    ``dependency_unavailable`` instead of creating a project without a
    real manager binding.
    """

    claim = await begin_idempotent_write(
        session,
        enterprise_id=principal.enterprise_id,
        actor_id=principal.user_id,
        scope=f"projects.create:{team_id}",
        key=idempotency_key,
        request_hash=request_fingerprint(payload),
    )
    if isinstance(claim, Response):
        return claim
    service = ProjectService(session, binding_port=binding_port)
    project, membership = await service.create_project(
        principal=principal,
        team_id=str(team_id),
        name=payload.name,
        description=payload.description,
        settings=(
            payload.settings.model_dump(exclude_unset=True) if payload.settings is not None else {}
        ),
        manager_agent_id=str(payload.manager_agent_id),
        manager_agent_version_id=str(payload.manager_agent_version_id),
    )
    user = await session.get(User, membership.user_id)
    assert user is not None
    body = ProjectCreateResponse(
        project=_project_response(project),
        manager_binding_id=project.manager_binding_id,
        membership=_member_response(membership, user),
    ).model_dump(mode="json")
    return await complete_idempotent_write(claim, status_code=201, body=body)


@router.get("/projects/{project_id}", response_model=ProjectResponse)
async def get_project(
    project_id: UUID,
    principal: Annotated[AuthPrincipal, Depends(get_current_principal)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> ProjectResponse:
    """Read a project (any project member)."""

    project = await ProjectService(session).get_project(str(project_id), principal)
    return _project_response(project)


@router.put("/projects/{project_id}/manager-agent")
async def replace_manager_agent(
    project_id: UUID,
    payload: ManagerAgentReplaceRequest,
    idempotency_key: IdempotencyHeader,
    principal: Annotated[AuthPrincipal, Depends(get_current_principal)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
    binding_port: Annotated[ManagerBindingPort | None, Depends(get_manager_binding_port)],
) -> Response:
    """Replace the project manager Agent atomically (project admin only)."""

    claim = await begin_idempotent_write(
        session,
        enterprise_id=principal.enterprise_id,
        actor_id=principal.user_id,
        scope=f"projects.manager-agent.put:{project_id}",
        key=idempotency_key,
        request_hash=request_fingerprint(payload),
    )
    if isinstance(claim, Response):
        return claim
    binding = await ProjectService(session, binding_port=binding_port).replace_manager_agent(
        principal=principal,
        project_id=str(project_id),
        agent_id=str(payload.agent_id),
        agent_version_id=str(payload.agent_version_id),
    )
    body = _binding_response(binding).model_dump(mode="json")
    return await complete_idempotent_write(claim, status_code=200, body=body)


@router.patch("/projects/{project_id}")
async def update_project(
    project_id: UUID,
    payload: ProjectUpdateRequest,
    idempotency_key: IdempotencyHeader,
    principal: Annotated[AuthPrincipal, Depends(get_current_principal)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> Response:
    """Update the project name, description, status, or settings (admin only)."""

    claim = await begin_idempotent_write(
        session,
        enterprise_id=principal.enterprise_id,
        actor_id=principal.user_id,
        scope=f"projects.patch:{project_id}",
        key=idempotency_key,
        request_hash=request_fingerprint(payload),
    )
    if isinstance(claim, Response):
        return claim
    project = await ProjectService(session).update_project(
        principal=principal,
        project_id=str(project_id),
        expected_version=payload.expected_version,
        name=payload.name,
        description=payload.description,
        clear_description=(
            "description" in payload.model_fields_set and payload.description is None
        ),
        status=payload.status,
        settings=(
            payload.settings.model_dump(exclude_unset=True)
            if payload.settings is not None
            else None
        ),
    )
    body = _project_response(project).model_dump(mode="json")
    return await complete_idempotent_write(claim, status_code=200, body=body)


@router.get("/projects/{project_id}/members")
async def list_project_members(
    project_id: UUID,
    principal: Annotated[AuthPrincipal, Depends(get_current_principal)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    cursor: str | None = None,
) -> ProjectMemberListResponse:
    """List project members (any project member)."""

    offset = cursor_offset(cursor)
    members = await ProjectService(session).list_members(
        str(project_id),
        principal,
        limit=limit + 1,
        offset=offset,
    )
    has_more = len(members) > limit
    page = members[:limit]
    users = await _member_users(session, page)
    return ProjectMemberListResponse(
        items=[
            _member_response(member, users[member.user_id])
            for member in page
            if member.user_id in users
        ],
        next_cursor=str(offset + limit) if has_more else None,
    )


@router.post(
    "/projects/{project_id}/members",
    status_code=status.HTTP_201_CREATED,
)
async def add_project_member(
    project_id: UUID,
    payload: ProjectMemberAddRequest,
    idempotency_key: IdempotencyHeader,
    principal: Annotated[AuthPrincipal, Depends(get_current_principal)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> Response:
    """Add an explicit project member (admin only)."""

    claim = await begin_idempotent_write(
        session,
        enterprise_id=principal.enterprise_id,
        actor_id=principal.user_id,
        scope=f"projects.members.add:{project_id}",
        key=idempotency_key,
        request_hash=request_fingerprint(payload),
    )
    if isinstance(claim, Response):
        return claim
    member = await ProjectService(session).add_member(
        principal=principal,
        project_id=str(project_id),
        user_id=str(payload.user_id),
        role=payload.role,
    )
    user = await session.get(User, member.user_id)
    assert user is not None
    body = _member_response(member, user).model_dump(mode="json")
    return await complete_idempotent_write(claim, status_code=201, body=body)


@router.patch("/projects/{project_id}/members/{user_id}")
async def update_project_member(
    project_id: UUID,
    user_id: UUID,
    payload: ProjectMemberUpdateRequest,
    idempotency_key: IdempotencyHeader,
    principal: Annotated[AuthPrincipal, Depends(get_current_principal)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
    binding_port: Annotated[ManagerBindingPort | None, Depends(get_manager_binding_port)],
) -> Response:
    """Change a member's project role (admin only)."""

    claim = await begin_idempotent_write(
        session,
        enterprise_id=principal.enterprise_id,
        actor_id=principal.user_id,
        scope=f"projects.members.patch:{project_id}:{user_id}",
        key=idempotency_key,
        request_hash=request_fingerprint(payload),
    )
    if isinstance(claim, Response):
        return claim
    member = await ProjectService(session, binding_port=binding_port).update_member_role(
        principal=principal,
        project_id=str(project_id),
        user_id=str(user_id),
        role=payload.role,
    )
    user = await session.get(User, member.user_id)
    assert user is not None
    body = _member_response(member, user).model_dump(mode="json")
    return await complete_idempotent_write(claim, status_code=200, body=body)


@router.delete("/projects/{project_id}/members/{user_id}", status_code=204)
async def remove_project_member(
    project_id: UUID,
    user_id: UUID,
    idempotency_key: IdempotencyHeader,
    principal: Annotated[AuthPrincipal, Depends(get_current_principal)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
    binding_port: Annotated[ManagerBindingPort | None, Depends(get_manager_binding_port)],
) -> Response:
    """Remove a project member (admin only).

    Offers held by the member are released; remaining task responsibility
    blocks the removal until those tasks are reassigned or cancelled.
    """

    claim = await begin_idempotent_write(
        session,
        enterprise_id=principal.enterprise_id,
        actor_id=principal.user_id,
        scope=f"projects.members.delete:{project_id}:{user_id}",
        key=idempotency_key,
        request_hash=request_fingerprint(None),
    )
    if isinstance(claim, Response):
        return claim
    await ProjectService(session, binding_port=binding_port).remove_member(
        principal=principal,
        project_id=str(project_id),
        user_id=str(user_id),
    )
    return await complete_idempotent_write(claim, status_code=204, body=None)


@router.get("/projects/{project_id}/audit-events")
async def list_project_audit_events(
    project_id: UUID,
    principal: Annotated[AuthPrincipal, Depends(get_current_principal)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    cursor: str | None = None,
) -> dict[str, Any]:
    """List project action audit events (admin only)."""

    project = await ProjectService(session).require_admin(
        str(project_id), principal, "project.audit.read"
    )
    offset = cursor_offset(cursor)
    events = list(
        await session.scalars(
            select(AuditEvent)
            .where(
                AuditEvent.enterprise_id == principal.enterprise_id,
                AuditEvent.project_id == project.id,
            )
            .order_by(AuditEvent.occurred_at, AuditEvent.id)
            .offset(offset)
            .limit(limit + 1)
        )
    )
    has_more = len(events) > limit
    page = events[:limit]
    return {
        "items": [_audit_event_response(event) for event in page],
        "next_cursor": str(offset + limit) if has_more else None,
    }
