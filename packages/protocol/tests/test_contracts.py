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
    assert "/api/v1/enterprises/{enterprise_id}/users" in paths
    assert "/api/v1/enterprises/{enterprise_id}/users/{user_id}" in paths
    assert "/api/v1/teams/{team_id}" in paths
    assert "/api/v1/authz/query" in paths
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


def test_a04_admin_and_a05_permission_contract_shape() -> None:
    openapi = json.loads(
        (PROTOCOL_ROOT / "generated" / "openapi" / "a-control-plane.openapi.json").read_text()
    )
    schemas = openapi["components"]["schemas"]
    assert set(schemas["PermissionDecision"]["required"]) == {
        "allowed",
        "action",
        "resource",
        "reason",
        "role",
    }
    assert "deny_by_default" in schemas["PermissionDecision"]["properties"]["reason"]["enum"]
    assert schemas["PermissionQuery"]["additionalProperties"] is False
    assert schemas["EnterpriseUserUpdate"]["minProperties"] == 1
    assert schemas["TeamUpdate"]["minProperties"] == 1

    for path, method in (
        ("/api/v1/enterprises/{enterprise_id}/users/{user_id}", "patch"),
        ("/api/v1/teams/{team_id}", "patch"),
    ):
        parameters = openapi["paths"][path][method].get("parameters", [])
        assert any(
            parameter.get("$ref") == "#/components/parameters/IdempotencyKey"
            for parameter in parameters
        )

    query_operation = openapi["paths"]["/api/v1/authz/query"]["post"]
    assert "IdempotencyKey" not in json.dumps(query_operation)
    assert "403" not in query_operation["responses"]


def test_a06_a07_a09_contract_shapes_and_paths() -> None:
    openapi = json.loads(
        (PROTOCOL_ROOT / "generated" / "openapi" / "a-control-plane.openapi.json").read_text()
    )
    schemas = openapi["components"]["schemas"]
    paths = openapi["paths"]

    for path in (
        "/api/v1/enterprises/{enterprise_id}/runtime-registration-tokens",
        "/api/v1/enterprises/{enterprise_id}/quota-policies",
        "/api/v1/enterprises/{enterprise_id}/quota-policies/{key}",
        "/api/v1/me/inbox",
        "/api/v1/me/inbox/{notification_id}/read",
    ):
        assert path in paths

    assert {"token", "token_type", "owner_type", "owner_id", "expires_at"} <= set(
        schemas["RuntimeRegistrationToken"]["required"]
    )
    assert {"enterprise_id", "project_id", "runtime_id", "run_id", "role", "scope", "exp"} <= set(
        schemas["RunTokenClaims"]["required"]
    )
    assert schemas["NodeCredentialClaims"]["properties"]["token_use"]["enum"] == ["node"]
    assert schemas["QuotaPolicy"]["properties"]["scope_type"]["$ref"].endswith("/QuotaScopeType")
    assert schemas["QuotaPolicyUpsert"]["properties"]["value"]["minimum"] == 0
    assert set(schemas["QuotaExceededDetails"]["required"]) == {"key", "limit", "current"}
    assert "unread_count" in schemas["NotificationListResponse"]["required"]
    assert "additionalProperties" in schemas["NotificationPayload"]
    assert set(schemas["MeResponse"]["required"]) == {"user", "enterprise", "teams", "projects"}
    assert set(schemas["MeTeamSummary"]["required"]) == {"id", "name", "slug", "role"}
    assert set(schemas["MeProjectSummary"]["required"]) == {"id", "name", "team_id", "role"}

    for path, method in (
        ("/api/v1/enterprises/{enterprise_id}/runtime-registration-tokens", "post"),
        ("/api/v1/enterprises/{enterprise_id}/quota-policies/{key}", "put"),
        ("/api/v1/me/inbox/{notification_id}/read", "post"),
    ):
        refs = [
            parameter.get("$ref")
            for parameter in openapi["paths"][path][method].get("parameters", [])
        ]
        assert "#/components/parameters/IdempotencyKey" in refs


def test_implemented_a04_iam_routes_are_published_in_the_a_contract() -> None:
    from kyfab.api.app import create_app
    from kyfab.core.config import Settings

    actual = create_app(Settings(environment="test", _env_file=None)).openapi()
    contract = json.loads(
        (PROTOCOL_ROOT / "generated" / "openapi" / "a-control-plane.openapi.json").read_text()
    )
    implemented = {
        path: methods
        for path, methods in actual["paths"].items()
        if path.startswith("/api/v1/enterprises") or path.startswith("/api/v1/teams")
    }
    assert implemented
    for path, methods in implemented.items():
        assert path in contract["paths"], path
        for method in methods:
            assert method in contract["paths"][path], f"{method.upper()} {path}"


def test_implemented_a05_permission_query_route_is_published() -> None:
    from kyfab.api.app import create_app
    from kyfab.core.config import Settings

    actual = create_app(Settings(environment="test", _env_file=None)).openapi()
    contract = json.loads(
        (PROTOCOL_ROOT / "generated" / "openapi" / "a-control-plane.openapi.json").read_text()
    )
    assert "/api/v1/authz/query" in actual["paths"]
    assert actual["paths"]["/api/v1/authz/query"]["post"]["operationId"] == "queryPermission"
    assert "/api/v1/authz/query" in contract["paths"]
    assert contract["paths"]["/api/v1/authz/query"]["post"]["operationId"] == "queryPermission"


def test_implemented_a07_quota_routes_are_published() -> None:
    from kyfab.api.app import create_app
    from kyfab.core.config import Settings

    actual = create_app(Settings(environment="test", _env_file=None)).openapi()
    contract = json.loads(
        (PROTOCOL_ROOT / "generated" / "openapi" / "a-control-plane.openapi.json").read_text()
    )
    paths = {
        "/api/v1/enterprises/{enterprise_id}/quota-policies": "get",
        "/api/v1/enterprises/{enterprise_id}/quota-policies/{key}": "put",
    }
    for path, method in paths.items():
        assert path in actual["paths"]
        assert (
            actual["paths"][path][method]["operationId"]
            == contract["paths"][path][method]["operationId"]
        )


def test_implemented_a09_inbox_routes_are_published() -> None:
    from kyfab.api.app import create_app
    from kyfab.core.config import Settings

    actual = create_app(Settings(environment="test", _env_file=None)).openapi()
    contract = json.loads(
        (PROTOCOL_ROOT / "generated" / "openapi" / "a-control-plane.openapi.json").read_text()
    )
    paths = {
        "/api/v1/me/inbox": "get",
        "/api/v1/me/inbox/{notification_id}/read": "post",
    }
    for path, method in paths.items():
        assert path in actual["paths"]
        assert (
            actual["paths"][path][method]["operationId"]
            == contract["paths"][path][method]["operationId"]
        )


def test_implemented_a06_runtime_registration_route_is_published() -> None:
    from kyfab.api.app import create_app
    from kyfab.core.config import Settings

    actual = create_app(Settings(environment="test", _env_file=None)).openapi()
    contract = json.loads(
        (PROTOCOL_ROOT / "generated" / "openapi" / "a-control-plane.openapi.json").read_text()
    )
    path = "/api/v1/enterprises/{enterprise_id}/runtime-registration-tokens"
    assert (
        actual["paths"][path]["post"]["operationId"]
        == contract["paths"][path]["post"]["operationId"]
    )
