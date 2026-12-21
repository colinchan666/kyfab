import json
import subprocess
import sys
from pathlib import Path

PROTOCOL_ROOT = Path(__file__).resolve().parents[1]


def test_generated_a_contract_artifacts_are_current() -> None:
    result = subprocess.run(
        [sys.executable, str(PROTOCOL_ROOT / "scripts" / "build.py"), "--check"],
        cwd=PROTOCOL_ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr or result.stdout


def test_a_contract_covers_the_implemented_auth_and_iam_surface() -> None:
    openapi = json.loads(
        (PROTOCOL_ROOT / "generated" / "openapi" / "a-control-plane.openapi.json").read_text()
    )
    paths = openapi["paths"]

    assert "/api/v1/auth/oidc/start" in paths
    assert "/api/v1/auth/oidc/callback" in paths
    assert "/api/v1/auth/session/exchange" in paths
    assert "/api/v1/auth/session/refresh" in paths
    assert "/api/v1/auth/logout" in paths
    assert "/api/v1/me" in paths
    assert "/api/v1/enterprises/{enterprise_id}/teams" in paths
    assert "/api/v1/teams/{team_id}/members" in paths
    assert "/api/v1/enterprises/{enterprise_id}/audit-events" in paths
    assert openapi["info"]["x-contract-owner"] == "A"

    for path, method in (
        ("/api/v1/auth/oidc/start", "post"),
        ("/api/v1/auth/oidc/callback", "get"),
        ("/api/v1/auth/session/exchange", "post"),
        ("/api/v1/auth/session/refresh", "post"),
    ):
        assert paths[path][method]["security"] == []

    # Logout inherits the top-level bearerAuth requirement.
    assert "security" not in paths["/api/v1/auth/logout"]["post"]
    assert {"403", "429"} <= set(paths["/api/v1/auth/oidc/start"]["post"]["responses"])


def test_domain_event_envelope_is_a_versioned_json_schema() -> None:
    schema = json.loads(
        (
            PROTOCOL_ROOT / "generated" / "json-schema" / "DomainEventEnvelope.schema.json"
        ).read_text()
    )
    assert schema["$schema"] == "https://json-schema.org/draft/2020-12/schema"
    assert schema["$ref"] == "#/$defs/DomainEventEnvelope"
    assert "event_id" in schema["$defs"]["DomainEventEnvelope"]["required"]
    assert "actor" in schema["$defs"]["DomainEventEnvelope"]["required"]


def test_implemented_a03_routes_are_published_in_the_a_contract() -> None:
    from kyfab.api.app import create_app
    from kyfab.core.config import Settings

    actual = create_app(Settings(environment="test", _env_file=None)).openapi()
    contract = json.loads(
        (PROTOCOL_ROOT / "generated" / "openapi" / "a-control-plane.openapi.json").read_text()
    )
    implemented = {
        path: methods
        for path, methods in actual["paths"].items()
        if path.startswith("/api/v1/auth/") or path == "/api/v1/me"
    }
    assert implemented
    for path, methods in implemented.items():
        assert path in contract["paths"]
        for method in methods:
            assert method in contract["paths"][path]


def test_asyncapi_artifact_is_generated_and_versioned() -> None:
    document = json.loads(
        (PROTOCOL_ROOT / "generated" / "asyncapi" / "platform-events.asyncapi.json").read_text()
    )
    assert document["asyncapi"] == "3.1.0"
    assert "DomainEvent" in document["channels"]["domainEvents"]["messages"]
    assert "DomainEventEnvelope" in document["components"]["schemas"]
