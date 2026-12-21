"""Liveness and readiness endpoints."""

from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Response, status
from pydantic import BaseModel

from kyfab.api.dependencies import get_app_settings, get_health_service
from kyfab.core.config import Settings
from kyfab.core.health import HealthService, ProbeStatus

router = APIRouter(tags=["health"])


class LivenessResponse(BaseModel):
    """Process-level liveness response."""

    status: Literal["ok"] = "ok"
    service: str
    version: str
    environment: str
    dsh_baseline: str


class CheckResponse(BaseModel):
    """One dependency's readiness status."""

    status: ProbeStatus


class ReadinessResponse(BaseModel):
    """Aggregate readiness response."""

    status: Literal["ready", "unavailable"]
    checks: dict[str, CheckResponse]


@router.get("/health/live", response_model=LivenessResponse)
async def liveness(
    settings: Annotated[Settings, Depends(get_app_settings)],
) -> LivenessResponse:
    """Return OK whenever the API process can serve a request."""

    return LivenessResponse(
        service=settings.service_name,
        version=settings.service_version,
        environment=settings.environment,
        dsh_baseline=settings.dsh_baseline_version,
    )


@router.get(
    "/health/ready",
    response_model=ReadinessResponse,
    responses={status.HTTP_503_SERVICE_UNAVAILABLE: {"model": ReadinessResponse}},
)
async def readiness(
    response: Response,
    health_service: Annotated[HealthService, Depends(get_health_service)],
) -> ReadinessResponse:
    """Return ready only when PostgreSQL, Redis, and object storage all respond."""

    report = await health_service.readiness()
    if not report.is_ready:
        response.status_code = status.HTTP_503_SERVICE_UNAVAILABLE
    return ReadinessResponse(
        status=report.status,
        checks={name: CheckResponse(status=value) for name, value in report.checks.items()},
    )
