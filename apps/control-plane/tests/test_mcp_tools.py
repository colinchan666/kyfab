"""B-07 MCP tool bridge tests: runToken scope matrix.

Role rules (interface-contracts.md section 8), the cross-project
argument refusal, the allowlist (unknown tools 404), and that user
tokens / node credentials never authenticate as run tokens.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from kyfab.api.app import create_app
from kyfab.core.config import Settings
from kyfab.modules.iam.service_credentials import ServiceCredentialService

ENTERPRISE_ID = str(uuid4())
PROJECT_ID = str(uuid4())
RUNTIME_ID = str(uuid4())
RUN_ID = str(uuid4())
AGENT_ID = str(uuid4())
BINDING_ID = str(uuid4())
NOW = datetime.now(UTC)


_SIGNING_JWK = (
    '{"kty": "EC", "crv": "P-256", "use": "sig", "alg": "ES256", "kid": "test-mcp",'
    ' "d": "nyQZYE5h3DImcrkd3Eqmq3yAFi9S8Qdj-nczdQ6Sr-Y",'
    ' "x": "xEWOWlkNHat5ajokkUOkgtl9uyxteEOR7vxWed4zs04",'
    ' "y": "d_IsYMw8jV5dwdyqOzUw2AM-PdNodGDuB3nttgF0aJA"}'
)
_VERIFICATION_JWKS = (
    '[{"kty": "EC", "crv": "P-256", "use": "sig", "alg": "ES256", "kid": "test-mcp",'
    ' "x": "xEWOWlkNHat5ajokkUOkgtl9uyxteEOR7vxWed4zs04",'
    ' "y": "d_IsYMw8jV5dwdyqOzUw2AM-PdNodGDuB3nttgF0aJA"}]'
)


def _settings() -> Settings:
    return Settings(
        environment="test",
        docs_enabled=False,
        credential_signing_jwk=_SIGNING_JWK,
        credential_verification_jwks=_VERIFICATION_JWKS,
        _env_file=None,
    )


def _issue_tokens(settings: Settings) -> dict[str, tuple[str, Any]]:
    """Issue manager/worker run tokens plus a node credential and junk."""

    service = ServiceCredentialService(settings)

    def run_token(role: str) -> tuple[str, Any]:
        issued = service.issue_run_token(
            enterprise_id=ENTERPRISE_ID,
            project_id=PROJECT_ID,
            runtime_id=RUNTIME_ID,
            run_id=RUN_ID,
            agent_id=AGENT_ID,
            project_agent_binding_id=BINDING_ID,
            role=role,
            scope={"allowed_tools": []},
            now=NOW,
        )
        return issued.token, issued.claims

    node = service.issue_node_credential(
        enterprise_id=ENTERPRISE_ID,
        runtime_id=RUNTIME_ID,
        owner_type="user",
        owner_id=str(uuid4()),
        now=NOW,
    )
    return {
        "manager": run_token("manager"),
        "worker": run_token("worker"),
        "node": (node.token, node.claims),
        "junk": ("definitely-not-a-token", None),
    }


@pytest.fixture
def client(monkeypatch: pytest.MonkeyPatch) -> Any:
    """An app with a mocked DB session (revocation check returns None)."""

    settings = _settings()
    tokens = _issue_tokens(settings)

    class FakeSession:
        get = AsyncMock(return_value=None)

    class FakeDatabase:
        def session_factory(self) -> Any:  # noqa: N802 — mirrors Database API
            return _session_ctx()

    from contextlib import asynccontextmanager

    @asynccontextmanager
    async def _session_ctx():  # type: ignore[misc]
        yield FakeSession()

    class FakeInfrastructure:
        database = FakeDatabase()

        async def aclose(self) -> None:
            return None

    monkeypatch.setattr(
        "kyfab.api.dependencies.get_db_session",
        lambda: _session_dep(),
    )

    async def _session_dep():  # type: ignore[misc]
        yield FakeSession()

    # The route binds Depends(get_db_session) at import time; patch the
    # mcp module's captured annotation through the dependency system by
    # rebuilding the app — simplest: patch create_infrastructure.
    monkeypatch.setattr(
        "kyfab.api.app.create_infrastructure",
        lambda _s: FakeInfrastructure(),
    )

    # The lifespan builds a health service over the (fake)
    # infrastructure; stub it so no real probe runs.
    class _NoProbe:
        async def check(self) -> dict[str, Any]:
            return {}

    monkeypatch.setattr(
        "kyfab.api.app.build_health_service",
        lambda _infra, _timeout: _NoProbe(),
    )
    app = create_app(settings)
    with TestClient(app) as client:
        client.tokens = tokens  # type: ignore[attr-defined]
        yield client


def _invoke(
    client: TestClient, token: str, tool: str, arguments: dict[str, Any] | None = None
) -> tuple[int, dict[str, Any]]:
    response = client.post(
        f"/api/v1/mcp/tools/{tool}",
        json={"arguments": arguments or {}},
        headers={"Authorization": f"Bearer {token}"},
    )
    return response.status_code, response.json()


def test_scheduler_tools_require_manager_role(client: TestClient) -> None:
    tokens = client.tokens  # type: ignore[attr-defined]
    manager_token = tokens["manager"][0]
    worker_token = tokens["worker"][0]

    for tool in ("project.agents.list", "tasks.list", "tasks.get", "tasks.create", "tasks.offer"):
        status, body = _invoke(client, manager_token, tool)
        assert status == 200, f"{tool} must accept a manager token: {body}"
        assert body["ok"] is True
        assert body["result"]["backend"] in ("agent-directory", "work-tasks")

        status, body = _invoke(client, worker_token, tool)
        assert status == 403, f"{tool} must refuse a worker token"


def test_worker_tools_require_worker_role(client: TestClient) -> None:
    tokens = client.tokens  # type: ignore[attr-defined]
    manager_token = tokens["manager"][0]
    worker_token = tokens["worker"][0]

    for tool in ("artifacts.upload", "knowledge.create_personal_draft"):
        status, body = _invoke(client, worker_token, tool, {"filename": "out.txt"})
        assert status == 200, f"{tool} must accept a worker token: {body}"

        status, _ = _invoke(client, manager_token, tool)
        assert status == 403, f"{tool} must refuse a manager token"


def test_both_role_tools_accept_manager_and_worker(client: TestClient) -> None:
    tokens = client.tokens  # type: ignore[attr-defined]
    for role in ("manager", "worker"):
        for tool in ("messages.send", "knowledge.search"):
            status, _body = _invoke(
                client,
                tokens[role][0],
                tool,
                {"query": "payment policy"} if tool == "knowledge.search" else {},
            )
            assert status == 200, f"{tool} must accept role {role}"


def test_cross_project_arguments_are_refused(client: TestClient) -> None:
    tokens = client.tokens  # type: ignore[attr-defined]
    manager_token = tokens["manager"][0]
    status, _ = _invoke(client, manager_token, "tasks.list", {"project_id": str(uuid4())})
    assert status == 403


def test_the_project_of_the_token_scopes_every_result(client: TestClient) -> None:
    tokens = client.tokens  # type: ignore[attr-defined]
    status, body = _invoke(client, tokens["manager"][0], "project.agents.list")
    assert status == 200
    assert body["result"]["project_id"] == PROJECT_ID
    assert body["result"]["run_id"] == RUN_ID
    assert body["result"]["agent_id"] == AGENT_ID
    assert body["result"]["scope_snapshot"] == {"allowed_tools": []}


def test_unknown_tools_are_not_in_the_allowlist(client: TestClient) -> None:
    tokens = client.tokens  # type: ignore[attr-defined]
    status, _ = _invoke(client, tokens["manager"][0], "tasks.review")
    assert status == 404


def test_node_credentials_and_junk_never_authenticate(client: TestClient) -> None:
    tokens = client.tokens  # type: ignore[attr-defined]
    for key in ("node", "junk"):
        status, _ = _invoke(client, tokens[key][0], "tasks.list")
        assert status == 401, f"{key} token must never authenticate as a run token"


def test_missing_authorization_is_unauthorized(client: TestClient) -> None:
    """No Authorization header: the required header yields 400 (FastAPI
    validation) — either way the call never reaches a tool."""

    response = client.post("/api/v1/mcp/tools/tasks.list", json={"arguments": {}})
    assert response.status_code in (400, 401, 403)
