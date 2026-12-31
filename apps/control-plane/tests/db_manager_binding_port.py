"""Test-only database-backed manager binding port (M-05).

Keeps the lightweight in-memory ``FakeManagerBindingPort`` for unit tests and
gives transaction integration tests a binding store that uses the caller's
real ``AsyncSession``: inserts/updates roll back with the business
transaction exactly like B-03's future ``agent.project_agent_bindings`` table
would. The throwaway table is created only by tests, never by migrations.
"""

from datetime import UTC, datetime
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from kyfab.core.config import Settings
from kyfab.core.database import create_database
from kyfab.core.errors import DomainError
from kyfab.modules.work.bindings import ManagerBindingInfo
from tests.manager_binding_fake import FakeManagerBindingPort

TEST_BINDING_TABLE = "work.c03_test_manager_bindings"

_DDL = f"""
CREATE TABLE IF NOT EXISTS {TEST_BINDING_TABLE} (
    id uuid PRIMARY KEY,
    enterprise_id uuid NOT NULL,
    project_id uuid NOT NULL,
    agent_id uuid NOT NULL,
    agent_version_id uuid NOT NULL,
    owner_user_id uuid NOT NULL,
    role varchar(20) NOT NULL DEFAULT 'manager',
    status varchar(20) NOT NULL DEFAULT 'active',
    state_version integer NOT NULL DEFAULT 1,
    auto_accept boolean NOT NULL DEFAULT false,
    max_concurrent_runs integer NOT NULL DEFAULT 1,
    subscriptions jsonb NOT NULL DEFAULT '[]'::jsonb,
    removed_at timestamptz NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now()
)
"""

_COLUMNS = (
    "id, enterprise_id, project_id, agent_id, agent_version_id, owner_user_id, "
    "role, status, state_version, auto_accept, max_concurrent_runs, subscriptions, "
    "removed_at, created_at, updated_at"
)


async def ensure_test_binding_table(settings: Settings) -> None:
    database = create_database(settings)
    try:
        async with database.session_factory() as session:
            await session.execute(text(_DDL))
            await session.commit()
    finally:
        await database.dispose()


async def drop_test_binding_table(settings: Settings) -> None:
    database = create_database(settings)
    try:
        async with database.session_factory() as session:
            await session.execute(text(f"DROP TABLE IF EXISTS {TEST_BINDING_TABLE}"))
            await session.commit()
    finally:
        await database.dispose()


class DbManagerBindingPort(FakeManagerBindingPort):
    """Binding port whose rows live in the test table via the caller's session."""

    async def _row_active(
        self,
        session: AsyncSession,
        *,
        enterprise_id: str,
        project_id: str,
    ) -> ManagerBindingInfo | None:
        result = await session.execute(
            text(
                f"SELECT {_COLUMNS} FROM {TEST_BINDING_TABLE} "
                "WHERE project_id = CAST(:project_id AS uuid) "
                "AND enterprise_id = CAST(:enterprise_id AS uuid) "
                "AND role = 'manager' AND status = 'active'"
            ),
            {"project_id": project_id, "enterprise_id": enterprise_id},
        )
        row = result.mappings().first()
        if row is None:
            return None
        return _row_to_info(row)

    async def _insert(
        self,
        session: AsyncSession,
        info: ManagerBindingInfo,
    ) -> None:
        await session.execute(
            text(
                f"INSERT INTO {TEST_BINDING_TABLE} ({_COLUMNS}) VALUES ("
                "CAST(:id AS uuid), CAST(:enterprise_id AS uuid), CAST(:project_id AS uuid), "
                "CAST(:agent_id AS uuid), CAST(:agent_version_id AS uuid), "
                "CAST(:owner_user_id AS uuid), :role, :status, :state_version, "
                ":auto_accept, :max_concurrent_runs, CAST(:subscriptions AS jsonb), "
                ":removed_at, :created_at, :updated_at)"
            ),
            {
                "id": info.id,
                "enterprise_id": info.enterprise_id,
                "project_id": info.project_id,
                "agent_id": info.agent_id,
                "agent_version_id": info.agent_version_id,
                "owner_user_id": info.owner_user_id,
                "role": info.role,
                "status": info.status,
                "state_version": info.state_version,
                "auto_accept": info.auto_accept,
                "max_concurrent_runs": info.max_concurrent_runs,
                "subscriptions": _json(list(info.subscriptions)),
                "removed_at": info.removed_at,
                "created_at": info.created_at,
                "updated_at": info.updated_at,
            },
        )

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
        if (
            await self._row_active(session, enterprise_id=enterprise_id, project_id=project_id)
            is not None
        ):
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
        await self._insert(session, info)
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
        old = await self._row_active(session, enterprise_id=enterprise_id, project_id=project_id)
        if old is not None:
            await session.execute(
                text(
                    f"UPDATE {TEST_BINDING_TABLE} SET status = 'removed', "
                    "removed_at = :now, updated_at = :now, "
                    "state_version = state_version + 1 WHERE id = CAST(:id AS uuid)"
                ),
                {"id": old.id, "now": now},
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
        await self._insert(session, info)
        return info

    async def get_active_manager(
        self,
        session: AsyncSession,
        *,
        enterprise_id: str,
        project_id: str,
    ) -> ManagerBindingInfo | None:
        return await self._row_active(session, enterprise_id=enterprise_id, project_id=project_id)


def _row_to_info(row: Any) -> ManagerBindingInfo:
    return ManagerBindingInfo(
        id=str(row["id"]),
        enterprise_id=str(row["enterprise_id"]),
        project_id=str(row["project_id"]),
        agent_id=str(row["agent_id"]),
        agent_version_id=str(row["agent_version_id"]),
        owner_user_id=str(row["owner_user_id"]),
        role=str(row["role"]),
        status=str(row["status"]),
        state_version=int(row["state_version"]),
        auto_accept=bool(row["auto_accept"]),
        max_concurrent_runs=int(row["max_concurrent_runs"]),
        subscriptions=tuple(row["subscriptions"] or ()),
        removed_at=row["removed_at"],
        created_at=row["created_at"],
        updated_at=row["updated_at"],
    )


def _json(value: Any) -> str:
    import json

    return json.dumps(value)
