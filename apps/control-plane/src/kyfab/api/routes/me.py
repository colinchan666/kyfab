"""Current user and enterprise summary for an authenticated session."""

from typing import Annotated

from fastapi import APIRouter, Depends
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from kyfab.api.dependencies import get_current_principal, get_db_session
from kyfab.modules.iam.models import Team, TeamMembership
from kyfab.modules.iam.service import AuthPrincipal

router = APIRouter(tags=["identity"])


class UserProfile(BaseModel):
    id: str
    enterprise_id: str
    email: str
    display_name: str
    enterprise_role: str


class EnterpriseProfile(BaseModel):
    id: str
    name: str
    slug: str


class TeamSummary(BaseModel):
    id: str
    name: str
    slug: str
    role: str


class ProjectSummary(BaseModel):
    id: str
    name: str
    team_id: str
    role: str


class MeResponse(BaseModel):
    user: UserProfile
    enterprise: EnterpriseProfile
    teams: list[TeamSummary]
    projects: list[ProjectSummary]


@router.get("/me", response_model=MeResponse)
async def me(
    principal: Annotated[AuthPrincipal, Depends(get_current_principal)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> MeResponse:
    """Return the user, enterprise, and visible membership summaries."""

    rows = await session.execute(
        select(Team.id, Team.name, Team.slug, TeamMembership.role)
        .join(Team, Team.id == TeamMembership.team_id)
        .where(
            TeamMembership.user_id == principal.user_id,
            TeamMembership.enterprise_id == principal.enterprise_id,
            Team.status == "active",
        )
        .order_by(Team.created_at, Team.id)
    )
    teams = [
        TeamSummary(id=team_id, name=name, slug=slug, role=role)
        for team_id, name, slug, role in rows
    ]
    # C-02 owns project memberships; no project model exists in the A-owned
    # control-plane slice yet, so this is the correct empty visible summary.
    return MeResponse(
        user=UserProfile(
            id=principal.user_id,
            enterprise_id=principal.enterprise_id,
            email=principal.email,
            display_name=principal.display_name,
            enterprise_role=principal.enterprise_role,
        ),
        enterprise=EnterpriseProfile(
            id=principal.enterprise_id,
            name=principal.enterprise_name,
            slug=principal.enterprise_slug,
        ),
        teams=teams,
        projects=[],
    )
