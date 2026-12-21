#!/usr/bin/env python3
"""Validate Kyfab protocol sources and generate deterministic contract artifacts."""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
from collections import deque
from pathlib import Path
from typing import Any

import yaml
from jsonschema import Draft202012Validator, FormatChecker
from openapi_spec_validator import validate as validate_openapi

PROTOCOL_ROOT = Path(__file__).resolve().parents[1]
CONTRACTS = PROTOCOL_ROOT / "contracts"
GENERATED = PROTOCOL_ROOT / "generated"
OPENAPI_SOURCE = CONTRACTS / "openapi" / "a-control-plane.yaml"
ASYNCAPI_SOURCE = CONTRACTS / "asyncapi" / "platform-events.yaml"
FIXTURE_INDEX = CONTRACTS / "fixtures" / "index.json"

SCHEMA_BASE_URI = "https://contracts.kyfab.dev/a/"


def _dump_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, indent=2) + "\n"


def _sha256(content: str) -> str:
    return hashlib.sha256(content.encode("utf-8")).hexdigest()


def _load_yaml(path: Path) -> dict[str, Any]:
    loaded = yaml.safe_load(path.read_text(encoding="utf-8"))
    if not isinstance(loaded, dict):
        raise ValueError(f"{path} must contain a YAML mapping")
    return loaded


def _all_schemas(openapi: dict[str, Any], asyncapi: dict[str, Any]) -> dict[str, Any]:
    schemas = dict(openapi.get("components", {}).get("schemas", {}))
    async_schemas = asyncapi.get("components", {}).get("schemas", {})
    overlap = set(schemas).intersection(async_schemas)
    if overlap:
        raise ValueError(f"duplicate component schema names: {sorted(overlap)}")
    schemas.update(async_schemas)
    return schemas


def _collect_schema_refs(node: Any) -> set[str]:
    refs: set[str] = set()
    if isinstance(node, dict):
        for key, value in node.items():
            if key == "$ref" and isinstance(value, str):
                refs.add(value)
            else:
                refs.update(_collect_schema_refs(value))
    elif isinstance(node, list):
        for item in node:
            refs.update(_collect_schema_refs(item))
    return refs


def _rewrite_refs(node: Any) -> Any:
    if isinstance(node, dict):
        rewritten: dict[str, Any] = {}
        for key, value in node.items():
            if key == "$ref" and isinstance(value, str):
                if value.startswith("#/components/schemas/"):
                    value = value.replace("#/components/schemas/", "#/$defs/", 1)
                rewritten[key] = value
            else:
                rewritten[key] = _rewrite_refs(value)
        return rewritten
    if isinstance(node, list):
        return [_rewrite_refs(item) for item in node]
    return node


def _extract_schema(
    name: str,
    all_schemas: dict[str, Any],
    version: str,
) -> dict[str, Any]:
    queue: deque[str] = deque([name])
    visited: set[str] = set()
    while queue:
        current = queue.popleft()
        if current in visited:
            continue
        if current not in all_schemas:
            raise ValueError(f"unresolved schema reference: {current}")
        visited.add(current)
        for ref in _collect_schema_refs(all_schemas[current]):
            prefix = "#/components/schemas/"
            if ref.startswith(prefix):
                queue.append(ref[len(prefix) :])
            elif ref.startswith("#/"):
                raise ValueError(f"unsupported schema reference in {current}: {ref}")

    root = {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "$id": f"{SCHEMA_BASE_URI}{version}/{name}.schema.json",
        "title": name,
        "$defs": {
            schema_name: _rewrite_refs(all_schemas[schema_name]) for schema_name in sorted(visited)
        },
        "$ref": f"#/$defs/{name}",
    }
    Draft202012Validator.check_schema(root)
    return root


def _fixtures() -> list[dict[str, Any]]:
    index = json.loads(FIXTURE_INDEX.read_text(encoding="utf-8"))
    fixtures = index.get("fixtures")
    if not isinstance(fixtures, list):
        raise ValueError("fixtures/index.json must contain a fixtures array")
    return fixtures


def _validate_fixture(
    fixture: dict[str, Any],
    schemas: dict[str, dict[str, Any]],
) -> None:
    name = fixture["name"]
    schema_name = fixture["schema"]
    fixture_path = CONTRACTS / "fixtures" / fixture["file"]
    if schema_name not in schemas:
        raise ValueError(f"fixture {name} references unknown schema {schema_name}")
    value = json.loads(fixture_path.read_text(encoding="utf-8"))
    validator = Draft202012Validator(schemas[schema_name], format_checker=FormatChecker())
    errors = sorted(validator.iter_errors(value), key=lambda error: list(error.path))
    if errors:
        details = "; ".join(
            f"{'/'.join(str(part) for part in error.path)}: {error.message}" for error in errors[:5]
        )
        raise ValueError(f"fixture {name} does not match {schema_name}: {details}")


def build() -> dict[str, str]:
    """Return generated artifacts keyed by path relative to the protocol package."""

    openapi = _load_yaml(OPENAPI_SOURCE)
    validate_openapi(openapi)
    asyncapi = _load_yaml(ASYNCAPI_SOURCE)
    if asyncapi.get("asyncapi") != "3.1.0":
        raise ValueError("AsyncAPI source must use version 3.1.0")
    version = str(openapi["info"]["version"])
    all_schemas = _all_schemas(openapi, asyncapi)
    schemas = {name: _extract_schema(name, all_schemas, version) for name in all_schemas}

    fixtures = _fixtures()
    for fixture in fixtures:
        _validate_fixture(fixture, schemas)

    openapi_json = _dump_json(openapi)
    asyncapi_json = _dump_json(asyncapi)
    artifacts: dict[str, str] = {
        "generated/openapi/a-control-plane.openapi.json": openapi_json,
        "generated/asyncapi/platform-events.asyncapi.json": asyncapi_json,
    }
    for name, schema in sorted(schemas.items()):
        artifacts[f"generated/json-schema/{name}.schema.json"] = _dump_json(schema)

    manifest = {
        "contract": "kyfab-a-owner-slice",
        "owner": "A",
        "version": version,
        "status": openapi["info"].get("x-contract-status", "draft"),
        "sources": {
            "openapi": OPENAPI_SOURCE.relative_to(PROTOCOL_ROOT).as_posix(),
            "asyncapi": ASYNCAPI_SOURCE.relative_to(PROTOCOL_ROOT).as_posix(),
            "fixtures": FIXTURE_INDEX.relative_to(PROTOCOL_ROOT).as_posix(),
        },
        "source_sha256": {
            OPENAPI_SOURCE.relative_to(PROTOCOL_ROOT).as_posix(): _sha256(
                OPENAPI_SOURCE.read_text(encoding="utf-8")
            ),
            ASYNCAPI_SOURCE.relative_to(PROTOCOL_ROOT).as_posix(): _sha256(
                ASYNCAPI_SOURCE.read_text(encoding="utf-8")
            ),
        },
        "artifacts": [*artifacts],
        "schemas": sorted(schemas),
        "fixtures": fixtures,
        "notes": [
            "TypeScript outputs are generated by scripts/generate.mjs after this build.",
            "X-01 contract cut is incomplete until B-19 and C-16 slices are merged.",
        ],
    }
    artifacts["generated/manifest.json"] = _dump_json(manifest)
    return artifacts


def _existing_generated_files() -> set[str]:
    existing: set[str] = set()
    for directory in ("openapi", "asyncapi", "json-schema"):
        base = GENERATED / directory
        if base.exists():
            for path in base.rglob("*"):
                if path.is_file():
                    existing.add(path.relative_to(PROTOCOL_ROOT).as_posix())
    manifest = GENERATED / "manifest.json"
    if manifest.exists():
        existing.add(manifest.relative_to(PROTOCOL_ROOT).as_posix())
    return existing


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--check",
        action="store_true",
        help="validate and verify generated files are current without writing",
    )
    args = parser.parse_args()

    try:
        artifacts = build()
    except Exception as exc:
        print(f"protocol build failed: {exc}", file=sys.stderr)
        return 1

    if args.check:
        existing = _existing_generated_files()
        expected = set(artifacts)
        missing = sorted(expected - existing)
        extra = sorted(existing - expected)
        changed = sorted(
            path
            for path, content in artifacts.items()
            if path in existing and (PROTOCOL_ROOT / path).read_text(encoding="utf-8") != content
        )
        if missing or extra or changed:
            print("protocol artifacts are not current", file=sys.stderr)
            for label, paths in (("missing", missing), ("stale", changed), ("extra", extra)):
                for path in paths:
                    print(f"  {label}: {path}", file=sys.stderr)
            return 1
        print(f"protocol artifacts are current ({len(artifacts)} files)")
        return 0

    existing = _existing_generated_files()
    for path in sorted(existing - set(artifacts)):
        (PROTOCOL_ROOT / path).unlink()
    for path, content in artifacts.items():
        target = PROTOCOL_ROOT / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
    print(f"wrote {len(artifacts)} protocol artifacts")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
