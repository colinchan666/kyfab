import pytest

from kyfab.api.errors import DOMAIN_ERROR_STATUS_CODES
from kyfab.core.errors import DomainError
from kyfab.modules.platform.quotas import (
    QUOTA_DEFAULTS,
    EffectiveQuota,
    enforce_quota,
    quota_exceeded_error,
    validate_quota_key,
)


def test_quota_catalog_has_positive_defaults() -> None:
    assert QUOTA_DEFAULTS["user.active_agents"] == 10
    assert QUOTA_DEFAULTS["project.worker_agents"] == 20
    assert QUOTA_DEFAULTS["project.member_worker_agents"] == 3
    assert QUOTA_DEFAULTS["project.active_managers"] == 1
    assert QUOTA_DEFAULTS["agent.active_projects"] == 10
    assert QUOTA_DEFAULTS["agent.concurrent_runs"] == 2
    assert all(value >= 0 for value in QUOTA_DEFAULTS.values())


def test_unknown_quota_key_is_validation_failed() -> None:
    with pytest.raises(DomainError) as caught:
        validate_quota_key("unknown.quota")

    assert caught.value.code == "validation_failed"
    assert DOMAIN_ERROR_STATUS_CODES[caught.value.code] == 400


def test_quota_exceeded_error_uses_standard_details() -> None:
    error = quota_exceeded_error(
        key="project.worker_agents",
        limit=20,
        current=20,
        scope_type="team",
        scope_id="team-id",
    )

    assert error.code == "quota_exceeded"
    assert DOMAIN_ERROR_STATUS_CODES[error.code] == 409
    assert error.details == {
        "key": "project.worker_agents",
        "limit": 20,
        "current": 20,
        "scope_type": "team",
        "scope_id": "team-id",
    }


def test_enforce_quota_raises_at_the_limit() -> None:
    effective = EffectiveQuota(key="agent.concurrent_runs", limit=2, default_limit=2, source=None)
    enforce_quota(effective, current=1)

    with pytest.raises(DomainError) as caught:
        enforce_quota(effective, current=2)

    assert caught.value.code == "quota_exceeded"
    assert DOMAIN_ERROR_STATUS_CODES[caught.value.code] == 409
    assert caught.value.details["key"] == "agent.concurrent_runs"
    assert caught.value.details["limit"] == 2
    assert caught.value.details["current"] == 2
