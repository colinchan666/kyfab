from fastapi.testclient import TestClient

from kyfab.api.app import create_app
from kyfab.core.config import Settings


def test_oidc_start_reports_missing_configuration(settings: Settings) -> None:
    with TestClient(create_app(settings)) as client:
        response = client.post(
            "/api/v1/auth/oidc/start",
            json={"enterprise_slug": "acme", "client_state": "desktop-state-1234"},
        )

    assert response.status_code == 503
    assert response.json()["error"]["code"] == "oidc_not_configured"


def test_me_requires_bearer_token(settings: Settings) -> None:
    with TestClient(create_app(settings)) as client:
        missing = client.get("/api/v1/me")
        malformed = client.get("/api/v1/me", headers={"Authorization": "Basic not-a-bearer"})
        empty = client.get("/api/v1/me", headers={"Authorization": "Bearer    "})

    for response in (missing, malformed, empty):
        assert response.status_code == 401
        assert response.json()["error"]["code"] == "unauthenticated"


def test_oidc_callback_requires_code_and_state(settings: Settings) -> None:
    with TestClient(create_app(settings)) as client:
        missing = client.get("/api/v1/auth/oidc/callback")
        denied = client.get("/api/v1/auth/oidc/callback", params={"error": "access_denied"})

    assert missing.status_code == 400
    assert missing.json()["error"]["code"] == "invalid_oidc_callback"
    assert denied.status_code == 400
    assert denied.json()["error"]["code"] == "oidc_authorization_denied"


def test_auth_requests_reject_unknown_fields_and_invalid_slugs(settings: Settings) -> None:
    with TestClient(create_app(settings)) as client:
        extra = client.post(
            "/api/v1/auth/oidc/start",
            json={
                "enterprise_slug": "acme",
                "client_state": "desktop-state-1234",
                "unexpected": True,
            },
        )
        invalid = client.post(
            "/api/v1/auth/oidc/start",
            json={
                "enterprise_slug": "Not A Slug",
                "client_state": "desktop-state-1234",
            },
        )
        no_ticket = client.post("/api/v1/auth/session/exchange", json={})

    for response in (extra, invalid, no_ticket):
        assert response.status_code == 400
        assert response.json()["error"]["code"] == "validation_failed"


def test_oidc_start_requires_client_state(settings: Settings) -> None:
    with TestClient(create_app(settings)) as client:
        response = client.post("/api/v1/auth/oidc/start", json={"enterprise_slug": "acme"})

    assert response.status_code == 400
    assert response.json()["error"]["code"] == "validation_failed"
