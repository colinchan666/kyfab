"""FastAPI dependencies backed by the application lifespan."""

from collections.abc import AsyncIterator
from typing import Annotated, cast

from fastapi import Depends, Header, Request
from sqlalchemy.ext.asyncio import AsyncSession

from kyfab.api.errors import AppError
from kyfab.core.config import Settings
from kyfab.core.health import HealthService
from kyfab.core.infrastructure import Infrastructure
from kyfab.modules.iam.offboarding import UserOffboardingGuard
from kyfab.modules.iam.oidc import OIDCClient
from kyfab.modules.iam.service import AuthPrincipal, AuthService
from kyfab.modules.work.bindings import ManagerBindingPort


def get_app_settings(request: Request) -> Settings:
    """Return settings attached to the running application."""

    return cast(Settings, request.app.state.settings)


def get_health_service(request: Request) -> HealthService:
    """Return the process-wide readiness service."""

    return cast(HealthService, request.app.state.health_service)


def get_oidc_client(request: Request) -> OIDCClient:
    """Return the app's configured OIDC client (network calls are lazy)."""

    return cast(OIDCClient, request.app.state.oidc_client)


def get_manager_binding_port(request: Request) -> ManagerBindingPort | None:
    """Return B-03's manager binding port if the app lifespan attached one."""

    return getattr(request.app.state, "manager_binding_port", None)


def get_user_offboarding_guard(request: Request) -> UserOffboardingGuard | None:
    """Return the project-domain guard if the app attached one."""

    return getattr(request.app.state, "user_offboarding_guard", None)


async def get_db_session(request: Request) -> AsyncIterator[AsyncSession]:
    """Yield one request-scoped database session for domain routes."""

    infrastructure = cast(Infrastructure, request.app.state.infrastructure)
    async with infrastructure.database.session_factory() as session:
        yield session


def get_auth_service(request: Request) -> AuthService:
    """Build the A-03 auth service for the current request."""

    infrastructure = cast(Infrastructure, request.app.state.infrastructure)
    return AuthService(
        session_factory=infrastructure.database.session_factory,
        settings=get_app_settings(request),
        oidc_client=get_oidc_client(request),
        cache=infrastructure.cache,
    )


async def get_current_principal(
    auth_service: Annotated[AuthService, Depends(get_auth_service)],
    authorization: Annotated[str | None, Header(alias="Authorization")] = None,
) -> AuthPrincipal:
    """Resolve a strict ``Authorization: Bearer <token>`` header."""

    if not authorization:
        raise AppError("unauthenticated", "Authentication is required", status_code=401)
    scheme, separator, token = authorization.partition(" ")
    token = token.strip()
    if not separator or scheme.lower() != "bearer" or not token:
        raise AppError("unauthenticated", "Authentication is required", status_code=401)
    return await auth_service.authenticate_access_token(token)
