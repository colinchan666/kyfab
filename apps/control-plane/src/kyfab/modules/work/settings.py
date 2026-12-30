"""Project settings validation and TTL resolution (C-03).

Field names and bounds mirror the contract ``ProjectSettings`` schema
(``additionalProperties: false``, integer TTLs ``minimum: 1``).
"""

from collections.abc import Mapping
from typing import Any

from kyfab.core.errors import DomainError

DEFAULT_OFFER_TTL_SECONDS = 3600
DEFAULT_EXECUTION_AUTHORIZATION_TTL_SECONDS = 86400

_PROJECT_TTL_KEYS = frozenset(
    (
        "offer_ttl_seconds",
        "execution_authorization_ttl_seconds",
        "tool_approval_ttl_seconds",
    )
)
_MAX_ACTIVE_WORKER_RUNS_KEY = "max_active_worker_runs"
_AUTO_ACCEPT_KEY = "auto_accept_allowed"
_ALLOWED_KEYS = _PROJECT_TTL_KEYS | frozenset({_MAX_ACTIVE_WORKER_RUNS_KEY, _AUTO_ACCEPT_KEY})


def _positive_int(value: Any, field: str) -> int:
    # bool is an int subclass in Python; settings must not accept True/False as 1/0.
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise DomainError(
            "validation_failed",
            f"{field} must be an integer >= 1",
            details={"field": field},
        )
    return value


def validate_project_settings(settings: dict[str, Any]) -> dict[str, Any]:
    """Validate a full settings object; return a shallow copy for storage."""

    unknown = set(settings) - _ALLOWED_KEYS
    if unknown:
        raise DomainError(
            "validation_failed",
            f"Unknown project settings keys: {sorted(unknown)}",
            details={"fields": sorted(unknown)},
        )
    for key in _PROJECT_TTL_KEYS:
        if key in settings and settings[key] is not None:
            _positive_int(settings[key], key)
    if (
        _MAX_ACTIVE_WORKER_RUNS_KEY in settings
        and settings[_MAX_ACTIVE_WORKER_RUNS_KEY] is not None
    ):
        _positive_int(settings[_MAX_ACTIVE_WORKER_RUNS_KEY], _MAX_ACTIVE_WORKER_RUNS_KEY)
    if (
        _AUTO_ACCEPT_KEY in settings
        and settings[_AUTO_ACCEPT_KEY] is not None
        and not isinstance(settings[_AUTO_ACCEPT_KEY], bool)
    ):
        raise DomainError(
            "validation_failed",
            "auto_accept_allowed must be a boolean",
            details={"field": _AUTO_ACCEPT_KEY},
        )
    return dict(settings)


def resolve_offer_ttl(settings: Mapping[str, Any] | None, override: int | None = None) -> int:
    """Return effective offer TTL: explicit override > project setting > default."""

    if override is not None:
        return _positive_int(override, "offer_ttl_seconds")
    if settings and settings.get("offer_ttl_seconds") is not None:
        return _positive_int(settings["offer_ttl_seconds"], "offer_ttl_seconds")
    return DEFAULT_OFFER_TTL_SECONDS


def resolve_execution_authorization_ttl(settings: Mapping[str, Any] | None) -> int:
    """Return effective execution authorization decision TTL in seconds."""

    if settings and settings.get("execution_authorization_ttl_seconds") is not None:
        return _positive_int(
            settings["execution_authorization_ttl_seconds"],
            "execution_authorization_ttl_seconds",
        )
    return DEFAULT_EXECUTION_AUTHORIZATION_TTL_SECONDS
