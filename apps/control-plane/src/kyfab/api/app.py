"""FastAPI application factory for the Kyfab control plane."""

import asyncio
import contextlib
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

from fastapi import FastAPI

from kyfab.api.errors import register_exception_handlers
from kyfab.api.middleware import request_id_middleware
from kyfab.api.routes.agent_gateway import router as agent_gateway_router
from kyfab.api.routes.auth import router as auth_router
from kyfab.api.routes.authorization import router as authorization_router
from kyfab.api.routes.credentials import router as credentials_router
from kyfab.api.routes.health import router as health_router
from kyfab.api.routes.iam import router as iam_router
from kyfab.api.routes.mcp import router as mcp_router
from kyfab.api.routes.me import router as me_router
from kyfab.api.routes.notifications import router as notifications_router
from kyfab.api.routes.projects import router as projects_router
from kyfab.api.routes.quotas import router as quotas_router
from kyfab.core.config import Settings, get_settings
from kyfab.core.health import build_health_service
from kyfab.core.infrastructure import create_infrastructure
from kyfab.core.logging import configure_logging
from kyfab.modules.agent.registry import build_registry_notifier
from kyfab.modules.agent.run_port import UnstartedRunAdapter
from kyfab.modules.agent.worker_start import (
    WorkerStartCoordinator,
    WorkerStartReconciler,
    persist_attempt_and_send,
)
from kyfab.modules.iam.offboarding import UserOffboardingGuard
from kyfab.modules.iam.oidc import OIDCClient
from kyfab.modules.work.offboarding import ProjectUserOffboardingGuard
from kyfab.modules.work.worker_ports import WorkerAuthorizationPort

logger = logging.getLogger(__name__)


def create_app(
    settings: Settings | None = None,
    *,
    user_offboarding_guard: UserOffboardingGuard | None = None,
    worker_authorization_port: WorkerAuthorizationPort | None = None,
) -> FastAPI:
    """Create a control-plane application instance.

    ``worker_authorization_port`` is C's H-01 authorization port. Absent
    (None), worker lease/start flows fail closed with 503
    dependency_unavailable; non-worker flows are unaffected.
    """

    resolved_settings = settings or get_settings()
    configure_logging(resolved_settings.log_level)

    prefix = resolved_settings.api_v1_prefix.rstrip("/")
    docs_enabled = resolved_settings.docs_are_enabled

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        infrastructure = create_infrastructure(resolved_settings)
        app.state.infrastructure = infrastructure
        app.state.health_service = build_health_service(
            infrastructure,
            resolved_settings.infrastructure_timeout_seconds,
        )
        notifier = build_registry_notifier(app)
        app.state.worker_start_coordinator = WorkerStartCoordinator(
            infrastructure.database.session_factory,
            worker_authorization_port,
            notifier,
        )
        reconciler = WorkerStartReconciler(
            infrastructure.database.session_factory,
            worker_authorization_port,
        )
        app.state.worker_start_reconciler = reconciler

        async def _deliver_withdrawn(runtime_id: str, frame: dict[str, Any]) -> None:
            await persist_attempt_and_send(
                infrastructure.database.session_factory,
                notifier,
                command_id=str(frame.get("command_id")),
                runtime_id=runtime_id,
                frame=frame,
            )

        app.state.unstarted_run_port = UnstartedRunAdapter(notify=_deliver_withdrawn)

        recovery_task: asyncio.Task[None] | None = None
        interval = resolved_settings.worker_start_reconcile_interval_seconds
        if worker_authorization_port is not None and interval > 0:

            async def _recovery_loop() -> None:
                while True:
                    await asyncio.sleep(interval)
                    try:
                        await reconciler.reconcile_once()
                    except Exception:  # noqa: BLE001 — keep the sweep alive
                        logger.exception("worker start recovery sweep failed")

            recovery_task = asyncio.create_task(_recovery_loop())
        try:
            yield
        finally:
            if recovery_task is not None:
                recovery_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await recovery_task
            await infrastructure.aclose()

    application = FastAPI(
        title="Kyfab Control Plane API",
        version=resolved_settings.service_version,
        docs_url=f"{prefix}/docs" if docs_enabled else None,
        redoc_url=None,
        openapi_url=f"{prefix}/openapi.json" if docs_enabled else None,
        lifespan=lifespan,
    )
    application.state.settings = resolved_settings
    application.state.user_offboarding_guard = (
        user_offboarding_guard
        if user_offboarding_guard is not None
        else ProjectUserOffboardingGuard(
            binding_port_getter=lambda: getattr(application.state, "manager_binding_port", None)
        )
    )

    application.middleware("http")(request_id_middleware)
    register_exception_handlers(application)
    application.include_router(health_router)
    application.include_router(auth_router, prefix=f"{prefix}/auth")
    application.include_router(me_router, prefix=prefix)
    application.include_router(iam_router, prefix=prefix)
    application.include_router(authorization_router, prefix=prefix)
    application.include_router(quotas_router, prefix=prefix)
    application.include_router(notifications_router, prefix=prefix)
    application.include_router(credentials_router, prefix=prefix)
    application.include_router(projects_router, prefix=prefix)
    # The Agent Gateway is a WebSocket route: prefix applies to the
    # path (/api/v1/agent-gateway) per the B-19 contract.
    application.include_router(agent_gateway_router, prefix=prefix)
    application.include_router(mcp_router, prefix=prefix)
    application.state.oidc_client = OIDCClient(resolved_settings)
    # H-01 ports: C injects the authorization port at assembly; B's
    # UnstartedRunPort adapter is exposed for C's expiry/revoke transaction
    # and notifies the node only after the caller commits.
    application.state.worker_authorization_port = worker_authorization_port
    application.state.unstarted_run_port = None
    return application
