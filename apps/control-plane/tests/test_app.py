from typing import Literal

from fastapi.testclient import TestClient

from kyfab.api.app import create_app
from kyfab.api.dependencies import get_health_service
from kyfab.core.config import Settings
from kyfab.core.health import ProbeStatus, ReadinessReport


class _FakeHealthService:
    def __init__(self, report: ReadinessReport) -> None:
        self._report = report

    async def readiness(self) -> ReadinessReport:
        return self._report


def _report(status: Literal["ready", "unavailable"]) -> ReadinessReport:
    return ReadinessReport(
        status=status,
        checks={"postgresql": ProbeStatus.OK, "redis": ProbeStatus.OK},
    )


def test_liveness_and_request_id(settings: Settings) -> None:
    with TestClient(create_app(settings)) as client:
        response = client.get("/health/live")

    assert response.status_code == 200
    assert response.json()["status"] == "ok"
    assert response.json()["dsh_baseline"] == "v0.3.0-rc.4"
    assert response.headers["X-Request-ID"]


def test_caller_request_id_is_echoed_on_not_found(settings: Settings) -> None:
    with TestClient(create_app(settings)) as client:
        response = client.get("/does-not-exist", headers={"X-Request-ID": "test-request-1"})

    assert response.status_code == 404
    assert response.headers["X-Request-ID"] == "test-request-1"
    assert response.json()["error"] == {
        "code": "not_found",
        "message": "Resource not found",
        "details": {},
        "request_id": "test-request-1",
    }


def test_invalid_request_id_is_replaced(settings: Settings) -> None:
    with TestClient(create_app(settings)) as client:
        response = client.get("/health/live", headers={"X-Request-ID": "bad id with spaces"})

    assert response.headers["X-Request-ID"] != "bad id with spaces"
    assert len(response.headers["X-Request-ID"]) == 36


def test_validation_error_does_not_echo_input(settings: Settings) -> None:
    app = create_app(settings)

    @app.get("/_test/validation")
    async def validation(number: int) -> dict[str, int]:
        return {"number": number}

    with TestClient(app) as client:
        response = client.get("/_test/validation", params={"number": "not-a-number"})

    assert response.status_code == 400
    body = response.json()
    assert body["error"]["code"] == "validation_failed"
    assert all("not-a-number" not in str(error) for error in body["error"]["details"]["errors"])
    assert body["error"]["request_id"] == response.headers["X-Request-ID"]


def test_unhandled_error_has_public_envelope(settings: Settings) -> None:
    app = create_app(settings)

    @app.get("/_test/error")
    async def error() -> None:
        raise RuntimeError("internal-only-message")

    with TestClient(app, raise_server_exceptions=False) as client:
        response = client.get("/_test/error")

    assert response.status_code == 500
    assert response.json()["error"]["code"] == "internal_error"
    assert response.json()["error"]["request_id"] == response.headers["X-Request-ID"]
    assert "internal-only-message" not in response.text


def test_readiness_ready(settings: Settings) -> None:
    app = create_app(settings)
    app.dependency_overrides[get_health_service] = lambda: _FakeHealthService(_report("ready"))

    with TestClient(app) as client:
        response = client.get("/health/ready")

    assert response.status_code == 200
    assert response.json() == {
        "status": "ready",
        "checks": {
            "postgresql": {"status": "ok"},
            "redis": {"status": "ok"},
        },
    }


def test_readiness_unavailable(settings: Settings) -> None:
    app = create_app(settings)
    app.dependency_overrides[get_health_service] = lambda: _FakeHealthService(
        _report("unavailable")
    )

    with TestClient(app) as client:
        response = client.get("/health/ready")

    assert response.status_code == 503
    assert response.json()["status"] == "unavailable"
