import json
import subprocess
import sys
from pathlib import Path
from unittest.mock import Mock

import pytest
import yaml
from jsonschema import Draft202012Validator, FormatChecker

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


def test_c02_c03_review_contract_decisions_are_locked() -> None:
    openapi = json.loads((PROTOCOL_ROOT / "generated" / "openapi" / "openapi.json").read_text())
    schemas = openapi["components"]["schemas"]

    settings = schemas["ProjectSettings"]["properties"]
    for field in (
        "offer_ttl_seconds",
        "execution_authorization_ttl_seconds",
        "tool_approval_ttl_seconds",
    ):
        assert settings[field]["minimum"] == 1
        assert settings[field]["maximum"] == 2_592_000
        assert settings[field]["type"] == "integer"
    assert "does not extend" in settings["execution_authorization_ttl_seconds"]["description"]

    expires_description = schemas["TaskExecutionAuthorization"]["properties"]["expires_at"][
        "description"
    ]
    assert "Fixed end-to-end deadline" in expires_description
    user_patch = openapi["paths"]["/api/v1/enterprises/{enterprise_id}/users/{user_id}"]["patch"]
    assert {"409", "503"} <= user_patch["responses"].keys()
    auth_schema = json.loads(
        (PROTOCOL_ROOT / "generated/json-schema/TaskExecutionAuthorization.schema.json").read_text()
    )
    auth = json.loads(
        (PROTOCOL_ROOT / "contracts/fixtures/work/task-execution-authorizations.json").read_text()
    )["items"][0]
    validator = Draft202012Validator(auth_schema, format_checker=FormatChecker())
    assert validator.is_valid(auth)
    assert not validator.is_valid({**auth, "expires_at": None})
    assert not validator.is_valid({k: v for k, v in auth.items() if k != "expires_at"})

    task_data = schemas["TaskEventData"]["properties"]
    assert task_data["reason"]["maxLength"] == 500
    assert task_data["summary"]["maxLength"] == 1000
    assert set(task_data["summary"]["type"]) == {"string", "null"}

    settings_schema = json.loads(
        (PROTOCOL_ROOT / "generated" / "json-schema" / "ProjectSettings.schema.json").read_text()
    )
    settings_validator = Draft202012Validator(settings_schema, format_checker=FormatChecker())
    assert settings_validator.is_valid({"execution_authorization_ttl_seconds": 2_592_000})
    assert not settings_validator.is_valid({"execution_authorization_ttl_seconds": 2_592_001})
    assert not settings_validator.is_valid({"execution_authorization_ttl_seconds": None})
    assert not settings_validator.is_valid({"offer_ttl_seconds": True})

    task_data_schema = json.loads(
        (PROTOCOL_ROOT / "generated" / "json-schema" / "TaskEventData.schema.json").read_text()
    )
    fixture = json.loads(
        (
            PROTOCOL_ROOT / "contracts" / "fixtures" / "events" / "task-submitted-event-data.json"
        ).read_text()
    )
    task_data_validator = Draft202012Validator(task_data_schema, format_checker=FormatChecker())
    assert task_data_validator.is_valid(fixture)
    long_summary = {**fixture, "summary": "s" * 1000}
    assert task_data_validator.is_valid(long_summary)
    assert not task_data_validator.is_valid({**fixture, "summary": "s" * 1001})
    assert not task_data_validator.is_valid({**fixture, "reason": "r" * 501})


def test_a_contract_covers_the_implemented_auth_and_iam_surface() -> None:
    openapi = json.loads((PROTOCOL_ROOT / "generated" / "openapi" / "openapi.json").read_text())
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
    assert openapi["info"]["x-contract-owner"] == "X"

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


@pytest.mark.parametrize(
    ("actor_fields", "valid"),
    [
        ({}, True),
        ({"actor_type": None}, True),
        ({"actor_id": None}, True),
        ({"actor_type": None, "actor_id": None}, True),
        ({"actor_type": "user", "actor_id": "user-1"}, True),
        ({"actor_type": "agent", "actor_id": "agent-1"}, True),
        ({"actor_type": "system", "actor_id": "control-plane"}, True),
        ({"actor_type": "user", "actor_id": "a" * 200}, True),
        ({"actor_type": "user"}, False),
        ({"actor_id": "user-1"}, False),
        ({"actor_type": "user", "actor_id": None}, False),
        ({"actor_type": None, "actor_id": "user-1"}, False),
        ({"actor_type": "bot", "actor_id": "bot-1"}, False),
        ({"actor_type": "user", "actor_id": ""}, False),
        ({"actor_type": "user", "actor_id": "a" * 201}, False),
    ],
)
def test_outbox_actor_contract_matches_writer(
    actor_fields: dict[str, str | None], valid: bool
) -> None:
    from kyfab.modules.platform.outbox import append_outbox_event

    schema = json.loads(
        (PROTOCOL_ROOT / "generated" / "json-schema" / "OutboxEvent.schema.json").read_text()
    )
    fixture = json.loads(
        (PROTOCOL_ROOT / "contracts" / "fixtures" / "events" / "outbox-event.json").read_text()
    )
    value = {key: item for key, item in fixture.items() if key not in {"actor_type", "actor_id"}}
    value.update(actor_fields)
    assert Draft202012Validator(schema, format_checker=FormatChecker()).is_valid(value) is valid

    session = Mock()
    fields = {
        "enterprise_id": fixture["enterprise_id"],
        "aggregate_type": fixture["aggregate_type"],
        "aggregate_id": fixture["aggregate_id"],
        "event_type": fixture["type"],
        "payload": fixture["payload"],
        **actor_fields,
    }
    if valid:
        event = append_outbox_event(session, **fields)
        assert event.actor_type == actor_fields.get("actor_type")
        assert event.actor_id == actor_fields.get("actor_id")
        session.add.assert_called_once_with(event)
    else:
        with pytest.raises(ValueError):
            append_outbox_event(session, **fields)
        session.add.assert_not_called()


def test_implemented_a03_routes_are_published_in_the_a_contract() -> None:
    from kyfab.api.app import create_app
    from kyfab.core.config import Settings

    actual = create_app(Settings(environment="test", _env_file=None)).openapi()
    contract = json.loads((PROTOCOL_ROOT / "generated" / "openapi" / "openapi.json").read_text())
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


def _gateway_fixture(name: str) -> dict:
    suffix = name.replace(".", "-").replace("_", "-")
    return json.loads(
        (PROTOCOL_ROOT / f"contracts/fixtures/agent/gateway-frame-{suffix}.json").read_text()
    )


@pytest.fixture(scope="module")
def gateway_schema() -> Draft202012Validator:
    schema = json.loads(
        (PROTOCOL_ROOT / "generated/json-schema/GatewayFrame.schema.json").read_text()
    )
    return Draft202012Validator(schema, format_checker=FormatChecker())


def test_worker_start_fixture_chain_and_scheduler_compatibility(gateway_schema) -> None:
    hello = _gateway_fixture("node.hello")
    welcome = json.loads(
        (PROTOCOL_ROOT / "contracts/fixtures/agent/gateway-node-welcome-payload.json").read_text()
    )
    assert "worker_start_v1" in hello["payload"]["capabilities"]
    assert welcome["worker_start_v1"] is True
    reply = {**hello, "type": "node.welcome", "payload": welcome}
    gateway_schema.validate(reply)
    welcome["worker_start_v1"] = False
    assert not gateway_schema.is_valid(reply)
    del welcome["worker_start_v1"]
    gateway_schema.validate(reply)
    lease = _gateway_fixture("run.lease")
    request = _gateway_fixture("run.start_requested")
    grant = _gateway_fixture("run.start_granted")
    denial = _gateway_fixture("run.start_denied")
    started = _gateway_fixture("run.started")
    assert request["correlation_id"] == lease["command_id"]
    assert grant["correlation_id"] == denial["correlation_id"] == request["message_id"]
    assert started["correlation_id"] == grant["command_id"]
    assert grant["payload"]["runtime_id"] == welcome["runtime_id"]
    assert grant["payload"]["grant_expires_at"] == lease["payload"]["lease_expires_at"]
    for frame in (request, grant, denial, started):
        for key in ("run_id", "lease_id"):
            assert frame["payload"][key] == lease["payload"][key]
    for key in ("task_id", "authorization_id"):
        payload = lease["payload"].copy()
        del payload[key]
        assert not gateway_schema.is_valid({**lease, "payload": payload})
        assert not gateway_schema.is_valid({**lease, "payload": {**payload, key: None}})
    assert not gateway_schema.is_valid({**lease, "command_id": None})
    lease["payload"].update(kind="scheduler", task_id=None, authorization_id=None)
    gateway_schema.validate(lease)
    gateway_schema.validate({**started, "correlation_id": None})


@pytest.mark.parametrize("name", ["run.start_requested", "run.start_granted", "run.start_denied"])
def test_worker_handshake_rejects_invalid_envelopes_and_payloads(gateway_schema, name) -> None:
    frame = _gateway_fixture(name)
    gateway_schema.validate(frame)
    assert not gateway_schema.is_valid({**frame, "protocol_version": 2})
    for key in ("correlation_id", "message_id", "payload"):
        assert not gateway_schema.is_valid({k: v for k, v in frame.items() if k != key})
    for bad in (None, "", "x" * 129, 1):
        assert not gateway_schema.is_valid({**frame, "correlation_id": bad})
    if name == "run.start_granted":
        assert not gateway_schema.is_valid({k: v for k, v in frame.items() if k != "command_id"})
        for bad in (None, "", "x" * 129):
            assert not gateway_schema.is_valid({**frame, "command_id": bad})
    else:
        assert not gateway_schema.is_valid({**frame, "command_id": "not-a-command"})
    payload = frame["payload"]
    for key in payload:
        assert not gateway_schema.is_valid(
            {**frame, "payload": {k: v for k, v in payload.items() if k != key}}
        )
        assert not gateway_schema.is_valid({**frame, "payload": {**payload, key: None}})
    invalid = {"enterprise_id": "untrusted", "run_id": "bad-id", "lease_id": ""}
    if name == "run.start_granted":
        invalid.update(runtime_id="bad-id", grant_expires_at="2026-12-18T08:50:00+05:00")
    if name == "run.start_denied":
        invalid["reason_code"] = "unknown"
        for reason in (
            "authorization_invalid",
            "lease_invalid",
            "run_not_startable",
            "dependency_unavailable",
            "request_conflict",
        ):
            gateway_schema.validate({**frame, "payload": {**payload, "reason_code": reason}})
    for key, value in invalid.items():
        assert not gateway_schema.is_valid({**frame, "payload": {**payload, key: value}})


def test_rejected_command_needs_a_reason(gateway_schema) -> None:
    frame = _gateway_fixture("command.ack")
    frame["payload"]["status"] = "rejected"
    for bad in (None, ""):
        frame["payload"]["error_code"] = bad
        assert not gateway_schema.is_valid(frame)
    del frame["payload"]["error_code"]
    assert not gateway_schema.is_valid(frame)
    frame["payload"]["error_code"] = "lease_invalid"
    gateway_schema.validate(frame)


def test_worker_start_asyncapi_frames_resolve_to_the_openapi_bundle() -> None:
    from referencing import Registry
    from referencing.jsonschema import DRAFT202012

    generated = PROTOCOL_ROOT / "generated"
    document = json.loads((generated / "asyncapi/platform-events.asyncapi.json").read_text())
    bundle = json.loads((generated / "openapi/openapi.json").read_text())
    registry = Registry().with_resource(
        (generated / "openapi/openapi.json").as_uri(), DRAFT202012.create_resource(bundle)
    )
    messages = document["channels"]["workerStart"]["messages"]
    directions = {
        "receive": {"command.ack", "run.start_requested", "run.started"},
        "send": {"run.lease", "run.start_granted", "run.start_denied"},
    }
    for action, names in directions.items():
        op = document["operations"][f"{action}WorkerStart"]
        assert op["action"] == action
        assert op["channel"]["$ref"] == "#/channels/workerStart"
        assert {messages[m["$ref"].split("/")[-1]]["name"] for m in op["messages"]} == names
    for message in messages.values():
        frame = _gateway_fixture(message["name"])
        schema = {
            "$id": (generated / "asyncapi/platform-events.asyncapi.json").as_uri(),
            **message["payload"],
        }
        validator = Draft202012Validator(schema, registry=registry, format_checker=FormatChecker())
        validator.validate(frame)
        for other in messages.values():
            if other != message:
                assert not validator.is_valid(_gateway_fixture(other["name"]))
        if frame["type"] == "run.started":
            del frame["correlation_id"]
            assert not validator.is_valid(frame)
        if frame["type"] == "run.lease":
            frame["payload"]["kind"] = "scheduler"
            assert not validator.is_valid(frame)


def test_a04_admin_and_a05_permission_contract_shape() -> None:
    openapi = json.loads((PROTOCOL_ROOT / "generated" / "openapi" / "openapi.json").read_text())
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
    openapi = json.loads((PROTOCOL_ROOT / "generated" / "openapi" / "openapi.json").read_text())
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
    contract = json.loads((PROTOCOL_ROOT / "generated" / "openapi" / "openapi.json").read_text())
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
    contract = json.loads((PROTOCOL_ROOT / "generated" / "openapi" / "openapi.json").read_text())
    assert "/api/v1/authz/query" in actual["paths"]
    assert actual["paths"]["/api/v1/authz/query"]["post"]["operationId"] == "queryPermission"
    assert "/api/v1/authz/query" in contract["paths"]
    assert contract["paths"]["/api/v1/authz/query"]["post"]["operationId"] == "queryPermission"


def test_implemented_a07_quota_routes_are_published() -> None:
    from kyfab.api.app import create_app
    from kyfab.core.config import Settings

    actual = create_app(Settings(environment="test", _env_file=None)).openapi()
    contract = json.loads((PROTOCOL_ROOT / "generated" / "openapi" / "openapi.json").read_text())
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
    contract = json.loads((PROTOCOL_ROOT / "generated" / "openapi" / "openapi.json").read_text())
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
    contract = json.loads((PROTOCOL_ROOT / "generated" / "openapi" / "openapi.json").read_text())
    path = "/api/v1/enterprises/{enterprise_id}/runtime-registration-tokens"
    assert (
        actual["paths"][path]["post"]["operationId"]
        == contract["paths"][path]["post"]["operationId"]
    )


def test_c_contract_covers_the_work_and_knowledge_surface() -> None:
    contract = json.loads((PROTOCOL_ROOT / "generated" / "openapi" / "openapi.json").read_text())
    paths = contract["paths"]

    assert contract["info"]["x-contract-owner"] == "X"
    assert "/api/v1/teams/{team_id}/projects" in paths
    assert "/api/v1/projects/{project_id}" in paths
    assert "/api/v1/projects/{project_id}/members" in paths
    assert "/api/v1/projects/{project_id}/members/{user_id}" in paths
    assert "/api/v1/projects/{project_id}/audit-events" in paths
    assert "/api/v1/projects/{project_id}/tasks" in paths
    assert "/api/v1/projects/{project_id}/tasks/{task_id}" in paths
    assert "/api/v1/projects/{project_id}/tasks/{task_id}/offers" in paths
    assert "/api/v1/projects/{project_id}/tasks/{task_id}/accept" in paths
    assert "/api/v1/projects/{project_id}/tasks/{task_id}/decline" in paths
    assert "/api/v1/projects/{project_id}/tasks/{task_id}/start" in paths
    assert "/api/v1/projects/{project_id}/tasks/{task_id}/submit" in paths
    assert "/api/v1/projects/{project_id}/tasks/{task_id}/review" in paths
    assert "/api/v1/projects/{project_id}/tasks/{task_id}/cancel" in paths
    assert "/api/v1/projects/{project_id}/tasks/{task_id}/acceptances" in paths
    assert "/api/v1/projects/{project_id}/tasks/{task_id}/execution-authorizations" in paths
    decision = "/api/v1/projects/{project_id}/execution-authorizations/{authorization_id}/decision"
    assert decision in paths
    assert "/api/v1/projects/{project_id}/tasks/{task_id}/comments" in paths
    assert "/api/v1/projects/{project_id}/knowledge-mounts" in paths
    assert "/api/v1/projects/{project_id}/knowledge-mounts/{mount_id}" in paths
    assert "/api/v1/knowledge/spaces" in paths
    assert "/api/v1/knowledge/spaces/{space_id}/collections" in paths
    assert "/api/v1/knowledge/collections/{collection_id}/documents" in paths
    assert "/api/v1/knowledge/collections/{collection_id}/snapshots" in paths
    assert "/api/v1/knowledge/collections/{collection_id}/grants" in paths
    assert "/api/v1/knowledge/documents/{document_id}/revisions" in paths
    assert "/api/v1/knowledge/documents/{document_id}/promote" in paths
    assert "/api/v1/projects/{project_id}/knowledge/search" in paths


def test_the_merged_contract_is_the_single_normative_source() -> None:
    """The A/B/C development slices are folded into one contract source.

    The merged file must be self-contained: every #/components/... ref
    resolves inside the same document, and no orphan slice files remain.
    """
    import yaml

    source = yaml.safe_load((PROTOCOL_ROOT / "contracts" / "openapi" / "openapi.yaml").read_text())
    declared: set[tuple[str, str]] = set()
    for kind in ("schemas", "responses", "parameters", "securitySchemes"):
        for name in source.get("components", {}).get(kind, {}) or {}:
            declared.add((kind, name))
    for ref in _collect_refs(source):
        parts = ref.split("/")
        assert len(parts) == 4 and parts[1] == "components", f"unsupported ref: {ref}"
        assert (parts[2], parts[3]) in declared, f"unresolved component ref: {ref}"

    # The generated bundle is a faithful JSON projection of the source.
    bundle = json.loads((PROTOCOL_ROOT / "generated" / "openapi" / "openapi.json").read_text())
    assert set(bundle["paths"]) == set(source["paths"])
    assert set(bundle["components"]["schemas"]) == set(source["components"]["schemas"])

    # No slice files remain: the merge replaced them, not supplemented them.
    remaining = sorted(p.name for p in (PROTOCOL_ROOT / "contracts" / "openapi").glob("*.yaml"))
    assert remaining == ["openapi.yaml"], f"unexpected slice files: {remaining}"


def _collect_refs(node: object) -> set[str]:
    refs: set[str] = set()
    if isinstance(node, dict):
        for key, value in node.items():
            if key == "$ref" and isinstance(value, str):
                refs.add(value)
            else:
                refs.update(_collect_refs(value))
    elif isinstance(node, list):
        for item in node:
            refs.update(_collect_refs(item))
    return refs


def test_manifest_lists_every_slice_and_event_schema() -> None:
    manifest = json.loads((PROTOCOL_ROOT / "generated" / "manifest.json").read_text())
    owners = {slice["owner"] for slice in manifest["slices"]}
    assert owners == {"X"}
    assert "TaskEventData" in manifest["typescript_event_schemas"]
    assert "RunEventData" in manifest["typescript_event_schemas"]
    assert "MessageEventData" in manifest["typescript_event_schemas"]


def test_detail_schemas_stay_field_synced_with_their_base_schemas() -> None:
    """Detail schemas flatten their base on purpose.

    The contract-wide additionalProperties: false rule (unknown fields are
    rejected) does not compose with allOf inheritance in JSON Schema
    semantics, so Agent/AgentDetail style pairs are flattened duplicates.
    This test turns field drift between such pairs into a CI failure.
    """
    pairs = [
        ("AgentDetail", "Agent", {"versions"}),
        ("TaskDetail", "Task", None),
        ("EnterpriseUser", "UserProfile", None),
    ]
    for detail, base, expected_extra in pairs:
        source = yaml.safe_load(
            (PROTOCOL_ROOT / "contracts" / "openapi" / "openapi.yaml").read_text()
        )
        schemas = source["components"]["schemas"]
        detail_props = schemas[detail]["properties"]
        base_props = schemas[base]["properties"]
        common = set(base_props) & set(detail_props)
        assert common == set(base_props), (
            f"{detail} is missing base fields {sorted(set(base_props) - common)}; "
            f"keep it a flattened superset of {base}"
        )
        for name in sorted(common):
            assert detail_props[name] == base_props[name], (
                f"{detail}.{name} drifted from {base}.{name} in openapi.yaml"
            )
        extra = set(detail_props) - set(base_props)
        if expected_extra is not None:
            assert extra == expected_extra, (
                f"{detail} extra fields {sorted(extra)} != {sorted(expected_extra)}"
            )


def test_run_event_data_covers_every_documented_transition() -> None:
    schema = json.loads(
        (PROTOCOL_ROOT / "generated" / "json-schema" / "RunEventType.schema.json").read_text()
    )
    event_types = set(schema["$defs"]["RunEventType"]["enum"])
    # docs/architecture/state-machines.md section 4.2 transition events.
    assert event_types == {
        "run.created",
        "run.leased",
        "run.started",
        "run.lease_requeued",
        "run.approval_requested",
        "run.resumed",
        "run.completed",
        "run.failed",
        "run.cancelled",
        "run.lost",
    }


def test_gateway_frame_types_cover_the_documented_protocol() -> None:
    schema = json.loads(
        (PROTOCOL_ROOT / "generated" / "json-schema" / "GatewayFrameType.schema.json").read_text()
    )
    frame_types = set(schema["$defs"]["GatewayFrameType"]["enum"])
    # docs/architecture/interface-contracts.md section 7.2 message table,
    # plus node.welcome (hello response) and command.ack (command receipt).
    assert frame_types == {
        "node.hello",
        "node.welcome",
        "node.heartbeat",
        "run.start_requested",
        "run.start_granted",
        "run.start_denied",
        "run.started",
        "run.event",
        "run.completed",
        "run.cancelled",
        "run.failed",
        "message.send",
        "run.lease",
        "run.cancel",
        "tool_approval.decision",
        "message.deliver",
        "command.ack",
    }


def test_b_contract_covers_the_agent_and_execution_surface() -> None:
    source = yaml.safe_load((PROTOCOL_ROOT / "contracts" / "openapi" / "openapi.yaml").read_text())
    paths = set(source["paths"])
    # docs/architecture/interface-contracts.md sections 3.2 and 3.5.
    assert {
        "/api/v1/agents",
        "/api/v1/agents/{agent_id}",
        "/api/v1/agents/{agent_id}/versions",
        "/api/v1/enterprises/{enterprise_id}/runtimes",
        "/api/v1/projects/{project_id}/agents",
        "/api/v1/projects/{project_id}/agents/{binding_id}",
        "/api/v1/projects/{project_id}/manager-agent",
        "/api/v1/projects/{project_id}/runs/{run_id}",
        "/api/v1/projects/{project_id}/runs/{run_id}/events",
        "/api/v1/projects/{project_id}/runs/{run_id}/cancel",
        "/api/v1/projects/{project_id}/tool-approvals/{approval_id}/decision",
    } <= paths
    # No public run creation: worker runs come from authorization approval
    # and scheduler runs from the manager role, both control-plane side.
    assert not any(path.endswith("/runs") for path in paths)

    schemas = set(source["components"]["schemas"])
    assert {
        "Agent",
        "AgentVersion",
        "Runtime",
        "ProjectAgentBinding",
        "Run",
        "RunEvent",
        "RunToolApproval",
        "A2AMessage",
        "GatewayFrame",
        "McpToolCall",
        "McpToolResult",
    } <= schemas
    # Shared A-owned components (Actor, ProjectMember, ...) live in the same
    # merged document now; uniqueness is structural (single YAML mapping).


def test_task_event_data_covers_every_documented_transition() -> None:
    schema = json.loads(
        (PROTOCOL_ROOT / "generated" / "json-schema" / "TaskEventType.schema.json").read_text()
    )
    event_types = set(schema["$defs"]["TaskEventType"]["enum"])
    # docs/architecture/state-machines.md section 1.2 transition events.
    assert event_types == {
        "task.offered",
        "task.accepted",
        "task.acceptance_declined",
        "task.offer_expired",
        "task.cancelled",
        "task.authorization_requested",
        "task.execution_authorized",
        "task.execution_rejected",
        "task.execution_authorization_expired",
        "task.started",
        "task.execution_revoked",
        "task.execution_failed",
        "task.submitted",
        "task.review_approved",
        "task.review_returned",
    }


def test_b_write_operations_require_idempotency_key() -> None:
    """interface-contracts.md: every POST/PATCH/PUT/DELETE carries Idempotency-Key.

    Scoped to the B-owned surface (agent/runtime/binding/run/approval
    tags); the A auth/session flows are exempt by the state/ticket
    one-time semantics documented alongside this rule.
    """
    source = yaml.safe_load((PROTOCOL_ROOT / "contracts" / "openapi" / "openapi.yaml").read_text())
    b_tags = {"agents", "runtimes", "project-agents", "runs", "tool-approvals"}
    write_methods = {"post", "patch", "put", "delete"}
    for path, path_item in source["paths"].items():
        if path.startswith("/api/v1/auth"):
            continue
        path_params = [
            param.get("$ref")
            for param in path_item.get("parameters", [])
            if isinstance(param, dict)
        ]
        for method, operation in path_item.items():
            if method not in write_methods:
                continue
            op_tags = set(operation.get("tags", []))
            if not op_tags & b_tags:
                continue
            op_params = [
                param.get("$ref")
                for param in operation.get("parameters", [])
                if isinstance(param, dict)
            ]
            assert "#/components/parameters/IdempotencyKey" in op_params + path_params, (
                f"openapi.yaml {method.upper()} {path} lacks IdempotencyKey"
            )


def test_b_state_resources_carry_state_version_and_commands_expect_version() -> None:
    """state-machines.md: state resources expose state_version; commands echo it."""
    source = yaml.safe_load((PROTOCOL_ROOT / "contracts" / "openapi" / "openapi.yaml").read_text())
    schemas = source["components"]["schemas"]
    for resource in ["Agent", "AgentDetail", "ProjectAgentBinding", "Run", "RunToolApproval"]:
        props = schemas[resource]["properties"]
        assert "state_version" in props, f"{resource} lacks state_version"
        assert props["state_version"]["type"] == "integer"
        assert "state_version" in schemas[resource]["required"]
    for command in ["AgentUpdate", "BindingUpdate", "RunCancel", "ToolApprovalDecision"]:
        props = schemas[command]["properties"]
        assert "expected_version" in props, f"{command} lacks expected_version"
        assert "expected_version" in schemas[command]["required"]

    # The one body-less DELETE carries expected_version as a query parameter.
    binding_path = source["paths"]["/api/v1/projects/{project_id}/agents/{binding_id}"]
    delete_params = binding_path["delete"]["parameters"]
    query_version = [
        param
        for param in delete_params
        if isinstance(param, dict) and param.get("name") == "expected_version"
    ]
    assert query_version and query_version[0]["in"] == "query"
    assert query_version[0]["required"] is True


def test_b_run_event_data_union_covers_every_stream_event_type() -> None:
    """RunEvent.data must be a typed payload per RunStreamEventType, not open."""
    source = yaml.safe_load((PROTOCOL_ROOT / "contracts" / "openapi" / "openapi.yaml").read_text())
    schemas = source["components"]["schemas"]
    event_types = set(schemas["RunStreamEventType"]["enum"])
    union = schemas["RunEventDataUnion"]["oneOf"]
    union_refs = {branch["$ref"].split("/")[-1] for branch in union}
    expected_payloads = {
        "status": "RunEventStatusData",
        "message": "RunEventMessageData",
        "tool.call": "RunEventToolCallData",
        "tool.result": "RunEventToolResultData",
        "approval.requested": "RunEventApprovalRequestedData",
        "artifact.uploaded": "RunEventArtifactUploadedData",
        "log": "RunEventLogData",
    }
    assert set(expected_payloads.values()) == union_refs
    assert set(expected_payloads) == event_types
    for payload_name in expected_payloads.values():
        assert schemas[payload_name]["additionalProperties"] is False

    # The persisted RunEvent and the gateway GatewayRunEvent share the union.
    for carrier in ["RunEvent", "GatewayRunEvent"]:
        assert schemas[carrier]["properties"]["data"]["$ref"].endswith("RunEventDataUnion")


def test_b_run_event_type_is_machine_bound_to_its_data_payload() -> None:
    """RunEvent.type alone must determine the accepted data shape."""
    schema = json.loads(
        (PROTOCOL_ROOT / "generated" / "json-schema" / "RunEvent.schema.json").read_text()
    )
    validator = Draft202012Validator(schema)
    envelope = {
        "run_id": "0193f60f-0600-7800-8000-000000000002",
        "seq": 1,
        "type": "status",
        "occurred_at": "2026-12-18T08:23:02Z",
    }
    payloads = {
        "status": {"status": "running"},
        "message": {"summary": "Reading the provider facade module."},
        "tool.call": {"tool": "shell", "call_id": "call-1", "argv_summary": "pnpm test"},
        "tool.result": {"call_id": "call-1", "summary": "tests passed", "exit_code": 0},
        "approval.requested": {"tool_call_id": "call-1", "tool": "shell"},
        "artifact.uploaded": {
            "name": "coverage.txt",
            "object_key": "runs/r1/artifacts/coverage.txt",
            "bytes": 118,
            "sha256": "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855",
        },
        "log": {"level": "info", "message": "workspace persisted"},
    }
    # A record with matching type and data validates.
    assert validator.is_valid({**envelope, "type": "status", "data": payloads["status"]})
    # Every type/payload mismatch from the cross product is rejected.
    for event_type, payload in payloads.items():
        for other_type in payloads:
            if event_type == other_type:
                continue
            value = {**envelope, "type": other_type, "data": payload}
            assert not validator.is_valid(value), (
                f"RunEvent type={other_type!r} wrongly accepted the {event_type!r} payload"
            )


def test_gateway_frame_type_is_machine_bound_to_its_payload() -> None:
    """GatewayFrame.type alone must determine the accepted payload shape.

    IND-05: the prose-only "payload schema is selected by type" rule is
    now enforced by per-type carriers, the same allOf pattern RunEvent
    uses for (type, data). A frame carrying one type's payload under
    another type must be machine-rejected.
    """
    schema = json.loads(
        (PROTOCOL_ROOT / "generated" / "json-schema" / "GatewayFrame.schema.json").read_text()
    )
    validator = Draft202012Validator(schema)
    run_id = "0193f60f-0600-7800-8000-000000000002"
    payloads: dict[str, dict] = {
        "node.hello": {
            "node_name": "Ada's MacBook Pro",
            "dsh_version": "0.3.0-rc.4",
            "os": "darwin",
            "architecture": "arm64",
            "capabilities": ["shell"],
            "max_concurrent_runs": 4,
            "active_run_ids": [run_id],
        },
        "run.started": {"run_id": run_id, "lease_id": "lease-1"},
        "run.completed": {
            "run_id": run_id,
            "lease_id": "lease-1",
            "summary": None,
            "artifact_refs": [],
        },
        "run.cancelled": {
            "run_id": run_id,
            "lease_id": "lease-1",
            "reason": "Owner stopped the run",
        },
        "run.failed": {
            "run_id": run_id,
            "lease_id": "lease-1",
            "failure_code": "dsh_run_failed",
            "recoverable": False,
        },
        "run.cancel": {"run_id": run_id, "reason_code": "owner_abort"},
        "command.ack": {"command_id": "cmd-1", "status": "ok", "error_code": None},
    }
    envelope = {"protocol_version": 1, "message_id": "frame-1"}

    def frame(frame_type: str, payload: dict) -> dict:
        return {
            **envelope,
            "type": frame_type,
            "command_id": None,
            "correlation_id": None,
            "payload": payload,
        }

    # Matching (type, payload) pairs validate.
    for frame_type, payload in payloads.items():
        assert validator.is_valid(frame(frame_type, payload)), (
            f"GatewayFrame type={frame_type!r} wrongly rejected its own payload"
        )
    # Every cross-type mismatch from the product is rejected.
    for frame_type, payload in payloads.items():
        for other_type in payloads:
            if frame_type == other_type:
                continue
            value = frame(other_type, payload)
            assert not validator.is_valid(value), (
                f"GatewayFrame type={other_type!r} wrongly accepted the {frame_type!r} payload"
            )


OPENAPI_SOURCE_FILES = [
    "openapi.yaml",
]


def test_all_of_branches_never_close_the_object() -> None:
    """interface-contracts.md: allOf branches constrain only their own fields.

    A closed branch (additionalProperties: false) applied to the full
    instance rejects every envelope field the branch did not declare —
    the failure mode hit twice in review (field inheritance, then the
    RunEvent carriers). This walks every allOf branch in the merged
    contract and fails on any branch that closes the object.
    """
    for source_file in OPENAPI_SOURCE_FILES:
        source = yaml.safe_load((PROTOCOL_ROOT / "contracts" / "openapi" / source_file).read_text())
        schemas = source["components"]["schemas"]
        for schema_name, definition in schemas.items():
            branches = definition.get("allOf")
            if not branches:
                continue
            for index, branch in enumerate(branches):
                if not isinstance(branch, dict):
                    continue
                assert branch.get("additionalProperties") is not False, (
                    f"{schema_name}.allOf[{index}] in {source_file} closes the "
                    "object: allOf branches are validated independently, so a "
                    "closed branch rejects every field it does not declare. "
                    "Constrain only the branch's own fields and let the "
                    "owning schema declare additionalProperties: false."
                )
                # A $ref branch resolves to another schema; that schema may
                # itself be closed, which has the same effect.
                ref = branch.get("$ref")
                if ref:
                    ref_name = ref.split("/")[-1]
                    ref_schema = schemas.get(ref_name)
                    if ref_schema is not None:
                        assert ref_schema.get("additionalProperties") is not False, (
                            f"{schema_name}.allOf[{index}] in {source_file} "
                            f"references closed schema {ref_name}: allOf "
                            "branches are validated independently, so the "
                            "closed branch rejects every field it does not "
                            "declare."
                        )
