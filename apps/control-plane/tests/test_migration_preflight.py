import importlib.util
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest
from alembic.script import ScriptDirectory

from kyfab.core.config import Settings

SCRIPT = Path(__file__).resolve().parents[3] / "deploy/migrations/preflight_work_projects.py"
spec = importlib.util.spec_from_file_location("preflight_work_projects", SCRIPT)
assert spec and spec.loader
preflight = importlib.util.module_from_spec(spec)
spec.loader.exec_module(preflight)


def _graph(tmp_path: Path, *, projects: bool, merge: bool = True) -> ScriptDirectory:
    versions = tmp_path / "versions"
    versions.mkdir()
    parents = {"tasks": None, "actor": "tasks"}
    if projects:
        parents["0012_work_projects_members"] = "tasks"
        if merge:
            parents["joined"] = ("actor", "0012_work_projects_members")
    for name, parent in parents.items():
        (versions / f"{name}.py").write_text(f"revision = {name!r}\ndown_revision = {parent!r}\n")
    return ScriptDirectory(str(tmp_path))


def test_outbox_upgrade_does_not_require_projects(tmp_path: Path) -> None:
    graph = _graph(tmp_path, projects=False)
    assert not preflight.crosses_project_fk(graph, ["tasks"])
    assert not preflight.crosses_project_fk(graph, ["actor"])


def test_project_fk_on_sibling_branch(tmp_path: Path) -> None:
    graph = _graph(tmp_path, projects=True)
    for current in ([], ["tasks"], ["actor"]):
        assert preflight.crosses_project_fk(graph, current)
    for current in (["0012_work_projects_members"], ["joined"]):
        assert not preflight.crosses_project_fk(graph, current)
    for current in (["unknown"], ["actor", "0012_work_projects_members"]):
        with pytest.raises(ValueError):
            preflight.crosses_project_fk(graph, current)


def test_multiple_script_heads_fail_closed(tmp_path: Path) -> None:
    graph = _graph(tmp_path, projects=True, merge=False)
    with pytest.raises(ValueError):
        preflight.crosses_project_fk(graph, [])


@pytest.mark.parametrize(
    ("results", "expected"),
    [
        ([None], 0),
        (["work.tasks", 0], 0),
        (["work.tasks", 1, None], 1),
        (["work.tasks", 2, "work.projects", 1], 1),
        (["work.tasks", 2, "work.projects", 0], 0),
    ],
)
async def test_preflight_checks_only_pending_fk(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, results: list[object], expected: int
) -> None:
    _graph(tmp_path, projects=True)
    monkeypatch.setattr(preflight, "MIGRATIONS", tmp_path)
    db = MagicMock()
    db.dispose = AsyncMock()
    monkeypatch.setattr(preflight, "create_database", lambda _: db)
    conn = db.engine.connect.return_value.__aenter__.return_value
    conn.scalar = AsyncMock(side_effect=["alembic_version", *results])
    conn.scalars = AsyncMock(return_value=["actor"])
    assert await preflight.run_preflight(Settings(_env_file=None)) == expected
    db.dispose.assert_awaited_once()
