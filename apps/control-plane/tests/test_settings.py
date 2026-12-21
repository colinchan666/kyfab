import pytest
from pydantic import ValidationError

from kyfab.core.config import Settings


def test_defaults_match_phase1_baseline() -> None:
    settings = Settings(environment="test", _env_file=None)

    assert settings.service_name == "kyfab-control-plane"
    assert settings.dsh_baseline_version == "v0.3.0-rc.4"
    assert settings.docs_are_enabled is True
    assert settings.s3_secret_access_key.get_secret_value() == "kyfab-local-secret"


def test_environment_prefix_and_docs_override(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("KYFAB_LOG_LEVEL", "DEBUG")
    monkeypatch.setenv("KYFAB_DOCS_ENABLED", "false")
    settings = Settings(environment="test", _env_file=None)

    assert settings.log_level == "DEBUG"
    assert settings.docs_are_enabled is False


def test_production_requires_non_default_storage_credentials() -> None:
    with pytest.raises(ValidationError):
        Settings(environment="production", _env_file=None)
