"""C-side port to B-03's manager binding service (hexagonal seam).

``agent.project_agent_bindings`` and its domain service belong to B (B-03).
C never creates or imports B's binding tables; C-03 orchestrates project and
member use cases in one database transaction by calling this port with the
caller's ``AsyncSession``. C guarantees project-level preconditions (project
lock held FOR UPDATE, caller is an active project admin, project is active,
and ``owner_user_id`` is that admin), while the port owns binding-row
invariants (Agent ownership and active version, at most one active manager
per project, atomic removal of the previous manager on replace).
"""

from dataclasses import dataclass, field
from datetime import datetime
from typing import Protocol, runtime_checkable

from sqlalchemy.ext.asyncio import AsyncSession


@dataclass(frozen=True)
class ManagerBindingInfo:
    """Binding fields C needs; shape matches the ProjectAgentBinding contract."""

    id: str
    enterprise_id: str
    project_id: str
    agent_id: str
    agent_version_id: str
    owner_user_id: str
    created_at: datetime
    updated_at: datetime
    role: str = "manager"
    status: str = "active"
    state_version: int = 1
    auto_accept: bool = False
    max_concurrent_runs: int = 1
    subscriptions: tuple[str, ...] = field(default_factory=tuple)
    removed_at: datetime | None = None


@runtime_checkable
class ManagerBindingPort(Protocol):
    """Transactional port implemented by B-03's binding service adapter."""

    async def create_manager_binding(
        self,
        session: AsyncSession,
        *,
        binding_id: str,
        enterprise_id: str,
        project_id: str,
        agent_id: str,
        agent_version_id: str,
        owner_user_id: str,
        created_by_user_id: str,
    ) -> ManagerBindingInfo:
        """Insert an active role=manager binding with primary key ``binding_id``.

        Raises ``DomainError`` without side effects if the Agent is not owned
        by ``owner_user_id``, its version is not active, or the project already
        has an active manager. Must not commit the caller's session.
        """
        ...

    async def replace_active_manager(
        self,
        session: AsyncSession,
        *,
        binding_id: str,
        enterprise_id: str,
        project_id: str,
        agent_id: str,
        agent_version_id: str,
        owner_user_id: str,
        created_by_user_id: str,
    ) -> ManagerBindingInfo:
        """Mark the current active manager removed and insert the new active one.

        Both mutations happen inside ``session`` (the caller commits or rolls
        back the whole transaction). If no active binding exists yet (legacy
        pre-C-03 project), behaves as an initial binding with no removed row.
        Raises ``DomainError`` before any mutation on ownership/version errors.
        """
        ...

    async def get_active_manager(
        self,
        session: AsyncSession,
        *,
        enterprise_id: str,
        project_id: str,
    ) -> ManagerBindingInfo | None:
        """Read the current active manager binding, if one exists."""
        ...
