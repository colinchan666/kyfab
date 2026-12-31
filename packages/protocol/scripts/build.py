#!/usr/bin/env python3
"""Validate Kyfab protocol sources and generate deterministic contract artifacts."""

from __future__ import annotations

import argparse
import copy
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
# The OpenAPI contract: one merged normative source. The A/B/C slices
# (a-control-plane / b-agent / c-work) were parallel development sources,
# folded into this file at the 0.1.0-w2-draft revision; slice provenance
# stays visible through path tags. All component names are globally unique.
OPENAPI_SOURCES = [
    CONTRACTS / "openapi" / "openapi.yaml",
]
ASYNCAPI_SOURCE = CONTRACTS / "asyncapi" / "platform-events.yaml"
FIXTURE_INDEX = CONTRACTS / "fixtures" / "index.json"

SCHEMA_BASE_URI = "https://contracts.kyfab.dev/"
COMPONENT_KINDS = ("schemas", "responses", "parameters", "securitySchemes")


def _dump_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, indent=2) + "\n"


def _sha256(content: str) -> str:
    return hashlib.sha256(content.encode("utf-8")).hexdigest()


def _load_yaml(path: Path) -> dict[str, Any]:
    loaded = yaml.safe_load(path.read_text(encoding="utf-8"))
    if not isinstance(loaded, dict):
        raise ValueError(f"{path} must contain a YAML mapping")
    return loaded


def _all_schemas(
    openapi_sources: list[tuple[Path, dict[str, Any]]],
    asyncapi: dict[str, Any],
) -> dict[str, Any]:
    schemas: dict[str, Any] = {}
    for _, doc in openapi_sources:
        doc_schemas = doc.get("components", {}).get("schemas", {})
        overlap = set(schemas).intersection(doc_schemas)
        if overlap:
            raise ValueError(f"duplicate component schema names: {sorted(overlap)}")
        schemas.update(doc_schemas)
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


def _rewrite_refs(node: Any, source: str, target: str) -> Any:
    if isinstance(node, dict):
        rewritten: dict[str, Any] = {}
        for key, value in node.items():
            if key == "$ref" and isinstance(value, str) and value.startswith(source):
                rewritten[key] = target + value.removeprefix(source)
            else:
                rewritten[key] = _rewrite_refs(value, source, target)
        return rewritten
    if isinstance(node, list):
        return [_rewrite_refs(item, source, target) for item in node]
    return node


def _collect_component_refs(node: Any) -> set[str]:
    refs: set[str] = set()
    if isinstance(node, dict):
        for key, value in node.items():
            if key == "$ref" and isinstance(value, str) and value.startswith("#/components/"):
                refs.add(value)
            else:
                refs.update(_collect_component_refs(value))
    elif isinstance(node, list):
        for item in node:
            refs.update(_collect_component_refs(item))
    return refs


def _owner_of(doc: dict[str, Any]) -> str:
    owner = str(doc.get("info", {}).get("x-contract-owner", "")).strip()
    if not owner:
        raise ValueError("every OpenAPI source must declare info.x-contract-owner")
    return owner


def _owner_uri_segment(owner: str) -> str:
    return owner.lower()


def _load_openapi_sources() -> tuple[
    list[tuple[Path, dict[str, Any]]], list[tuple[Path, dict[str, Any]]]
]:
    """Load OpenAPI sources and verify component-reference self-containment.

    The merged contract is the single source, so every #/components/... ref
    must resolve inside the same document. The resolution loop below stays
    as a self-containment check (it would inject nothing on a self-contained
    document but raises on any unresolved reference).

    Returns (raw_sources, resolved_sources): both are single-entry lists for
    the merged source; raw is the untouched document and resolved is the
    validated, emitted bundle.
    """

    raw = [(path, _load_yaml(path)) for path in OPENAPI_SOURCES]
    pool: dict[tuple[str, str], dict[str, Any]] = {}
    owners: dict[tuple[str, str], str] = {}
    for path, doc in raw:
        components = doc.get("components", {})
        for kind in COMPONENT_KINDS:
            for name, definition in (components.get(kind) or {}).items():
                key = (kind, name)
                if key in pool:
                    raise ValueError(
                        f"duplicate component {kind}/{name} in {path.name}; "
                        "shared components must be defined once in their owning slice"
                    )
                pool[key] = definition
                owners[key] = _owner_of(doc)

    resolved: list[tuple[Path, dict[str, Any]]] = []
    for path, doc in raw:
        doc = copy.deepcopy(doc)
        local = doc.setdefault("components", {})
        # Inject cross-slice components to a fixpoint: an injected component
        # may itself reference further shared components (for example
        # UserProfile -> EnterpriseRole).
        for _ in range(len(pool) + 1):
            missing: set[tuple[str, str]] = set()
            for ref in _collect_component_refs(doc):
                parts = ref.split("/")
                if len(parts) != 4 or parts[1] != "components":
                    continue
                kind, name = parts[2], parts[3]
                if kind not in COMPONENT_KINDS:
                    continue
                if name not in (local.get(kind) or {}):
                    if (kind, name) not in pool:
                        raise ValueError(f"unresolved component reference in {path.name}: {ref}")
                    missing.add((kind, name))
            # Top-level security requirements reference security schemes by
            # name (no $ref); treat them as implicit references to shared
            # schemes.
            for requirement in doc.get("security", []) or []:
                for name in requirement:
                    if name not in (local.get("securitySchemes") or {}):
                        if ("securitySchemes", name) not in pool:
                            raise ValueError(f"unresolved security scheme in {path.name}: {name}")
                        missing.add(("securitySchemes", name))
            if not missing:
                break
            for kind, name in sorted(missing):
                local.setdefault(kind, {})[name] = copy.deepcopy(pool[(kind, name)])
        resolved.append((path, doc))
    return raw, resolved


def _extract_schema(
    name: str,
    all_schemas: dict[str, Any],
    version: str,
    base_uri: str,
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
        "$id": f"{base_uri}{version}/{name}.schema.json",
        "title": name,
        "$defs": {
            schema_name: _rewrite_refs(
                all_schemas[schema_name], "#/components/schemas/", "#/$defs/"
            )
            for schema_name in sorted(visited)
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

    raw_sources, resolved_sources = _load_openapi_sources()
    for _, doc in resolved_sources:
        validate_openapi(doc)
    asyncapi = _load_yaml(ASYNCAPI_SOURCE)
    if asyncapi.get("asyncapi") != "3.1.0":
        raise ValueError("AsyncAPI source must use version 3.1.0")

    versions = {str(doc["info"]["version"]) for _, doc in raw_sources}
    if len(versions) != 1:
        raise ValueError(f"OpenAPI sources must share one version: {sorted(versions)}")
    version = versions.pop()

    all_schemas = _all_schemas(raw_sources, asyncapi)
    schema_owners: dict[str, str] = {}
    for _, doc in raw_sources:
        owner = _owner_of(doc)
        for name in doc.get("components", {}).get("schemas", {}):
            schema_owners[name] = owner
    for name in asyncapi.get("components", {}).get("schemas", {}):
        schema_owners.setdefault(name, _owner_of(asyncapi))

    schemas = {
        name: _extract_schema(
            name,
            all_schemas,
            version,
            f"{SCHEMA_BASE_URI}{_owner_uri_segment(schema_owners[name])}/",
        )
        for name in all_schemas
    }

    fixtures = _fixtures()
    for fixture in fixtures:
        _validate_fixture(fixture, schemas)

    # Resolve the sibling OpenAPI source against the generated JSON bundle.
    asyncapi_json = _dump_json(
        _rewrite_refs(asyncapi, "../openapi/openapi.yaml#", "../openapi/openapi.json#")
    )
    artifacts: dict[str, str] = {
        "generated/asyncapi/platform-events.asyncapi.json": asyncapi_json,
    }
    slices: list[dict[str, Any]] = []
    for path, doc in resolved_sources:
        relative = path.relative_to(PROTOCOL_ROOT).as_posix()
        artifacts[f"generated/openapi/{path.stem}.json"] = _dump_json(doc)
        slices.append(
            {
                "owner": _owner_of(doc),
                "version": version,
                "status": doc["info"].get("x-contract-status", "draft"),
                "source": relative,
                "source_sha256": _sha256(path.read_text(encoding="utf-8")),
                "bundle": f"generated/openapi/{path.stem}.json",
            }
        )
    for name, schema in sorted(schemas.items()):
        artifacts[f"generated/json-schema/{name}.schema.json"] = _dump_json(schema)

    manifest = {
        "contract": "kyfab-protocol",
        "version": version,
        "slices": slices,
        "sources": {
            "openapi": [path.relative_to(PROTOCOL_ROOT).as_posix() for path, _ in raw_sources],
            "asyncapi": ASYNCAPI_SOURCE.relative_to(PROTOCOL_ROOT).as_posix(),
            "fixtures": FIXTURE_INDEX.relative_to(PROTOCOL_ROOT).as_posix(),
        },
        "source_sha256": {
            ASYNCAPI_SOURCE.relative_to(PROTOCOL_ROOT).as_posix(): _sha256(
                ASYNCAPI_SOURCE.read_text(encoding="utf-8")
            ),
        },
        "artifacts": [*artifacts],
        "schemas": sorted(schemas),
        "typescript_event_schemas": [
            "DomainEventEnvelope",
            "OutboxEvent",
            "TaskEventData",
            "RunEventData",
            "MessageEventData",
        ],
        "fixtures": fixtures,
        "notes": [
            "TypeScript outputs are generated by scripts/generate.mjs after this build.",
            "The A/B/C development slices are merged into the single normative "
            "contract source contracts/openapi/openapi.yaml; provenance stays "
            "visible through the path tags.",
            "X-01 W2 contract cut: the A, B (B-19), and C (C-16) surfaces are all "
            "present at this revision; W4 freeze follows the M1 PoC review.",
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
