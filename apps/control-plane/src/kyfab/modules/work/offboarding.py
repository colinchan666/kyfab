"""C-owned project-domain adapter for the IAM user-offboarding guard (ADR 0006).

IAM holds the target user lock, then calls :meth:`find_disable_blockers` on the
caller's transaction. This adapter locks the enterprise's active project rows
in ID order (users -> projects), re-reads memberships/bindings under those
locks, and fails closed when the manager binding dependency is unavailable.
"""

from collections.abc import Callable, Sequence

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from kyfab.core.errors import DomainError
from kyfab.modules.iam.models import User
from kyfab.modules.iam.offboarding import OffboardingBlocker
from kyfab.modules.work.bindings import ManagerBindingPort
from kyfab.modules.work.models import Project, ProjectMember
from kyfab.modules.work.projects import MANAGER_ROLES


class ProjectUserOffboardingGuard:
    """Find active projects where disabling a user would break governance."""

    def __init__(
        self,
        binding_port: ManagerBindingPort | None = None,
        *,
        binding_port_getter: Callable[[], ManagerBindingPort | None] | None = None,
    ) -> None:
        self._binding_port = binding_port
        self._binding_port_getter = binding_port_getter

    def _port(self) -> ManagerBindingPort:
        port = (
            self._binding_port_getter()
            if self._binding_port_getter is not None
            else self._binding_port
        )
        if port is None:
            raise DomainError(
                "dependency_unavailable",
                "Manager binding port is not configured",
            )
        return port

    async def find_disable_blockers(
        self,
        session: AsyncSession,
        *,
        enterprise_id: str,
        user_id: str,
    ) -> Sequence[OffboardingBlocker]:
        # Fail closed before querying/locking if the binding dependency is absent.
        port = self._port()
        # Lock active projects in ID order (IAM already holds the target user lock).
        projects = list(
            await session.scalars(
                select(Project)
                .where(
                    Project.enterprise_id == enterprise_id,
                    Project.status == "active",
                )
                .order_by(Project.id)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
        )
        # Read status fresh under the project locks; do not trust a cached User.
        target_status = await session.scalar(
            select(User.status).where(
                User.id == user_id,
                User.enterprise_id == enterprise_id,
            )
        )
        blockers: list[OffboardingBlocker] = []
        for project in projects:
            membership = await session.scalar(
                select(ProjectMember)
                .where(
                    ProjectMember.project_id == project.id,
                    ProjectMember.user_id == user_id,
                )
                .execution_options(populate_existing=True)
            )
            if (
                membership is not None
                and membership.role in MANAGER_ROLES
                and target_status == "active"
            ):
                remaining = await session.scalar(
                    select(ProjectMember.id)
                    .join(User, User.id == ProjectMember.user_id)
                    .where(
                        ProjectMember.project_id == project.id,
                        ProjectMember.user_id != user_id,
                        ProjectMember.role.in_(MANAGER_ROLES),
                        User.enterprise_id == enterprise_id,
                        User.status == "active",
                    )
                    .limit(1)
                )
                if remaining is None:
                    blockers.append(
                        OffboardingBlocker(
                            project_id=project.id,
                            reason="last_active_project_admin",
                        )
                    )
            try:
                active = await port.get_active_manager(
                    session,
                    enterprise_id=enterprise_id,
                    project_id=project.id,
                )
            except DomainError as exc:
                if exc.code == "dependency_unavailable":
                    raise
                raise DomainError(
                    "dependency_unavailable",
                    "Unable to verify the active project manager binding",
                ) from exc
            except Exception as exc:
                raise DomainError(
                    "dependency_unavailable",
                    "Unable to verify the active project manager binding",
                ) from exc
            if (
                active is None
                or active.status != "active"
                or active.role != "manager"
                or active.id != project.manager_binding_id
                or active.enterprise_id != enterprise_id
                or active.project_id != project.id
            ):
                raise DomainError(
                    "state_conflict",
                    "Project manager binding is missing or inconsistent",
                    details={"project_id": project.id},
                )
            if active.owner_user_id == user_id:
                blockers.append(
                    OffboardingBlocker(
                        project_id=project.id,
                        reason="active_manager_owner",
                    )
                )
        return tuple(blockers)
