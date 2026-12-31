"""Unit tests for the H-02 legacy project mapping parser/validator."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from kyfab.modules.work.legacy_mapping import LegacyMappingError, load_legacy_mapping

REPO_ROOT = Path(__file__).resolve().parents[3]
EXAMPLE = REPO_ROOT / "deploy" / "migrations" / "legacy_projects_mapping.example.json"


def _write(tmp_path: Path, payload: object) -> Path:
    path = tmp_path / "mapping.json"
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


def test_example_mapping_is_valid() -> None:
    mappings = load_legacy_mapping(EXAMPLE)
    assert len(mappings) == 1
    assert str(mappings[0].manager_binding_id)


def test_mapping_rejects_structural_errors(tmp_path: Path) -> None:
    base = json.loads(EXAMPLE.read_text(encoding="utf-8"))
    entry = base["projects"][0]

    with pytest.raises(LegacyMappingError, match="top-level 'projects'"):
        load_legacy_mapping(_write(tmp_path, {"wrong": []}))
    with pytest.raises(LegacyMappingError, match="no projects"):
        load_legacy_mapping(_write(tmp_path, {"projects": []}))
    with pytest.raises(LegacyMappingError, match="missing required fields"):
        bad = {k: v for k, v in entry.items() if k != "team_id"}
        load_legacy_mapping(_write(tmp_path, {"projects": [bad]}))
    with pytest.raises(LegacyMappingError, match="not a valid UUID"):
        bad = {**entry, "project_id": "not-a-uuid"}
        load_legacy_mapping(_write(tmp_path, {"projects": [bad]}))
    with pytest.raises(LegacyMappingError, match="unknown fields"):
        bad = {**entry, "unexpected": "x"}
        load_legacy_mapping(_write(tmp_path, {"projects": [bad]}))
    with pytest.raises(LegacyMappingError, match="duplicate mapping"):
        load_legacy_mapping(_write(tmp_path, {"projects": [entry, dict(entry)]}))


def test_mapping_rejects_non_string_name_and_invalid_description(tmp_path: Path) -> None:
    base = json.loads(EXAMPLE.read_text(encoding="utf-8"))
    entry = base["projects"][0]
    with pytest.raises(LegacyMappingError, match="name must be"):
        load_legacy_mapping(_write(tmp_path, {"projects": [{**entry, "name": ""}]}))
    with pytest.raises(LegacyMappingError, match="description"):
        load_legacy_mapping(_write(tmp_path, {"projects": [{**entry, "description": 3}]}))
