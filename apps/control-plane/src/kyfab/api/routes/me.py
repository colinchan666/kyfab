"""Current user and enterprise summary for an authenticated session."""

from typing import Annotated

from fastapi import APIRouter, Depends
from pydantic import BaseModel

from kyfab.api.dependencies import get_current_principal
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


class MeResponse(BaseModel):
    user: UserProfile
    enterprise: EnterpriseProfile


@router.get("/me", response_model=MeResponse)
async def me(
    principal: Annotated[AuthPrincipal, Depends(get_current_principal)],
) -> MeResponse:
    """Return the user and enterprise bound to the bearer session."""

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
    )
