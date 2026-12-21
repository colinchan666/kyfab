import pytest

from kyfab.core.config import Settings


@pytest.fixture
def settings() -> Settings:
    return Settings(
        environment="test",
        infrastructure_timeout_seconds=0.5,
        _env_file=None,
    )
