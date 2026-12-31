"""Project settings validation and TTL resolution (C-03).

Field names and bounds mirror the contract ``ProjectSettings`` schema
(``additionalProperties: false``, integer TTLs bounded 1..2592000 seconds,
strict non-null types per ADR 0006).
"""

from collections.abc import Mapping
from typing import Any

from kyfab.core.errors import DomainError

DEFAULT_OFFER_TTL_SECONDS = 3600
DEFAULT_EXECUTION_AUTHORIZATION_TTL_SECONDS = 86400
# Contract ProjectSettings maximum for TTL settings/overrides (30 days).
MAX_PROJECT_TTL_SECONDS = 2_592_000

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


def _positive_int(value: Any, field: str, *, max_value: int | None = None) -> int:
    # bool is an int subclass in Python; settings must not accept True/False as 1/0.
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise DomainError(
            "validation_failed",
            f"{field} must be an integer >= 1",
            details={"field": field},
        )
    if max_value is not None and value > max_value:
        raise DomainError(
            "validation_failed",
            f"{field} must be an integer <= {max_value}",
            details={"field": field, "max": max_value},
        )
    return value


def validate_project_settings(settings: dict[str, Any]) -> dict[str, Any]:
    """Validate a full settings object; return a shallow copy for storage.

    Explicit ``None`` values are rejected: the contract's ProjectSettings
    schema defines non-null integer/boolean properties only.
    """

    unknown = set(settings) - _ALLOWED_KEYS
    if unknown:
        raise DomainError(
            "validation_failed",
            f"Unknown project settings keys: {sorted(unknown)}",
            details={"fields": sorted(unknown)},
        )
    for key in _PROJECT_TTL_KEYS:
        if key in settings:
            _positive_int(settings[key], key, max_value=MAX_PROJECT_TTL_SECONDS)
    if _MAX_ACTIVE_WORKER_RUNS_KEY in settings:
        _positive_int(settings[_MAX_ACTIVE_WORKER_RUNS_KEY], _MAX_ACTIVE_WORKER_RUNS_KEY)
    if _AUTO_ACCEPT_KEY in settings and not isinstance(settings[_AUTO_ACCEPT_KEY], bool):
        raise DomainError(
            "validation_failed",
            "auto_accept_allowed must be a boolean",
            details={"field": _AUTO_ACCEPT_KEY},
        )
    return dict(settings)


def resolve_offer_ttl(settings: Mapping[str, Any] | None, override: int | None = None) -> int:
    """Return effective offer TTL: explicit override > project setting > default."""

    if override is not None:
        return _positive_int(override, "offer_ttl_seconds", max_value=MAX_PROJECT_TTL_SECONDS)
    if settings and settings.get("offer_ttl_seconds") is not None:
        return _positive_int(
            settings["offer_ttl_seconds"],
            "offer_ttl_seconds",
            max_value=MAX_PROJECT_TTL_SECONDS,
        )
    return DEFAULT_OFFER_TTL_SECONDS


def resolve_execution_authorization_ttl(settings: Mapping[str, Any] | None) -> int:
    """Return effective execution authorization decision TTL in seconds."""

    if settings and settings.get("execution_authorization_ttl_seconds") is not None:
        return _positive_int(
            settings["execution_authorization_ttl_seconds"],
            "execution_authorization_ttl_seconds",
            max_value=MAX_PROJECT_TTL_SECONDS,
        )
    return DEFAULT_EXECUTION_AUTHORIZATION_TTL_SECONDS
