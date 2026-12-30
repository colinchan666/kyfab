"""Fake B-03 manager binding service for independent C-03 tests.

Models B-03's documented invariants (Agent ownership, active version, at most
one active manager per project, atomic swap on replace) without B's tables.
All validations run before mutating ``bindings`` so rejected calls are pure.
"""

from dataclasses import dataclass, replace
from datetime import UTC, datetime

from sqlalchemy.ext.asyncio import AsyncSession

from kyfab.core.errors import DomainError
from kyfab.modules.work.bindings import ManagerBindingInfo


@dataclass
class FakeAgentSpec:
    owner_user_id: str
    active_version_id: str
    version_ids: set[str]


class FakeManagerBindingPort:
    def __init__(self, *, allow_unregistered_agents: bool = False) -> None:
        self.allow_unregistered_agents = allow_unregistered_agents
        self.agents: dict[str, FakeAgentSpec] = {}
        self.bindings: dict[str, ManagerBindingInfo] = {}

    def add_agent(
        self,
        agent_id: str,
        *,
        owner_user_id: str,
        active_version_id: str,
        extra_version_ids: tuple[str, ...] = (),
    ) -> None:
        self.agents[agent_id] = FakeAgentSpec(
            owner_user_id=owner_user_id,
            active_version_id=active_version_id,
            version_ids={active_version_id, *extra_version_ids},
        )

    def active_count(self, project_id: str) -> int:
        return sum(
            1
            for b in self.bindings.values()
            if b.project_id == project_id and b.role == "manager" and b.status == "active"
        )

    def _active_for(self, project_id: str) -> ManagerBindingInfo | None:
        active = [
            b
            for b in self.bindings.values()
            if b.project_id == project_id and b.role == "manager" and b.status == "active"
        ]
        assert len(active) <= 1, f"binding fake invariant violated: {len(active)} managers"
        return active[0] if active else None

    def _validate_target(self, agent_id: str, version_id: str, owner_user_id: str) -> None:
        spec = self.agents.get(agent_id)
        if spec is None:
            if self.allow_unregistered_agents:
                return
            raise DomainError("not_found", "Manager Agent not found")
        if spec.owner_user_id != owner_user_id:
            raise DomainError("forbidden", "Manager Agent must belong to the calling admin")
        if version_id not in spec.version_ids:
            raise DomainError("not_found", "Manager Agent version not found")
        if version_id != spec.active_version_id:
            raise DomainError("state_conflict", "Manager Agent version is not active")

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
        self._validate_target(agent_id, agent_version_id, owner_user_id)
        if self._active_for(project_id) is not None:
            raise DomainError("state_conflict", "Project already has an active manager")
        now = datetime.now(UTC)
        info = ManagerBindingInfo(
            id=binding_id,
            enterprise_id=enterprise_id,
            project_id=project_id,
            agent_id=agent_id,
            agent_version_id=agent_version_id,
            owner_user_id=owner_user_id,
            created_at=now,
            updated_at=now,
        )
        self.bindings[binding_id] = info
        return info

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
        self._validate_target(agent_id, agent_version_id, owner_user_id)
        now = datetime.now(UTC)
        old = self._active_for(project_id)
        if old is not None:
            self.bindings[old.id] = replace(
                old,
                status="removed",
                removed_at=now,
                updated_at=now,
                state_version=old.state_version + 1,
            )
        info = ManagerBindingInfo(
            id=binding_id,
            enterprise_id=enterprise_id,
            project_id=project_id,
            agent_id=agent_id,
            agent_version_id=agent_version_id,
            owner_user_id=owner_user_id,
            created_at=now,
            updated_at=now,
        )
        self.bindings[binding_id] = info
        return info

    async def get_active_manager(
        self,
        session: AsyncSession,
        *,
        enterprise_id: str,
        project_id: str,
    ) -> ManagerBindingInfo | None:
        active = self._active_for(project_id)
        if active is not None and active.enterprise_id != enterprise_id:
            return None
        return active
