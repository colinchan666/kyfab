"""FastAPI dependencies backed by the application lifespan."""

from typing import cast

from fastapi import Request

from kyfab.core.config import Settings
from kyfab.core.health import HealthService


def get_app_settings(request: Request) -> Settings:
    """Return settings attached to the running application."""

    return cast(Settings, request.app.state.settings)


def get_health_service(request: Request) -> HealthService:
    """Return the process-wide readiness service."""

    return cast(HealthService, request.app.state.health_service)
