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
