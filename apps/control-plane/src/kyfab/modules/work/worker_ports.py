"""Public cross-module ports for worker execution authorization (H-01).

C owns ``WorkerAuthorizationPort`` and its ``AuthorizationSnapshot``; B calls
the port from its Run dispatch/start transaction and supplies the
``UnstartedRunPort`` used by C's expiry sweep. The contracts are process-local
Python protocols: no cross-module ORM imports and no new HTTP fields.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING, Protocol, runtime_checkable

from sqlalchemy.ext.asyncio import AsyncSession

if TYPE_CHECKING:
    from kyfab.modules.work.service import TaskGuard


@dataclass(frozen=True, slots=True)
class AuthorizationSnapshot:
    """Read-only snapshot returned by C's pre-start validation (never a token)."""

    authorization_id: str
    acceptance_id: str
    expires_at: datetime


@runtime_checkable
class WorkerAuthorizationPort(Protocol):
    """C-owned authorization validation and consumption entry for B/X-02."""

    async def assert_authorization_startable(
        self,
        session: AsyncSession,
        *,
        enterprise_id: str,
        project_id: str,
        task_id: str,
        authorization_id: str,
        agent_id: str,
        agent_version_id: str,
    ) -> AuthorizationSnapshot: ...

    async def run_started(
        self,
        session: AsyncSession,
        *,
        enterprise_id: str,
        project_id: str,
        task_id: str,
        authorization_id: str,
        agent_id: str,
        agent_version_id: str,
        run_id: str,
        lease_expires_at: datetime,
    ) -> datetime: ...

    async def fail_started_run(
        self,
        session: AsyncSession,
        *,
        enterprise_id: str,
        project_id: str,
        task_id: str,
        authorization_id: str,
        run_id: str,
    ) -> None: ...


@runtime_checkable
class UnstartedRunPort(Protocol):
    """B-owned cancellation hook C calls inside the expiry transaction."""

    async def cancel_unstarted_runs(
        self,
        session: AsyncSession,
        *,
        enterprise_id: str,
        project_id: str,
        task_id: str,
        authorization_id: str,
    ) -> int: ...


class TaskWorkerAuthorizationPort:
    """C-side ``WorkerAuthorizationPort`` backed by ``TaskStateMachineService``.

    Thin per-session adapter: the caller's ``AsyncSession`` and its already
    held locks are reused; no state transition logic is duplicated here.
    """

    def __init__(self, guard: TaskGuard) -> None:
        self._guard = guard

    async def assert_authorization_startable(
        self,
        session: AsyncSession,
        *,
        enterprise_id: str,
        project_id: str,
        task_id: str,
        authorization_id: str,
        agent_id: str,
        agent_version_id: str,
    ) -> AuthorizationSnapshot:
        from kyfab.modules.work.service import TaskStateMachineService

        service = TaskStateMachineService(session, self._guard)
        return await service.assert_authorization_startable(
            enterprise_id=enterprise_id,
            project_id=project_id,
            task_id=task_id,
            authorization_id=authorization_id,
            agent_id=agent_id,
            agent_version_id=agent_version_id,
        )

    async def run_started(
        self,
        session: AsyncSession,
        *,
        enterprise_id: str,
        project_id: str,
        task_id: str,
        authorization_id: str,
        agent_id: str,
        agent_version_id: str,
        run_id: str,
        lease_expires_at: datetime,
    ) -> datetime:
        from kyfab.modules.work.service import TaskStateMachineService

        service = TaskStateMachineService(session, self._guard)
        _task, authorization = await service.start_authorized_run(
            enterprise_id=enterprise_id,
            project_id=project_id,
            task_id=task_id,
            authorization_id=authorization_id,
            agent_id=agent_id,
            agent_version_id=agent_version_id,
            run_id=run_id,
            lease_expires_at=lease_expires_at,
        )
        # Return the exact UTC timestamp written as consumed_at (no second read).
        consumed_at = authorization.consumed_at
        if consumed_at is None:  # pragma: no cover - defensive invariant check
            raise RuntimeError("run start did not record consumed_at")
        return consumed_at

    async def fail_started_run(
        self,
        session: AsyncSession,
        *,
        enterprise_id: str,
        project_id: str,
        task_id: str,
        authorization_id: str,
        run_id: str,
    ) -> None:
        """Exact consumed-current-round failure convergence (rev 2, C3)."""

        from kyfab.modules.work.service import TaskStateMachineService

        service = TaskStateMachineService(session, self._guard)
        await service.fail_started_run(
            enterprise_id=enterprise_id,
            project_id=project_id,
            task_id=task_id,
            authorization_id=authorization_id,
            run_id=run_id,
        )
