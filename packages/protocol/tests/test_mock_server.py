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
