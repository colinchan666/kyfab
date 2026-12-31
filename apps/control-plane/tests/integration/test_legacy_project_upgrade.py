"""H-02 real PostgreSQL migration tests: empty and legacy-task upgrade paths.

Gated by KYFAB_RUN_MIGRATION_INTEGRATION=1 because it creates and drops
throwaway databases on the local PostgreSQL admin URL
(KYFAB_MIGRATION_ADMIN_URL, default postgresql://cc@localhost:5432/postgres).
"""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
import uuid
from pathlib import Path
from urllib.parse import urlparse, urlunparse

import asyncpg
import pytest

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(
        os.getenv("KYFAB_RUN_MIGRATION_INTEGRATION") != "1",
        reason="requires a disposable PostgreSQL admin URL",
    ),
]

CONTROL_PLANE = Path(__file__).resolve().parents[2]
REPO_ROOT = Path(__file__).resolve().parents[4]
ADMIN_URL = os.getenv("KYFAB_MIGRATION_ADMIN_URL", "postgresql://cc@localhost:5432/postgres")
ADMIN_PARSED = urlparse(ADMIN_URL)
HEAD_REVISION = "0016_messaging_minimal"
LEGACY_REVISION = "0012_platform_outbox_actor"


def _database_url(name: str) -> str:
    return urlunparse(("postgresql+asyncpg", ADMIN_PARSED.netloc, f"/{name}", "", "", ""))


def _dsn(name: str) -> str:
    return urlunparse(("postgresql", ADMIN_PARSED.netloc, f"/{name}", "", "", ""))


def _admin_exec(sql: str) -> None:
    async def run() -> None:
        conn = await asyncpg.connect(ADMIN_URL)
        try:
            await conn.execute(sql)
        finally:
            await conn.close()

    asyncio.run(run())


def _alembic(database_url: str, *args: str, extra_env: dict[str, str] | None = None):
    env = os.environ.copy()
    env["KYFAB_DATABASE_URL"] = database_url
    env.pop("KYFAB_LEGACY_PROJECT_MAP", None)
    if extra_env:
        env.update(extra_env)
    return subprocess.run(
        [sys.executable, "-m", "alembic", *args],
        cwd=CONTROL_PLANE,
        env=env,
        capture_output=True,
        text=True,
    )


def _preflight(database_url: str, extra_env: dict[str, str] | None = None):
    env = os.environ.copy()
    env["KYFAB_DATABASE_URL"] = database_url
    env.pop("KYFAB_LEGACY_PROJECT_MAP", None)
    if extra_env:
        env.update(extra_env)
    return subprocess.run(
        [sys.executable, str(REPO_ROOT / "deploy" / "migrations" / "preflight_work_projects.py")],
        cwd=CONTROL_PLANE,
        env=env,
        capture_output=True,
        text=True,
    )


def _single_head() -> str:
    result = subprocess.run(
        [sys.executable, "-m", "alembic", "heads"],
        cwd=CONTROL_PLANE,
        capture_output=True,
        text=True,
        check=True,
    )
    lines = [line for line in result.stdout.splitlines() if line.strip()]
    assert len(lines) == 1, result.stdout
    return lines[0].split()[0]


def _fetch(database_name: str, sql: str, *args):
    async def run():
        conn = await asyncpg.connect(_dsn(database_name))
        try:
            return await conn.fetch(sql, *args)
        finally:
            await conn.close()

    return asyncio.run(run())


def _fetchval(database_name: str, sql: str, *args):
    async def run():
        conn = await asyncpg.connect(_dsn(database_name))
        try:
            return await conn.fetchval(sql, *args)
        finally:
            await conn.close()

    return asyncio.run(run())


def _seed_legacy_database(database_name: str) -> dict[str, str]:
    enterprise_id = str(uuid.uuid4())
    owner_id = str(uuid.uuid4())
    team_id = str(uuid.uuid4())
    task_id = str(uuid.uuid4())
    project_id = str(uuid.uuid4())
    values = {
        "enterprise_id": enterprise_id,
        "owner_id": owner_id,
        "team_id": team_id,
        "task_id": task_id,
        "project_id": project_id,
        "manager_agent_id": str(uuid.uuid4()),
        "manager_agent_version_id": str(uuid.uuid4()),
        "manager_binding_id": str(uuid.uuid4()),
    }

    async def run() -> None:
        conn = await asyncpg.connect(_dsn(database_name))
        try:
            await conn.execute(
                "INSERT INTO iam.enterprises (id, name, slug, status, settings) "
                "VALUES ($1, $2, $3, 'active', '{}'::jsonb)",
                uuid.UUID(enterprise_id),
                "Legacy Enterprise",
                f"legacy-{enterprise_id[:8]}",
            )
            await conn.execute(
                "INSERT INTO iam.users (id, enterprise_id, oidc_issuer, oidc_subject, "
                "email, display_name, enterprise_role, status) "
                "VALUES ($1, $2, 'https://idp.legacy.test', $3, $4, 'Legacy Owner', "
                "'owner', 'active')",
                uuid.UUID(owner_id),
                uuid.UUID(enterprise_id),
                f"legacy-owner-{owner_id[:8]}",
                f"legacy-{owner_id[:8]}@acme.example",
            )
            await conn.execute(
                "INSERT INTO iam.teams (id, enterprise_id, name, slug, status) "
                "VALUES ($1, $2, 'Legacy Team', $3, 'active')",
                uuid.UUID(team_id),
                uuid.UUID(enterprise_id),
                f"legacy-team-{team_id[:8]}",
            )
            await conn.execute(
                "INSERT INTO work.tasks (id, enterprise_id, project_id, human_owner_id, "
                "created_by_type, created_by_id, title, status, state_version) "
                "VALUES ($1, $2, $3, $4, 'user', $4, 'Legacy task', 'open', 1)",
                uuid.UUID(task_id),
                uuid.UUID(enterprise_id),
                uuid.UUID(project_id),
                uuid.UUID(owner_id),
            )
        finally:
            await conn.close()

    asyncio.run(run())
    return values


def test_empty_database_upgrades_to_single_head() -> None:
    database_name = f"kyfab_h02_empty_{uuid.uuid4().hex[:8]}"
    _admin_exec(f'CREATE DATABASE "{database_name}"')
    try:
        database_url = _database_url(database_name)
        result = _alembic(database_url, "upgrade", "head")
        assert result.returncode == 0, result.stderr
        head = _single_head()
        assert head == HEAD_REVISION
        current = _alembic(database_url, "current")
        assert current.returncode == 0
        assert HEAD_REVISION in current.stdout
        assert _fetchval(database_name, "SELECT version_num FROM alembic_version") == head
        assert _fetchval(database_name, "SELECT to_regclass('work.projects')") is not None
        fk = _fetch(
            database_name,
            "SELECT conname, convalidated FROM pg_constraint "
            "WHERE conname = 'fk_work_tasks_project_id'",
        )
        assert [(row["conname"], row["convalidated"]) for row in fk] == [
            ("fk_work_tasks_project_id", True)
        ]
    finally:
        _admin_exec(f'DROP DATABASE IF EXISTS "{database_name}" WITH (FORCE)')


def test_legacy_task_database_requires_mapping_and_upgrades_preserving_data(
    tmp_path: Path,
) -> None:
    database_name = f"kyfab_h02_legacy_{uuid.uuid4().hex[:8]}"
    _admin_exec(f'CREATE DATABASE "{database_name}"')
    try:
        database_url = _database_url(database_name)
        upgrade = _alembic(database_url, "upgrade", LEGACY_REVISION)
        assert upgrade.returncode == 0, upgrade.stderr
        values = _seed_legacy_database(database_name)

        # 1. Preflight blocks without a mapping and points to the procedure.
        blocked = _preflight(database_url)
        assert blocked.returncode == 1, blocked.stdout
        assert "LEGACY_PROJECT_MAPPING.md" in blocked.stderr
        assert "KYFAB_LEGACY_PROJECT_MAP" in blocked.stderr

        # 2. Direct upgrade also fails closed before the FK when mapping is missing.
        failed_upgrade = _alembic(database_url, "upgrade", "head")
        assert failed_upgrade.returncode != 0
        combined = failed_upgrade.stdout + failed_upgrade.stderr
        assert "KYFAB_LEGACY_PROJECT_MAP" in combined
        assert (
            _fetchval(database_name, "SELECT version_num FROM alembic_version") == LEGACY_REVISION
        )
        assert _fetchval(database_name, "SELECT to_regclass('work.projects')") is None
        assert _fetchval(database_name, "SELECT count(*) FROM work.tasks") == 1

        # 3. Incomplete mapping (wrong project id) is rejected before the FK.
        wrong_mapping = tmp_path / "wrong_mapping.json"
        wrong_mapping.write_text(
            json.dumps(
                {
                    "projects": [
                        {
                            "project_id": str(uuid.uuid4()),
                            "enterprise_id": values["enterprise_id"],
                            "team_id": values["team_id"],
                            "owner_user_id": values["owner_id"],
                            "name": "Wrong project",
                            "description": None,
                            "manager_agent_id": values["manager_agent_id"],
                            "manager_agent_version_id": values["manager_agent_version_id"],
                        }
                    ]
                }
            ),
            encoding="utf-8",
        )
        wrong = _preflight(database_url, extra_env={"KYFAB_LEGACY_PROJECT_MAP": str(wrong_mapping)})
        assert wrong.returncode == 1
        assert "missing legacy task project" in wrong.stderr
        assert _fetchval(database_name, "SELECT to_regclass('work.projects')") is None

        # 4. Valid reviewed mapping: preflight passes, upgrade imports + validates FK.
        mapping_path = tmp_path / "legacy_mapping.json"
        mapping_path.write_text(
            json.dumps(
                {
                    "projects": [
                        {
                            "project_id": values["project_id"],
                            "enterprise_id": values["enterprise_id"],
                            "team_id": values["team_id"],
                            "owner_user_id": values["owner_id"],
                            "name": "Legacy Mapped Project",
                            "description": None,
                            "manager_agent_id": values["manager_agent_id"],
                            "manager_agent_version_id": values["manager_agent_version_id"],
                            "manager_binding_id": values["manager_binding_id"],
                        }
                    ]
                }
            ),
            encoding="utf-8",
        )
        mapping_env = {"KYFAB_LEGACY_PROJECT_MAP": str(mapping_path)}
        passed = _preflight(database_url, extra_env=mapping_env)
        assert passed.returncode == 0, passed.stderr
        assert "legacy project mapping covers 1" in passed.stdout

        upgraded = _alembic(database_url, "upgrade", "head", extra_env=mapping_env)
        assert upgraded.returncode == 0, upgraded.stderr
        assert "legacy project mapping imported: 1 project(s)" in upgraded.stdout
        assert "sha256=" in upgraded.stdout

        # Original task ID, tenant, project_id and fields are preserved.
        task = _fetch(
            database_name,
            "SELECT id::text, enterprise_id::text, project_id::text, human_owner_id::text, "
            "title, status FROM work.tasks WHERE id = $1",
            uuid.UUID(values["task_id"]),
        )[0]
        assert dict(task) == {
            "id": values["task_id"],
            "enterprise_id": values["enterprise_id"],
            "project_id": values["project_id"],
            "human_owner_id": values["owner_id"],
            "title": "Legacy task",
            "status": "open",
        }

        # Mapped project and owner membership are created from real references.
        project = _fetch(
            database_name,
            "SELECT id::text, enterprise_id::text, team_id::text, name, status, "
            "created_by_user_id::text, manager_agent_id::text, "
            "manager_agent_version_id::text, manager_binding_id::text "
            "FROM work.projects WHERE id = $1",
            uuid.UUID(values["project_id"]),
        )[0]
        assert dict(project) == {
            "id": values["project_id"],
            "enterprise_id": values["enterprise_id"],
            "team_id": values["team_id"],
            "name": "Legacy Mapped Project",
            "status": "active",
            "created_by_user_id": values["owner_id"],
            "manager_agent_id": values["manager_agent_id"],
            "manager_agent_version_id": values["manager_agent_version_id"],
            "manager_binding_id": values["manager_binding_id"],
        }
        membership = _fetch(
            database_name,
            "SELECT role FROM work.project_members WHERE project_id = $1 AND user_id = $2",
            uuid.UUID(values["project_id"]),
            uuid.UUID(values["owner_id"]),
        )
        assert [row["role"] for row in membership] == ["owner"]

        fk = _fetch(
            database_name,
            "SELECT conname, convalidated FROM pg_constraint "
            "WHERE conname = 'fk_work_tasks_project_id'",
        )
        assert [(row["conname"], row["convalidated"]) for row in fk] == [
            ("fk_work_tasks_project_id", True)
        ]
        assert _single_head() == HEAD_REVISION
        assert _fetchval(database_name, "SELECT version_num FROM alembic_version") == HEAD_REVISION

        # After upgrade the gate no longer needs the mapping.
        post = _preflight(database_url)
        assert post.returncode == 0, post.stderr
        assert "upgrade does not cross the project FK" in post.stdout
    finally:
        _admin_exec(f'DROP DATABASE IF EXISTS "{database_name}" WITH (FORCE)')
