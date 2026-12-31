import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

import mock_server
import pytest
from fastapi.testclient import TestClient
from jsonschema import Draft202012Validator
from mock_server import create_mock_app

PROTOCOL_ROOT = Path(__file__).resolve().parents[1]
SCHEMAS = PROTOCOL_ROOT / "generated" / "json-schema"
CLIENT_STATE = "desktop-client-state-0001"
ENTERPRISE_ID = "0193f60f-0600-73ba-8dba-25e5d557e71d"


def _schema(name: str) -> dict[str, Any]:
    return json.loads((SCHEMAS / f"{name}.schema.json").read_text(encoding="utf-8"))


def _assert_matches(name: str, value: Any) -> None:
    Draft202012Validator(_schema(name)).validate(value)


def _login(client: TestClient) -> dict[str, Any]:
    start = client.post(
        "/api/v1/auth/oidc/start",
        json={"enterprise_slug": "acme", "client_state": CLIENT_STATE},
    )
    assert start.status_code == 200, start.text
    _assert_matches("OIDCLoginStartResponse", start.json())

    authorize_url = urlsplit(start.json()["authorization_url"])
    authorized = client.get(
        f"{authorize_url.path}?{authorize_url.query}",
        follow_redirects=False,
    )
    assert authorized.status_code == 302
    callback = client.get(authorized.headers["location"], follow_redirects=False)
    assert callback.status_code == 302
    location = callback.headers["location"]
    assert location.startswith("kyfab://auth/callback?")
    deep_link = parse_qs(urlsplit(location).query)
    assert deep_link["client_state"] == [CLIENT_STATE]

    exchanged = client.post(
        "/api/v1/auth/session/exchange",
        json={"ticket": deep_link["ticket"][0]},
    )
    assert exchanged.status_code == 200, exchanged.text
    tokens = exchanged.json()
    _assert_matches("TokenResponse", tokens)
    return tokens


def test_mock_login_returns_contract_valid_session() -> None:
    with TestClient(create_mock_app()) as client:
        tokens = _login(client)
        response = client.get(
            "/api/v1/me",
            headers={"Authorization": f"Bearer {tokens['access_token']}"},
        )

    assert response.status_code == 200
    _assert_matches("MeResponse", response.json())
    assert response.json()["enterprise"]["slug"] == "acme"
    assert response.json()["teams"] == [
        {
            "id": "0193f60f-0600-7a57-a6d6-b93353d0694c",
            "name": "Core Platform",
            "slug": "core-platform",
            "role": "owner",
        }
    ]
    assert response.json()["projects"] == []


def test_mock_api_requires_bearer_authentication() -> None:
    with TestClient(create_mock_app()) as client:
        response = client.get("/api/v1/me")

    assert response.status_code == 401
    _assert_matches("ErrorEnvelope", response.json())
    assert response.json()["error"]["code"] == "unauthenticated"


def test_mock_teams_and_membership_are_stateful() -> None:
    with TestClient(create_mock_app()) as client:
        tokens = _login(client)
        headers = {"Authorization": f"Bearer {tokens['access_token']}", "Idempotency-Key": "m1"}

        teams = client.get(
            "/api/v1/enterprises/0193f60f-0600-73ba-8dba-25e5d557e71d/teams", headers=headers
        )
        assert teams.status_code == 200
        _assert_matches("TeamListResponse", teams.json())
        enterprise_id = teams.json()["items"][0]["enterprise_id"]

        created = client.post(
            f"/api/v1/enterprises/{enterprise_id}/teams",
            headers=headers,
            json={"name": "Test Team", "slug": "test-team"},
        )
        assert created.status_code == 201, created.text
        _assert_matches("Team", created.json())
        team_id = created.json()["id"]

        members = client.get(f"/api/v1/teams/{team_id}/members", headers=headers)
        assert members.status_code == 200
        _assert_matches("TeamMemberListResponse", members.json())

        added = client.post(
            f"/api/v1/teams/{team_id}/members",
            headers=headers,
            json={"user_id": "0193f60f-0600-782e-a20d-ac88d8caede3", "role": "member"},
        )
        assert added.status_code == 201, added.text
        _assert_matches("TeamMember", added.json())

        updated = client.patch(
            f"/api/v1/teams/{team_id}/members/{added.json()['user_id']}",
            headers=headers,
            json={"role": "admin"},
        )
        assert updated.status_code == 200
        assert updated.json()["role"] == "admin"
        _assert_matches("TeamMember", updated.json())

        audit = client.get(f"/api/v1/enterprises/{enterprise_id}/audit-events", headers=headers)
        assert audit.status_code == 200
        _assert_matches("AuditEventListResponse", audit.json())
        assert any(event["action"] == "team.created" for event in audit.json()["items"])

        removed = client.delete(
            f"/api/v1/teams/{team_id}/members/{added.json()['user_id']}",
            headers=headers,
        )
        assert removed.status_code == 204


def test_mock_refresh_rotation_and_logout_invalidate_tokens() -> None:
    with TestClient(create_mock_app()) as client:
        tokens = _login(client)
        access = tokens["access_token"]
        refresh = tokens["refresh_token"]

        rotated = client.post("/api/v1/auth/session/refresh", json={"refresh_token": refresh})
        assert rotated.status_code == 200
        new_tokens = rotated.json()
        _assert_matches("TokenResponse", new_tokens)
        assert new_tokens["access_token"] != access
        assert new_tokens["refresh_token"] != refresh

        old_access = client.get("/api/v1/me", headers={"Authorization": f"Bearer {access}"})
        assert old_access.status_code == 401
        old_refresh = client.post("/api/v1/auth/session/refresh", json={"refresh_token": refresh})
        assert old_refresh.status_code == 401

        me = client.get(
            "/api/v1/me",
            headers={"Authorization": f"Bearer {new_tokens['access_token']}"},
        )
        assert me.status_code == 200
        logout = client.post(
            "/api/v1/auth/logout",
            headers={"Authorization": f"Bearer {new_tokens['access_token']}"},
        )
        assert logout.status_code == 204
        after_logout = client.get(
            "/api/v1/me",
            headers={"Authorization": f"Bearer {new_tokens['access_token']}"},
        )
        assert after_logout.status_code == 401


def test_mock_login_state_and_ticket_are_single_use() -> None:
    with TestClient(create_mock_app()) as client:
        start = client.post(
            "/api/v1/auth/oidc/start",
            json={"enterprise_slug": "acme", "client_state": CLIENT_STATE},
        )
        authorize_url = urlsplit(start.json()["authorization_url"])
        authorized = client.get(
            f"{authorize_url.path}?{authorize_url.query}",
            follow_redirects=False,
        )
        callback_path = authorized.headers["location"]
        first = client.get(callback_path, follow_redirects=False)
        assert first.status_code == 302
        second = client.get(callback_path, follow_redirects=False)
        assert second.status_code == 400

        ticket = parse_qs(urlsplit(first.headers["location"]).query)["ticket"][0]
        exchange = client.post("/api/v1/auth/session/exchange", json={"ticket": ticket})
        assert exchange.status_code == 200
        reused = client.post("/api/v1/auth/session/exchange", json={"ticket": ticket})
        assert reused.status_code == 400


def test_mock_oidc_start_returns_a_future_expiry() -> None:
    with TestClient(create_mock_app()) as client:
        start = client.post(
            "/api/v1/auth/oidc/start",
            json={"enterprise_slug": "acme", "client_state": CLIENT_STATE},
        )

    assert start.status_code == 200
    expires_at = datetime.fromisoformat(start.json()["expires_at"])
    assert expires_at > datetime.now(UTC)


def test_mock_oidc_transaction_expiry_is_enforced(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with TestClient(create_mock_app()) as client:
        start = client.post(
            "/api/v1/auth/oidc/start",
            json={"enterprise_slug": "acme", "client_state": CLIENT_STATE},
        )
        authorize_url = urlsplit(start.json()["authorization_url"])
        future = datetime.now(UTC) + timedelta(seconds=601)
        monkeypatch.setattr(mock_server, "_utcnow", lambda: future)
        authorized = client.get(
            f"{authorize_url.path}?{authorize_url.query}",
            follow_redirects=False,
        )

    assert authorized.status_code == 400
    assert authorized.json()["error"]["code"] == "invalid_login_state"


def test_mock_write_requires_idempotency_key() -> None:
    with TestClient(create_mock_app()) as client:
        tokens = _login(client)
        response = client.post(
            f"/api/v1/enterprises/{ENTERPRISE_ID}/teams",
            headers={"Authorization": f"Bearer {tokens['access_token']}"},
            json={"name": "Missing key", "slug": "missing-key"},
        )

    assert response.status_code == 400
    assert response.json()["error"]["code"] == "validation_failed"


def test_mock_idempotency_key_replays_and_rejects_a_different_body() -> None:
    payload = {"name": "Idempotent Team", "slug": "idempotent-team"}
    other_payload = {"name": "Different Team", "slug": "different-team"}
    with TestClient(create_mock_app()) as client:
        tokens = _login(client)
        headers = {
            "Authorization": f"Bearer {tokens['access_token']}",
            "Idempotency-Key": "idempotent-team-create-1",
        }
        first = client.post(
            f"/api/v1/enterprises/{ENTERPRISE_ID}/teams",
            headers=headers,
            json=payload,
        )
        replay = client.post(
            f"/api/v1/enterprises/{ENTERPRISE_ID}/teams",
            headers=headers,
            json=payload,
        )
        conflict = client.post(
            f"/api/v1/enterprises/{ENTERPRISE_ID}/teams",
            headers=headers,
            json=other_payload,
        )

    assert first.status_code == 201
    assert replay.status_code == 201
    assert replay.json() == first.json()
    assert conflict.status_code == 409
    assert conflict.json()["error"]["code"] == "idempotency_conflict"


def test_mock_enterprise_users_team_update_and_permission_query() -> None:
    with TestClient(create_mock_app()) as client:
        tokens = _login(client)
        auth = {"Authorization": f"Bearer {tokens['access_token']}"}

        users = client.get(
            f"/api/v1/enterprises/{ENTERPRISE_ID}/users",
            headers=auth,
        )
        assert users.status_code == 200, users.text
        _assert_matches("EnterpriseUserListResponse", users.json())
        ada = next(user for user in users.json()["items"] if user["email"] == "ada@acme.example")
        grace = next(
            user for user in users.json()["items"] if user["email"] == "grace@acme.example"
        )
        assert ada["enterprise_role"] == "member"
        assert grace["enterprise_role"] == "owner"

        denied = client.post(
            "/api/v1/authz/query",
            headers=auth,
            json={
                "action": "enterprise.manage",
                "resource": {"type": "enterprise", "id": ENTERPRISE_ID},
            },
        )
        assert denied.status_code == 200, denied.text
        assert denied.json()["allowed"] is False
        _assert_matches("PermissionDecision", denied.json())

        update_headers = {**auth, "Idempotency-Key": "mock-user-role-update"}
        updated = client.patch(
            f"/api/v1/enterprises/{ENTERPRISE_ID}/users/{ada['id']}",
            headers=update_headers,
            json={"enterprise_role": "admin"},
        )
        assert updated.status_code == 200, updated.text
        assert updated.json()["enterprise_role"] == "admin"
        _assert_matches("EnterpriseUser", updated.json())
        replay = client.patch(
            f"/api/v1/enterprises/{ENTERPRISE_ID}/users/{ada['id']}",
            headers=update_headers,
            json={"enterprise_role": "admin"},
        )
        assert replay.status_code == 200
        assert replay.json() == updated.json()

        allowed = client.post(
            "/api/v1/authz/query",
            headers=auth,
            json={
                "action": "enterprise.manage",
                "resource": {"type": "enterprise", "id": ENTERPRISE_ID},
            },
        )
        assert allowed.status_code == 200
        assert allowed.json()["allowed"] is True
        assert allowed.json()["reason"] == "enterprise_role"
        assert allowed.json()["role"] == "admin"
        _assert_matches("PermissionDecision", allowed.json())

        teams = client.get(f"/api/v1/enterprises/{ENTERPRISE_ID}/teams", headers=auth)
        team_id = teams.json()["items"][0]["id"]
        team_allowed = client.post(
            "/api/v1/authz/query",
            headers=auth,
            json={
                "action": "team.member.manage",
                "resource": {"type": "team", "id": team_id},
            },
        )
        assert team_allowed.status_code == 200
        assert team_allowed.json()["allowed"] is True
        assert team_allowed.json()["reason"] == "team_role"
        assert team_allowed.json()["role"] == "owner"
        _assert_matches("PermissionDecision", team_allowed.json())

        team_headers = {**auth, "Idempotency-Key": "mock-team-update"}
        team_update = client.patch(
            f"/api/v1/teams/{team_id}",
            headers=team_headers,
            json={"name": "Platform Updated", "status": "archived"},
        )
        assert team_update.status_code == 200, team_update.text
        assert team_update.json()["name"] == "Platform Updated"
        assert team_update.json()["status"] == "archived"
        _assert_matches("Team", team_update.json())
        replayed_team = client.patch(
            f"/api/v1/teams/{team_id}",
            headers=team_headers,
            json={"name": "Platform Updated", "status": "archived"},
        )
        assert replayed_team.status_code == 200
        assert replayed_team.json() == team_update.json()

        last_owner = client.patch(
            f"/api/v1/enterprises/{ENTERPRISE_ID}/users/{grace['id']}",
            headers={**auth, "Idempotency-Key": "mock-last-owner-change"},
            json={"enterprise_role": "member"},
        )
        assert last_owner.status_code == 409
        assert last_owner.json()["error"]["code"] == "state_conflict"

        audit = client.get(
            f"/api/v1/enterprises/{ENTERPRISE_ID}/audit-events",
            headers=auth,
        )
        actions = {event["action"] for event in audit.json()["items"]}
        assert {"enterprise.user_updated", "team.updated"} <= actions


def test_mock_credentials_quota_policies_and_inbox() -> None:
    ada_id = "0193f60f-0600-782e-a20d-ac88d8caede3"
    team_id = "0193f60f-0600-7a57-a6d6-b93353d0694c"
    with TestClient(create_mock_app()) as client:
        tokens = _login(client)
        auth = {"Authorization": f"Bearer {tokens['access_token']}"}

        token_headers = {**auth, "Idempotency-Key": "mock-runtime-registration-token"}
        registration = client.post(
            f"/api/v1/enterprises/{ENTERPRISE_ID}/runtime-registration-tokens",
            headers=token_headers,
            json={"owner_type": "user", "owner_id": ada_id},
        )
        assert registration.status_code == 201, registration.text
        _assert_matches("RuntimeRegistrationToken", registration.json())
        assert registration.json()["owner_id"] == ada_id
        replay = client.post(
            f"/api/v1/enterprises/{ENTERPRISE_ID}/runtime-registration-tokens",
            headers=token_headers,
            json={"owner_type": "user", "owner_id": ada_id},
        )
        assert replay.status_code == 201
        assert replay.json() == registration.json()
        team_token = client.post(
            f"/api/v1/enterprises/{ENTERPRISE_ID}/runtime-registration-tokens",
            headers={**auth, "Idempotency-Key": "mock-team-runtime-registration-token"},
            json={"owner_type": "team", "owner_id": team_id},
        )
        assert team_token.status_code == 201, team_token.text
        _assert_matches("RuntimeRegistrationToken", team_token.json())

        policies = client.get(f"/api/v1/enterprises/{ENTERPRISE_ID}/quota-policies", headers=auth)
        assert policies.status_code == 200, policies.text
        _assert_matches("QuotaPolicyListResponse", policies.json())
        assert any(
            policy["scope_type"] == "team" and policy["key"] == "project.worker_agents"
            for policy in policies.json()["items"]
        )
        filtered = client.get(
            f"/api/v1/enterprises/{ENTERPRISE_ID}/quota-policies",
            headers=auth,
            params={"scope_type": "team", "scope_id": team_id, "key": "project.worker_agents"},
        )
        assert filtered.status_code == 200
        assert len(filtered.json()["items"]) == 1

        policy_headers = {**auth, "Idempotency-Key": "mock-quota-policy-update"}
        policy_payload = {"scope_type": "team", "scope_id": team_id, "value": 12}
        quota = client.put(
            f"/api/v1/enterprises/{ENTERPRISE_ID}/quota-policies/project.worker_agents",
            headers=policy_headers,
            json=policy_payload,
        )
        assert quota.status_code == 200, quota.text
        _assert_matches("QuotaPolicy", quota.json())
        assert quota.json()["value"] == 12
        quota_replay = client.put(
            f"/api/v1/enterprises/{ENTERPRISE_ID}/quota-policies/project.worker_agents",
            headers=policy_headers,
            json=policy_payload,
        )
        assert quota_replay.status_code == 200
        assert quota_replay.json() == quota.json()
        quota_conflict = client.put(
            f"/api/v1/enterprises/{ENTERPRISE_ID}/quota-policies/project.worker_agents",
            headers=policy_headers,
            json={**policy_payload, "value": 13},
        )
        assert quota_conflict.status_code == 409
        assert quota_conflict.json()["error"]["code"] == "idempotency_conflict"

        inbox = client.get("/api/v1/me/inbox", headers=auth)
        assert inbox.status_code == 200, inbox.text
        _assert_matches("NotificationListResponse", inbox.json())
        assert inbox.json()["unread_count"] == 1
        notification = inbox.json()["items"][0]
        assert notification["read_at"] is None

        read_headers = {**auth, "Idempotency-Key": "mock-read-notification"}
        read = client.post(f"/api/v1/me/inbox/{notification['id']}/read", headers=read_headers)
        assert read.status_code == 200, read.text
        assert read.json()["read_at"] is not None
        _assert_matches("Notification", read.json())
        read_replay = client.post(
            f"/api/v1/me/inbox/{notification['id']}/read", headers=read_headers
        )
        assert read_replay.status_code == 200
        assert read_replay.json() == read.json()

        after_read = client.get("/api/v1/me/inbox", headers=auth)
        assert after_read.status_code == 200
        assert after_read.json()["unread_count"] == 0
        unread_only = client.get("/api/v1/me/inbox", headers=auth, params={"unread_only": "true"})
        assert unread_only.status_code == 200
        assert unread_only.json()["items"] == []
        _assert_matches("NotificationListResponse", unread_only.json())
        missing = client.post(
            "/api/v1/me/inbox/00000000-0000-4000-8000-000000000000/read",
            headers={**auth, "Idempotency-Key": "mock-read-missing-notification"},
        )
        assert missing.status_code == 404


# --- C-16 work and knowledge slice -------------------------------------------

TEAM_ID = "0193f60f-0600-7a57-a6d6-b93353d0694c"
PROJECT_ID = "0193f60f-0600-7100-8000-000000000001"
SEEDED_TASK_ID = "0193f60f-0600-7400-8000-000000000001"
OPEN_TASK_ID = "0193f60f-0600-7400-8000-000000000002"
WORKER_AGENT_ID = "0193f60f-0600-7200-8000-000000000003"
USER_ID = "0193f60f-0600-782e-a20d-ac88d8caede3"
GRACE_ID = "4de1a874-d23b-4a7a-af04-2d5154fe7a52"
TEAM_SPACE_ID = "0193f60f-0600-7a00-8000-000000000001"


def _auth(tokens: dict[str, Any], key: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {tokens['access_token']}", "Idempotency-Key": key}


def _create_task(client: TestClient, headers: dict[str, str], title: str) -> str:
    created = client.post(
        f"/api/v1/projects/{PROJECT_ID}/tasks",
        headers=headers,
        json={"title": title},
    )
    assert created.status_code == 201, created.text
    return created.json()["id"]


def test_mock_project_settings_validate_create_and_merge_patch() -> None:
    with TestClient(create_mock_app()) as client:
        tokens = _login(client)
        url = f"/api/v1/projects/{PROJECT_ID}"
        headers = _auth(tokens, "settings-key")
        before = client.get(url, headers=headers).json()
        for bad in (
            None,
            {"offer_ttl_seconds": True},
            {"offer_ttl_seconds": 0},
            {"execution_authorization_ttl_seconds": "1"},
            {"tool_approval_ttl_seconds": 2_592_001},
            {"execution_authorization_ttl_seconds": None},
            {"max_active_worker_runs": False},
            {"auto_accept_allowed": 1},
            {"unexpected": 1},
        ):
            created = client.post(
                f"/api/v1/teams/{TEAM_ID}/projects",
                headers=headers,
                json={
                    "name": "Bad",
                    "manager_agent_id": WORKER_AGENT_ID,
                    "manager_agent_version_id": WORKER_AGENT_ID,
                    "settings": bad,
                },
            )
            updated = client.patch(
                url,
                headers=headers,
                json={"expected_version": before["state_version"], "settings": bad},
            )
            for response in (created, updated):
                assert response.status_code == 400, response.text
                assert response.json()["error"]["code"] == "validation_failed"
        for patch in (
            {},
            {"expected_version": before["state_version"]},
            {"expected_version": before["state_version"], "name": None},
            {"expected_version": before["state_version"], "status": None},
        ):
            assert client.patch(url, headers=headers, json=patch).status_code == 400
        assert client.get(url, headers=headers).json() == before
        body = {
            "expected_version": before["state_version"],
            "settings": {"offer_ttl_seconds": 1, "tool_approval_ttl_seconds": 2_592_000},
        }
        result = client.patch(url, headers=headers, json=body)
        assert result.status_code == 200
        assert result.json()["settings"] == {**before["settings"], **body["settings"]}
        assert client.patch(url, headers=headers, json=body).json() == result.json()
        conflict = client.patch(url, headers=headers, json={**body, "description": None})
        assert conflict.status_code == 409
        assert conflict.json()["error"]["code"] == "idempotency_conflict"
        cleared = client.patch(
            url,
            headers=_auth(tokens, "clear"),
            json={
                "expected_version": result.json()["state_version"],
                "description": None,
            },
        )
        assert cleared.json()["description"] is None
        assert cleared.json()["settings"] == result.json()["settings"]


def test_mock_c_project_and_membership_are_stateful() -> None:
    with TestClient(create_mock_app()) as client:
        tokens = _login(client)
        headers = _auth(tokens, "c-project-1")

        project = client.get(f"/api/v1/projects/{PROJECT_ID}", headers=headers)
        assert project.status_code == 200, project.text
        _assert_matches("Project", project.json())
        assert project.json()["name"] == "Payment Platform"

        created = client.post(
            f"/api/v1/teams/{TEAM_ID}/projects",
            headers=headers,
            json={
                "name": "Billing Rewrite",
                "manager_agent_id": "0193f60f-0600-7200-8000-000000000001",
                "manager_agent_version_id": "0193f60f-0600-7200-8000-000000000002",
            },
        )
        assert created.status_code == 201, created.text
        _assert_matches("ProjectCreateResponse", created.json())
        assert created.json()["membership"]["role"] == "owner"
        new_project_id = created.json()["project"]["id"]

        members = client.get(f"/api/v1/projects/{PROJECT_ID}/members", headers=headers)
        assert members.status_code == 200
        _assert_matches("ProjectMemberListResponse", members.json())
        roles = {item["user_id"]: item["role"] for item in members.json()["items"]}
        assert roles == {USER_ID: "owner", GRACE_ID: "member"}

        # Last owner/admin protection.
        demote = client.patch(
            f"/api/v1/projects/{PROJECT_ID}/members/{USER_ID}",
            headers=_auth(tokens, "c-project-2"),
            json={"role": "member"},
        )
        assert demote.status_code == 409
        assert demote.json()["error"]["code"] == "state_conflict"

        removed = client.delete(
            f"/api/v1/projects/{PROJECT_ID}/members/{GRACE_ID}",
            headers=_auth(tokens, "c-project-3"),
        )
        assert removed.status_code == 204
        readded = client.post(
            f"/api/v1/projects/{PROJECT_ID}/members",
            headers=_auth(tokens, "c-project-4"),
            json={"user_id": GRACE_ID, "role": "member"},
        )
        assert readded.status_code == 201, readded.text
        _assert_matches("ProjectMember", readded.json())

        audit = client.get(f"/api/v1/projects/{PROJECT_ID}/audit-events", headers=headers)
        assert audit.status_code == 200
        assert audit.json()["items"] == []

        missing = client.get(
            "/api/v1/projects/00000000-0000-4000-8000-000000000000", headers=headers
        )
        assert missing.status_code == 404

        new_project = client.get(f"/api/v1/projects/{new_project_id}", headers=headers)
        assert new_project.status_code == 200
        assert new_project.json()["name"] == "Billing Rewrite"
        assert new_project.json()["state_version"] == 1

        renamed = client.patch(
            f"/api/v1/projects/{new_project_id}",
            headers=_auth(tokens, "c-project-rename"),
            json={"name": "Billing Rewrite v2", "expected_version": 1},
        )
        assert renamed.status_code == 200
        assert renamed.json()["state_version"] == 2
        stale = client.patch(
            f"/api/v1/projects/{new_project_id}",
            headers=_auth(tokens, "c-project-stale"),
            json={"name": "Stale", "expected_version": 1},
        )
        assert stale.status_code == 409
        assert stale.json()["error"]["code"] == "state_conflict"

        # Schema and mock both reject expected_version-only updates.
        assert not Draft202012Validator(_schema("ProjectUpdate")).is_valid({"expected_version": 1})
        only_version = client.patch(
            f"/api/v1/projects/{new_project_id}",
            headers=_auth(tokens, "c-project-only-ver"),
            json={"expected_version": 2},
        )
        assert only_version.status_code == 400

        # Same-value edit does not bump state_version.
        same = client.patch(
            f"/api/v1/projects/{new_project_id}",
            headers=_auth(tokens, "c-project-same"),
            json={"name": "Billing Rewrite v2", "expected_version": 2},
        )
        assert same.status_code == 200
        assert same.json()["state_version"] == 2

        # Explicit null clears description; settings={} is a valid value.
        set_desc = client.patch(
            f"/api/v1/projects/{new_project_id}",
            headers=_auth(tokens, "c-project-set-desc"),
            json={"description": "Temp notes", "expected_version": 2},
        )
        assert set_desc.status_code == 200
        clear_desc = client.patch(
            f"/api/v1/projects/{new_project_id}",
            headers=_auth(tokens, "c-project-clear-desc"),
            json={"description": None, "expected_version": 3},
        )
        assert clear_desc.status_code == 200
        assert clear_desc.json()["description"] is None
        assert clear_desc.json()["state_version"] == 4

        # Empty settings on a project whose settings are already {} is a no-op.
        empty_settings = client.patch(
            f"/api/v1/projects/{new_project_id}",
            headers=_auth(tokens, "c-project-empty-settings"),
            json={"settings": {}, "expected_version": 4},
        )
        assert empty_settings.status_code == 200
        assert empty_settings.json()["state_version"] == 4

        changed_settings = client.patch(
            f"/api/v1/projects/{new_project_id}",
            headers=_auth(tokens, "c-project-changed-settings"),
            json={"settings": {"offer_ttl_seconds": 1800}, "expected_version": 4},
        )
        assert changed_settings.status_code == 200
        assert changed_settings.json()["state_version"] == 5

        # Archiving is irreversible and locks settings and member writes.
        archived = client.patch(
            f"/api/v1/projects/{new_project_id}",
            headers=_auth(tokens, "c-project-archive"),
            json={"status": "archived", "expected_version": 5},
        )
        assert archived.status_code == 200
        assert archived.json()["state_version"] == 6

        reactivate = client.patch(
            f"/api/v1/projects/{new_project_id}",
            headers=_auth(tokens, "c-project-reactivate"),
            json={"status": "active", "expected_version": 6},
        )
        assert reactivate.status_code == 409
        assert reactivate.json()["error"]["code"] == "state_conflict"

        archived_settings = client.patch(
            f"/api/v1/projects/{new_project_id}",
            headers=_auth(tokens, "c-project-arch-settings"),
            json={"settings": {"offer_ttl_seconds": 60}, "expected_version": 6},
        )
        assert archived_settings.status_code == 409

        member_writes = [
            client.post(
                f"/api/v1/projects/{new_project_id}/members",
                headers=_auth(tokens, "c-project-arch-add"),
                json={"user_id": GRACE_ID, "role": "member"},
            ),
            client.patch(
                f"/api/v1/projects/{new_project_id}/members/{USER_ID}",
                headers=_auth(tokens, "c-project-arch-patch"),
                json={"role": "admin"},
            ),
            client.delete(
                f"/api/v1/projects/{new_project_id}/members/{USER_ID}",
                headers=_auth(tokens, "c-project-arch-del"),
            ),
        ]
        assert [response.status_code for response in member_writes] == [409, 409, 409]


def test_mock_c_task_human_lifecycle_reaches_done() -> None:
    with TestClient(create_mock_app()) as client:
        tokens = _login(client)
        task_id = _create_task(client, _auth(tokens, "c-task-1"), "Write migration guide")

        offered = client.post(
            f"/api/v1/projects/{PROJECT_ID}/tasks/{task_id}/offers",
            headers=_auth(tokens, "c-task-2"),
            json={"expected_version": 1, "assignee_type": "user", "assignee_id": USER_ID},
        )
        assert offered.status_code == 200, offered.text
        _assert_matches("Task", offered.json())
        assert offered.json()["status"] == "offered"

        accepted = client.post(
            f"/api/v1/projects/{PROJECT_ID}/tasks/{task_id}/accept",
            headers=_auth(tokens, "c-task-3"),
            json={"expected_version": 2},
        )
        assert accepted.status_code == 200, accepted.text
        assert accepted.json()["status"] == "accepted"

        started = client.post(
            f"/api/v1/projects/{PROJECT_ID}/tasks/{task_id}/start",
            headers=_auth(tokens, "c-task-4"),
            json={"expected_version": 3},
        )
        assert started.status_code == 200, started.text
        assert started.json()["status"] == "in_progress"

        submitted = client.post(
            f"/api/v1/projects/{PROJECT_ID}/tasks/{task_id}/submit",
            headers=_auth(tokens, "c-task-5"),
            json={"expected_version": 4, "summary": "Guide drafted"},
        )
        assert submitted.status_code == 200, submitted.text
        assert submitted.json()["status"] == "in_review"

        reviewed = client.post(
            f"/api/v1/projects/{PROJECT_ID}/tasks/{task_id}/review",
            headers=_auth(tokens, "c-task-6"),
            json={"expected_version": 5, "decision": "approve"},
        )
        assert reviewed.status_code == 200, reviewed.text
        assert reviewed.json()["status"] == "done"
        assert reviewed.json()["state_version"] == 6

        events = client.app.state.mock_state.domain_events
        task_events = [event for event in events if event["subject"]["id"] == task_id]
        assert [event["type"] for event in task_events] == [
            "task.offered",
            "task.accepted",
            "task.started",
            "task.submitted",
            "task.review_approved",
        ]
        for event in task_events:
            _assert_matches("DomainEventEnvelope", event)
            _assert_matches("TaskEventData", event["data"])
        submitted_event = next(event for event in task_events if event["type"] == "task.submitted")
        assert submitted_event["data"]["summary"] == "Guide drafted"
        assert "reason" not in submitted_event["data"]


@pytest.mark.parametrize("decision", ["approve", "reject"])
def test_authorization_deadline_is_fixed_and_exclusive(monkeypatch, decision: str) -> None:
    with TestClient(create_mock_app()) as client:
        tokens = _login(client)
        now = datetime.now(UTC)
        monkeypatch.setattr(mock_server, "_utcnow", lambda: now)
        project = f"/api/v1/projects/{PROJECT_ID}"
        task = f"{project}/tasks/{OPEN_TASK_ID}"
        ttl = {"execution_authorization_ttl_seconds": 2}
        updated_project = client.patch(
            project,
            headers=_auth(tokens, "ttl"),
            json={"expected_version": 1, "settings": ttl},
        )
        assert updated_project.status_code == 200, updated_project.text
        project_version = updated_project.json()["state_version"]
        offer = client.post(
            f"{task}/offers",
            headers=_auth(tokens, "offer"),
            json={"expected_version": 1, "assignee_type": "agent", "assignee_id": WORKER_AGENT_ID},
        )
        assert offer.status_code == 200
        accepted = client.post(
            f"{task}/accept", headers=_auth(tokens, "accept"), json={"expected_version": 2}
        )
        assert accepted.status_code == 200
        pending = client.get(task, headers=_auth(tokens, "detail")).json()
        auth = pending["current_authorization"]
        assert datetime.fromisoformat(auth["expires_at"]) == now + timedelta(seconds=2)
        changed = client.patch(
            project,
            headers=_auth(tokens, "longer"),
            json={
                "expected_version": project_version,
                "settings": {"execution_authorization_ttl_seconds": 86400},
            },
        )
        assert changed.status_code == 200
        now += timedelta(seconds=2)
        response = client.post(
            f"{project}/execution-authorizations/{auth['id']}/decision",
            headers=_auth(tokens, "decide"),
            json={"expected_version": pending["state_version"], "decision": decision},
        )
        assert response.status_code == 409, response.text
        assert response.json()["error"]["code"] == "state_conflict"
        assert client.get(task, headers=_auth(tokens, "detail")).json() == pending


def test_mock_c_task_agent_authorization_lifecycle() -> None:
    with TestClient(create_mock_app()) as client:
        tokens = _login(client)
        read_headers = {"Authorization": f"Bearer {tokens['access_token']}"}

        offered = client.post(
            f"/api/v1/projects/{PROJECT_ID}/tasks/{OPEN_TASK_ID}/offers",
            headers=_auth(tokens, "c-authz-1"),
            json={
                "expected_version": 1,
                "assignee_type": "agent",
                "assignee_id": WORKER_AGENT_ID,
            },
        )
        assert offered.status_code == 200, offered.text
        assert offered.json()["status"] == "offered"

        accepted = client.post(
            f"/api/v1/projects/{PROJECT_ID}/tasks/{OPEN_TASK_ID}/accept",
            headers=_auth(tokens, "c-authz-2"),
            json={"expected_version": 2},
        )
        assert accepted.status_code == 200, accepted.text
        assert accepted.json()["status"] == "pending_authorization"

        authorizations = client.get(
            f"/api/v1/projects/{PROJECT_ID}/tasks/{OPEN_TASK_ID}/execution-authorizations",
            headers=read_headers,
        )
        assert authorizations.status_code == 200
        _assert_matches("TaskExecutionAuthorizationListResponse", authorizations.json())
        pending = authorizations.json()["items"][-1]
        assert pending["status"] == "pending"
        assert pending["worker_agent_id"] == WORKER_AGENT_ID

        approved = client.post(
            f"/api/v1/projects/{PROJECT_ID}/execution-authorizations/{pending['id']}/decision",
            headers=_auth(tokens, "c-authz-3"),
            json={
                "expected_version": 4,
                "decision": "approve",
                "scope": {"repositories": ["acme/payment-facade"]},
                "budget": {"max_cost_units": 300},
            },
        )
        assert approved.status_code == 200, approved.text
        assert approved.json()["status"] == "authorized"

        detail = client.get(
            f"/api/v1/projects/{PROJECT_ID}/tasks/{OPEN_TASK_ID}",
            headers=read_headers,
        )
        _assert_matches("TaskDetail", detail.json())
        assert detail.json()["current_authorization"]["status"] == "approved"
        assert detail.json()["current_authorization"]["expires_at"] == pending["expires_at"]
        assert datetime.fromisoformat(pending["expires_at"]) - datetime.fromisoformat(
            pending["created_at"]
        ) == timedelta(days=1)
        assert detail.json()["current_authorization"]["scope"] == {
            "repositories": ["acme/payment-facade"]
        }

        # The mock stops the Agent path at authorized; Run start is B-owned
        # and the human start command is not applicable from authorized.
        started = client.post(
            f"/api/v1/projects/{PROJECT_ID}/tasks/{OPEN_TASK_ID}/start",
            headers=_auth(tokens, "c-authz-4"),
            json={"expected_version": 5},
        )
        assert started.status_code == 409
        assert started.json()["error"]["code"] == "state_conflict"


def test_mock_c_task_authorization_rejection_returns_to_open() -> None:
    with TestClient(create_mock_app()) as client:
        tokens = _login(client)
        read_headers = {"Authorization": f"Bearer {tokens['access_token']}"}

        client.post(
            f"/api/v1/projects/{PROJECT_ID}/tasks/{OPEN_TASK_ID}/offers",
            headers=_auth(tokens, "c-rej-1"),
            json={
                "expected_version": 1,
                "assignee_type": "agent",
                "assignee_id": WORKER_AGENT_ID,
            },
        )
        client.post(
            f"/api/v1/projects/{PROJECT_ID}/tasks/{OPEN_TASK_ID}/accept",
            headers=_auth(tokens, "c-rej-2"),
            json={"expected_version": 2},
        )
        authorizations = client.get(
            f"/api/v1/projects/{PROJECT_ID}/tasks/{OPEN_TASK_ID}/execution-authorizations",
            headers=read_headers,
        )
        pending = authorizations.json()["items"][-1]

        rejected = client.post(
            f"/api/v1/projects/{PROJECT_ID}/execution-authorizations/{pending['id']}/decision",
            headers=_auth(tokens, "c-rej-3"),
            json={"expected_version": 4, "decision": "reject"},
        )
        assert rejected.status_code == 200, rejected.text
        assert rejected.json()["status"] == "open"
        assert rejected.json()["assignee_id"] is None

        acceptances = client.get(
            f"/api/v1/projects/{PROJECT_ID}/tasks/{OPEN_TASK_ID}/acceptances",
            headers=read_headers,
        )
        _assert_matches("TaskAcceptanceListResponse", acceptances.json())
        statuses = [item["status"] for item in acceptances.json()["items"]]
        assert "superseded" in statuses


def test_mock_c_task_cancel_revokes_pending_authorization() -> None:
    with TestClient(create_mock_app()) as client:
        tokens = _login(client)
        read_headers = {"Authorization": f"Bearer {tokens['access_token']}"}

        client.post(
            f"/api/v1/projects/{PROJECT_ID}/tasks/{OPEN_TASK_ID}/offers",
            headers=_auth(tokens, "c-cancel-1"),
            json={
                "expected_version": 1,
                "assignee_type": "agent",
                "assignee_id": WORKER_AGENT_ID,
            },
        )
        client.post(
            f"/api/v1/projects/{PROJECT_ID}/tasks/{OPEN_TASK_ID}/accept",
            headers=_auth(tokens, "c-cancel-2"),
            json={"expected_version": 2},
        )
        authorizations = client.get(
            f"/api/v1/projects/{PROJECT_ID}/tasks/{OPEN_TASK_ID}/execution-authorizations",
            headers=read_headers,
        )
        pending = authorizations.json()["items"][-1]

        cancelled = client.post(
            f"/api/v1/projects/{PROJECT_ID}/tasks/{OPEN_TASK_ID}/cancel",
            headers=_auth(tokens, "c-cancel-3"),
            json={"expected_version": 4, "reason": "Superseded by human work"},
        )
        assert cancelled.status_code == 200, cancelled.text
        assert cancelled.json()["status"] == "cancelled"

        revoked = next(
            item
            for item in client.app.state.mock_state.task_authorizations
            if item["id"] == pending["id"]
        )
        assert revoked["status"] == "revoked"


def test_mock_c_task_commands_reject_version_and_state_conflicts() -> None:
    with TestClient(create_mock_app()) as client:
        tokens = _login(client)
        read_headers = {"Authorization": f"Bearer {tokens['access_token']}"}

        stale = client.post(
            f"/api/v1/projects/{PROJECT_ID}/tasks/{OPEN_TASK_ID}/offers",
            headers=_auth(tokens, "c-conflict-1"),
            json={
                "expected_version": 99,
                "assignee_type": "user",
                "assignee_id": USER_ID,
            },
        )
        assert stale.status_code == 409
        assert stale.json()["error"]["code"] == "state_conflict"

        # The seeded task is in_progress: accepting without an offer conflicts.
        conflict = client.post(
            f"/api/v1/projects/{PROJECT_ID}/tasks/{SEEDED_TASK_ID}/accept",
            headers=_auth(tokens, "c-conflict-2"),
            json={"expected_version": 4},
        )
        assert conflict.status_code == 409
        assert conflict.json()["error"]["code"] == "state_conflict"

        detail = client.get(
            f"/api/v1/projects/{PROJECT_ID}/tasks/{SEEDED_TASK_ID}",
            headers=read_headers,
        )
        assert detail.status_code == 200
        _assert_matches("TaskDetail", detail.json())
        assert detail.json()["status"] == "in_progress"
        assert detail.json()["current_acceptance"]["status"] == "accepted"

        missing = client.get(
            f"/api/v1/projects/{PROJECT_ID}/tasks/00000000-0000-4000-8000-000000000000",
            headers=read_headers,
        )
        assert missing.status_code == 404


def test_mock_c_task_comments() -> None:
    with TestClient(create_mock_app()) as client:
        tokens = _login(client)
        read_headers = {"Authorization": f"Bearer {tokens['access_token']}"}

        created = client.post(
            f"/api/v1/projects/{PROJECT_ID}/tasks/{SEEDED_TASK_ID}/comments",
            headers=_auth(tokens, "c-comment-1"),
            json={"body": "Please flag fee schedule changes for review."},
        )
        assert created.status_code == 201, created.text
        _assert_matches("TaskComment", created.json())

        listed = client.get(
            f"/api/v1/projects/{PROJECT_ID}/tasks/{SEEDED_TASK_ID}/comments",
            headers=read_headers,
        )
        assert listed.status_code == 200
        _assert_matches("TaskCommentListResponse", listed.json())
        assert len(listed.json()["items"]) == 3


def test_mock_c_knowledge_spaces_mounts_and_search() -> None:
    with TestClient(create_mock_app()) as client:
        tokens = _login(client)
        read_headers = {"Authorization": f"Bearer {tokens['access_token']}"}

        spaces = client.get("/api/v1/knowledge/spaces", headers=read_headers)
        assert spaces.status_code == 200
        _assert_matches("KnowledgeSpaceListResponse", spaces.json())
        assert len(spaces.json()["items"]) == 2

        collection = client.post(
            "/api/v1/knowledge/spaces/" + TEAM_SPACE_ID + "/collections",
            headers=_auth(tokens, "c-knowledge-1"),
            json={"name": "On-call runbooks"},
        )
        assert collection.status_code == 201, collection.text
        _assert_matches("KnowledgeCollection", collection.json())

        pinned = client.post(
            f"/api/v1/projects/{PROJECT_ID}/knowledge-mounts",
            headers=_auth(tokens, "c-knowledge-2"),
            json={"collection_id": collection.json()["id"], "version_mode": "pinned"},
        )
        assert pinned.status_code == 400
        assert pinned.json()["error"]["code"] == "validation_failed"

        mount = client.post(
            f"/api/v1/projects/{PROJECT_ID}/knowledge-mounts",
            headers=_auth(tokens, "c-knowledge-3"),
            json={"collection_id": collection.json()["id"], "version_mode": "latest"},
        )
        assert mount.status_code == 201, mount.text
        _assert_matches("ProjectKnowledgeMount", mount.json())

        updated = client.patch(
            f"/api/v1/projects/{PROJECT_ID}/knowledge-mounts/{mount.json()['id']}",
            headers=_auth(tokens, "c-knowledge-4"),
            json={
                "version_mode": "pinned",
                "snapshot_id": "0193f60f-0600-7f00-8000-000000000001",
            },
        )
        assert updated.status_code == 200, updated.text
        assert updated.json()["version_mode"] == "pinned"

        revoked = client.delete(
            f"/api/v1/projects/{PROJECT_ID}/knowledge-mounts/{mount.json()['id']}",
            headers=_auth(tokens, "c-knowledge-5"),
        )
        assert revoked.status_code == 204

        results = client.post(
            f"/api/v1/projects/{PROJECT_ID}/knowledge/search",
            headers=read_headers,
            json={"query": "idempotent charge"},
        )
        assert results.status_code == 200, results.text
        _assert_matches("KnowledgeSearchResponse", results.json())
        assert results.json()["total"] == 1

        unmounted = client.post(
            f"/api/v1/projects/{PROJECT_ID}/knowledge/search",
            headers=read_headers,
            json={"query": "idempotent", "collection_ids": [collection.json()["id"]]},
        )
        assert unmounted.status_code == 403


def test_mock_task_policy_is_a_subset_of_the_c01_tables() -> None:
    """The mock must not keep a second copy of the C-01 policy tables.

    The mock imports TASK_COMMAND_POLICIES / EVENT_TARGET_STATE from
    kyfab.modules.work.state_machine; this guard fails loudly if anyone
    reintroduces a hand-copied table or a mock-only event that the control
    plane does not emit.
    """

    from kyfab.modules.work import state_machine as c01

    assert mock_server.TASK_COMMAND_POLICIES is c01.TASK_COMMAND_POLICIES
    assert mock_server.EVENT_TARGET_STATE is c01.EVENT_TARGET_STATE

    # Every mock guard flag must name a command that exists in C-01.
    assert set(mock_server.MOCK_COMMAND_GUARDS) <= set(c01.TASK_COMMAND_POLICIES)
