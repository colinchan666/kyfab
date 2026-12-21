import os

import pytest
from fastapi.testclient import TestClient

from kyfab.api.app import create_app
from kyfab.core.config import Settings

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(
        os.getenv("KYFAB_RUN_INTEGRATION") != "1",
        reason="requires local PostgreSQL, Redis, and object storage",
    ),
]


def test_readiness_with_real_infrastructure() -> None:
    """App startup and readiness work against the local VMware VM services."""

    with TestClient(create_app(Settings(_env_file=None))) as client:
        response = client.get("/health/ready")

    assert response.status_code == 200, response.text
    assert response.json()["status"] == "ready"
    assert set(response.json()["checks"]) == {"postgresql", "redis", "object_store"}
