"""Reviewed pre-FK mapping/import for legacy C-01 tasks (H-02).

C-01 allowed ``work.tasks.project_id`` values to exist before ``work.projects``
was created (migration 0012). On an old database that contains such tasks,
migration 0012 must import an explicit, reviewed mapping before adding
``fk_work_tasks_project_id``; missing team/owner/manager information is
blocked rather than fabricated or silently dropped.

The mapping file is JSON selected by the ``KYFAB_LEGACY_PROJECT_MAP``
environment variable. See ``deploy/migrations/LEGACY_PROJECT_MAPPING.md``.
"""

from __future__ import annotations

import hashlib
import json
import os
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import sqlalchemy as sa
from sqlalchemy.engine import Connection

MAPPING_ENV_VAR = "KYFAB_LEGACY_PROJECT_MAP"


class LegacyMappingError(ValueError):
    """The legacy project mapping is missing, incomplete or invalid."""


@dataclass(frozen=True, slots=True)
class LegacyProjectMapping:
    project_id: str
    enterprise_id: str
    team_id: str
    owner_user_id: str
    name: str
    description: str | None
    manager_agent_id: str
    manager_agent_version_id: str
    manager_binding_id: str


def _uuid(value: Any, field: str) -> str:
    if not isinstance(value, str):
        raise LegacyMappingError(f"{field} must be a UUID string")
    try:
        return str(uuid.UUID(value))
    except (ValueError, AttributeError) as exc:
        raise LegacyMappingError(f"{field} is not a valid UUID: {value!r}") from exc


def _optional_uuid(value: Any, field: str) -> str:
    if value is None:
        return str(uuid.uuid4())
    return _uuid(value, field)


def load_legacy_mapping(path: str | Path) -> tuple[LegacyProjectMapping, ...]:
    """Parse and structurally validate a reviewed mapping JSON file."""

    mapping_path = Path(path)
    try:
        raw = json.loads(mapping_path.read_text(encoding="utf-8"))
    except OSError as exc:
        raise LegacyMappingError(f"cannot read mapping file {mapping_path}: {exc}") from exc
    except json.JSONDecodeError as exc:
        raise LegacyMappingError(f"mapping file is not valid JSON: {exc}") from exc
    if not isinstance(raw, dict) or not isinstance(raw.get("projects"), list):
        raise LegacyMappingError("mapping file must contain a top-level 'projects' array")
    entries = raw["projects"]
    if not entries:
        raise LegacyMappingError("mapping file contains no projects")
    mappings: list[LegacyProjectMapping] = []
    seen: set[str] = set()
    required = (
        "project_id",
        "enterprise_id",
        "team_id",
        "owner_user_id",
        "name",
        "manager_agent_id",
        "manager_agent_version_id",
    )
    for index, entry in enumerate(entries):
        if not isinstance(entry, dict):
            raise LegacyMappingError(f"projects[{index}] must be an object")
        missing = [field for field in required if entry.get(field) is None]
        if missing:
            raise LegacyMappingError(f"projects[{index}] missing required fields: {missing}")
        unknown = set(entry) - set(required) - {"description", "manager_binding_id"}
        if unknown:
            raise LegacyMappingError(f"projects[{index}] has unknown fields: {sorted(unknown)}")
        project_id = _uuid(entry["project_id"], f"projects[{index}].project_id")
        if project_id in seen:
            raise LegacyMappingError(f"duplicate mapping for project_id {project_id}")
        seen.add(project_id)
        name = entry["name"]
        if not isinstance(name, str) or not 1 <= len(name) <= 200:
            raise LegacyMappingError(f"projects[{index}].name must be 1..200 characters")
        description = entry.get("description")
        if description is not None and (
            not isinstance(description, str) or len(description) > 2000
        ):
            raise LegacyMappingError(
                f"projects[{index}].description must be null or a string <= 2000 chars"
            )
        mappings.append(
            LegacyProjectMapping(
                project_id=project_id,
                enterprise_id=_uuid(entry["enterprise_id"], f"projects[{index}].enterprise_id"),
                team_id=_uuid(entry["team_id"], f"projects[{index}].team_id"),
                owner_user_id=_uuid(entry["owner_user_id"], f"projects[{index}].owner_user_id"),
                name=name,
                description=description,
                manager_agent_id=_uuid(
                    entry["manager_agent_id"], f"projects[{index}].manager_agent_id"
                ),
                manager_agent_version_id=_uuid(
                    entry["manager_agent_version_id"],
                    f"projects[{index}].manager_agent_version_id",
                ),
                manager_binding_id=_optional_uuid(
                    entry.get("manager_binding_id"),
                    f"projects[{index}].manager_binding_id",
                ),
            )
        )
    return tuple(mappings)


def mapping_digest(path: str | Path) -> str:
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def find_orphan_projects(
    connection: Connection, *, projects_table_exists: bool
) -> list[tuple[str, str]]:
    """Return distinct ``(enterprise_id, project_id)`` legacy task projects."""

    if projects_table_exists:
        rows = connection.execute(
            sa.text(
                "SELECT DISTINCT t.enterprise_id::text, t.project_id::text "
                "FROM work.tasks t LEFT JOIN work.projects p ON p.id = t.project_id "
                "WHERE p.id IS NULL ORDER BY 1, 2"
            )
        ).all()
    else:
        rows = connection.execute(
            sa.text(
                "SELECT DISTINCT enterprise_id::text, project_id::text "
                "FROM work.tasks ORDER BY 1, 2"
            )
        ).all()
    return [(str(row[0]), str(row[1])) for row in rows]


def validate_mapping_against_db(
    connection: Connection,
    mappings: tuple[LegacyProjectMapping, ...],
    orphans: list[tuple[str, str]],
) -> None:
    """Require exact coverage and real active team/owner references."""

    by_project = {mapping.project_id: mapping for mapping in mappings}
    orphan_projects = {project_id for _, project_id in orphans}
    missing = [
        (enterprise_id, project_id)
        for enterprise_id, project_id in orphans
        if project_id not in by_project
    ]
    if missing:
        detail = ", ".join(
            f"{project_id} (enterprise {enterprise_id})" for enterprise_id, project_id in missing
        )
        raise LegacyMappingError(f"mapping is missing legacy task project(s): {detail}")
    extra = sorted(set(by_project) - orphan_projects)
    if extra:
        raise LegacyMappingError(
            f"mapping contains project(s) without orphan legacy tasks: {', '.join(extra)}"
        )
    for enterprise_id, project_id in orphans:
        mapping = by_project[project_id]
        if mapping.enterprise_id != enterprise_id:
            raise LegacyMappingError(
                f"project {project_id} mapping enterprise {mapping.enterprise_id} "
                f"does not match task enterprise {enterprise_id}"
            )
        team = connection.execute(
            sa.text(
                "SELECT enterprise_id::text, status FROM iam.teams WHERE id = CAST(:id AS uuid)"
            ),
            {"id": mapping.team_id},
        ).first()
        if team is None:
            raise LegacyMappingError(
                f"project {project_id} mapping team {mapping.team_id} does not exist"
            )
        if team[0] != enterprise_id:
            raise LegacyMappingError(
                f"project {project_id} mapping team {mapping.team_id} belongs to another enterprise"
            )
        if team[1] != "active":
            raise LegacyMappingError(
                f"project {project_id} mapping team {mapping.team_id} is not active"
            )
        owner = connection.execute(
            sa.text(
                "SELECT enterprise_id::text, status FROM iam.users WHERE id = CAST(:id AS uuid)"
            ),
            {"id": mapping.owner_user_id},
        ).first()
        if owner is None:
            raise LegacyMappingError(
                f"project {project_id} mapping owner {mapping.owner_user_id} does not exist"
            )
        if owner[0] != enterprise_id:
            raise LegacyMappingError(
                f"project {project_id} mapping owner {mapping.owner_user_id} "
                "belongs to another enterprise"
            )
        if owner[1] != "active":
            raise LegacyMappingError(
                f"project {project_id} mapping owner {mapping.owner_user_id} is not active"
            )


def apply_legacy_project_mapping(connection: Connection) -> int:
    """Import mapped legacy projects before migration 0012 adds the task FK."""

    orphans = find_orphan_projects(connection, projects_table_exists=True)
    if not orphans:
        return 0
    path = os.environ.get(MAPPING_ENV_VAR)
    if not path:
        raise LegacyMappingError(
            f"{len(orphans)} legacy task project(s) have no work.projects row; "
            f"set {MAPPING_ENV_VAR} to a reviewed mapping file before upgrading "
            "(see deploy/migrations/LEGACY_PROJECT_MAPPING.md)"
        )
    mappings = load_legacy_mapping(path)
    validate_mapping_against_db(connection, mappings, orphans)
    digest = mapping_digest(path)
    for mapping in mappings:
        connection.execute(
            sa.text(
                "INSERT INTO work.projects ("
                "id, enterprise_id, team_id, name, description, status, settings, "
                "created_by_user_id, manager_agent_id, manager_agent_version_id, "
                "manager_binding_id"
                ") VALUES ("
                "CAST(:id AS uuid), CAST(:enterprise_id AS uuid), CAST(:team_id AS uuid), "
                ":name, :description, 'active', CAST(:settings AS jsonb), "
                "CAST(:created_by_user_id AS uuid), CAST(:manager_agent_id AS uuid), "
                "CAST(:manager_agent_version_id AS uuid), CAST(:manager_binding_id AS uuid))"
            ),
            {
                "id": mapping.project_id,
                "enterprise_id": mapping.enterprise_id,
                "team_id": mapping.team_id,
                "name": mapping.name,
                "description": mapping.description,
                "settings": "{}",
                "created_by_user_id": mapping.owner_user_id,
                "manager_agent_id": mapping.manager_agent_id,
                "manager_agent_version_id": mapping.manager_agent_version_id,
                "manager_binding_id": mapping.manager_binding_id,
            },
        )
        connection.execute(
            sa.text(
                "INSERT INTO work.project_members ("
                "id, enterprise_id, project_id, user_id, role"
                ") VALUES ("
                "CAST(:id AS uuid), CAST(:enterprise_id AS uuid), "
                "CAST(:project_id AS uuid), CAST(:user_id AS uuid), 'owner')"
            ),
            {
                "id": str(uuid.uuid4()),
                "enterprise_id": mapping.enterprise_id,
                "project_id": mapping.project_id,
                "user_id": mapping.owner_user_id,
            },
        )
    print(
        f"legacy project mapping imported: {len(mappings)} project(s); file={path} sha256={digest}"
    )
    return len(mappings)
