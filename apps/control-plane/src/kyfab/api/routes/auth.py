"""OIDC authorization and opaque session endpoints."""

from datetime import datetime
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Request, Response, status
from fastapi.responses import RedirectResponse
from pydantic import BaseModel, ConfigDict, Field

from kyfab.api.dependencies import get_auth_service, get_current_principal
from kyfab.api.errors import AppError
from kyfab.modules.iam.service import (
    AuthPrincipal,
    AuthService,
    TokenBundle,
)

router = APIRouter(tags=["auth"])


class OIDCLoginStartRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    enterprise_slug: str = Field(
        min_length=1,
        max_length=80,
        pattern=r"^[a-z0-9][a-z0-9-]*$",
    )
    # The desktop must verify this value against its own pending login attempt
    # when the deep link returns; it binds an unsolicited deep link to the user.
    client_state: str = Field(min_length=16, max_length=500)


class OIDCLoginStartResponse(BaseModel):
    authorization_url: str
    expires_at: datetime


class SessionExchangeRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    ticket: str = Field(min_length=1, max_length=200)


class SessionRefreshRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    refresh_token: str = Field(min_length=1, max_length=200)


class TokenResponse(BaseModel):
    access_token: str
    refresh_token: str
    token_type: Literal["Bearer"] = "Bearer"
    expires_in: int
    refresh_expires_in: int


def _token_response(tokens: TokenBundle) -> TokenResponse:
    return TokenResponse(
        access_token=tokens.access_token,
        refresh_token=tokens.refresh_token,
        token_type="Bearer",
        expires_in=tokens.expires_in,
        refresh_expires_in=tokens.refresh_expires_in,
    )


def _no_store(response: Response) -> None:
    response.headers["Cache-Control"] = "no-store"
    response.headers["Pragma"] = "no-cache"


@router.post("/oidc/start", response_model=OIDCLoginStartResponse)
async def start_oidc_login(
    payload: OIDCLoginStartRequest,
    request: Request,
    response: Response,
    auth_service: Annotated[AuthService, Depends(get_auth_service)],
) -> OIDCLoginStartResponse:
    """Return the provider URL for a desktop system-browser login."""

    login = await auth_service.start_oidc_login(
        enterprise_slug=payload.enterprise_slug,
        client_state=payload.client_state,
        client_ip=request.client.host if request.client else "unknown",
    )
    _no_store(response)
    return OIDCLoginStartResponse(
        authorization_url=login.authorization_url,
        expires_at=login.expires_at,
    )


@router.get("/oidc/callback")
async def finish_oidc_login(
    auth_service: Annotated[AuthService, Depends(get_auth_service)],
    code: str | None = None,
    state: str | None = None,
    error: str | None = None,
) -> RedirectResponse:
    """Consume the OIDC callback and redirect to the desktop deep link."""

    if error:
        raise AppError(
            "oidc_authorization_denied",
            "OIDC authorization was not completed",
            status_code=400,
        )
    if not code or not state:
        raise AppError(
            "invalid_oidc_callback",
            "OIDC callback is missing required parameters",
            status_code=400,
        )
    deep_link = await auth_service.complete_oidc_callback(code=code, state=state)
    redirect = RedirectResponse(deep_link, status_code=status.HTTP_302_FOUND)
    redirect.headers["Cache-Control"] = "no-store"
    redirect.headers["Pragma"] = "no-cache"
    return redirect


@router.post("/session/exchange", response_model=TokenResponse)
async def exchange_login_ticket(
    payload: SessionExchangeRequest,
    response: Response,
    auth_service: Annotated[AuthService, Depends(get_auth_service)],
) -> TokenResponse:
    """Exchange the one-time deep-link ticket for access and refresh tokens."""

    tokens = await auth_service.exchange_login_ticket(payload.ticket)
    _no_store(response)
    return _token_response(tokens)


@router.post("/session/refresh", response_model=TokenResponse)
async def refresh_session(
    payload: SessionRefreshRequest,
    response: Response,
    auth_service: Annotated[AuthService, Depends(get_auth_service)],
) -> TokenResponse:
    """Rotate an opaque refresh token and return a new token pair."""

    tokens = await auth_service.refresh_session(payload.refresh_token)
    _no_store(response)
    return _token_response(tokens)


@router.post("/logout", status_code=status.HTTP_204_NO_CONTENT)
async def logout(
    principal: Annotated[AuthPrincipal, Depends(get_current_principal)],
    auth_service: Annotated[AuthService, Depends(get_auth_service)],
) -> Response:
    """Revoke only the session that authenticated this request."""

    await auth_service.logout(principal.session_id)
    return Response(status_code=status.HTTP_204_NO_CONTENT)
