#!/usr/bin/env python3
"""Preflight gate before applying the work.projects migration chain.

Run from apps/control-plane (with the application package importable):

    uv run python ../../deploy/migrations/preflight_work_projects.py

The gate blocks an upgrade that would add ``fk_work_tasks_project_id`` while
``work.tasks`` still contains rows without a matching ``work.projects`` row.
It is read-only and never deletes or rewrites data.
"""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path

from alembic.script import ScriptDirectory
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from kyfab.core.config import Settings, get_settings
from kyfab.core.database import create_database


async def _table_exists(connection: AsyncConnection, qualified_name: str) -> bool:
    value = await connection.scalar(text("SELECT to_regclass(:name)"), {"name": qualified_name})
    return value is not None


MIGRATIONS = Path(__file__).resolve().parents[2] / "apps/control-plane/migrations"
PROJECT_FK_REVISION = "0012_work_projects_members"


def crosses_project_fk(scripts: ScriptDirectory, revisions: list[str]) -> bool:
    heads = scripts.get_heads()
    if len(heads) != 1 or len(revisions) > 1:
        raise ValueError(f"expected a single migration chain: heads={heads}, current={revisions}")
    target = {step.revision for step in scripts.iterate_revisions(heads[0], "base")}
    if not revisions:
        return PROJECT_FK_REVISION in target
    current = revisions[0]
    if current not in target:
        raise ValueError(f"database revision {current} is not in target history {heads[0]}")
    # A merge can include the FK on a sibling branch, even from a later-numbered parent.
    applied = {step.revision for step in scripts.iterate_revisions(current, "base")}
    return PROJECT_FK_REVISION in target - applied


async def run_preflight(settings: Settings) -> int:
    database = create_database(settings)
    try:
        async with database.engine.connect() as connection:
            has_alembic = await _table_exists(connection, "alembic_version")
            revisions: list[str] = []
            if has_alembic:
                revisions = [
                    str(item)
                    for item in await connection.scalars(
                        text("SELECT version_num FROM alembic_version ORDER BY version_num")
                    )
                ]
            print(f"alembic revision(s): {', '.join(revisions) if revisions else '<none>'}")
            if not crosses_project_fk(ScriptDirectory(str(MIGRATIONS)), revisions):
                print("upgrade does not cross the project FK; no task scan needed")
                return 0

            if not await _table_exists(connection, "work.tasks"):
                print("work.tasks does not exist; preflight passed")
                return 0

            task_count = int(await connection.scalar(text("SELECT count(*) FROM work.tasks")) or 0)
            print(f"work.tasks rows: {task_count}")
            if task_count == 0:
                print("work.tasks is empty; preflight passed")
                return 0

            if not await _table_exists(connection, "work.projects"):
                print(
                    "preflight failed: work.tasks has "
                    f"{task_count} row(s) but work.projects does not exist. "
                    "Stop and follow the reviewed legacy task mapping procedure.",
                    file=sys.stderr,
                )
                return 1

            orphan_count = int(
                await connection.scalar(
                    text(
                        "SELECT count(*) FROM work.tasks t "
                        "LEFT JOIN work.projects p ON p.id = t.project_id "
                        "WHERE p.id IS NULL"
                    )
                )
                or 0
            )
            if orphan_count > 0:
                print(
                    "preflight failed: "
                    f"{orphan_count} work.tasks row(s) have no matching work.projects row. "
                    "Stop and review the missing mappings before applying the FK.",
                    file=sys.stderr,
                )
                return 1

            print(
                f"all {task_count} work.tasks rows have matching work.projects rows; "
                "preflight passed"
            )
            return 0
    finally:
        await database.dispose()


def main() -> int:
    try:
        return asyncio.run(run_preflight(get_settings()))
    except Exception as exc:  # noqa: BLE001 - deployment gate must fail closed with context
        print(f"preflight failed: could not verify database state: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
