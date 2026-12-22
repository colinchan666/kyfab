from typing import Any, cast

import pytest
from redis.exceptions import RedisError

from kyfab.api.errors import DOMAIN_ERROR_STATUS_CODES
from kyfab.core.config import Settings
from kyfab.core.errors import DomainError
from kyfab.modules.iam.service import AuthService


class _DeniedCache:
    def __init__(self) -> None:
        self.calls: list[tuple[str, int, int]] = []

    async def consume_rate_limit(
        self,
        key: str,
        *,
        limit: int,
        window_seconds: int,
    ) -> bool:
        self.calls.append((key, limit, window_seconds))
        return False


class _UnavailableCache:
    async def consume_rate_limit(
        self,
        key: str,
        *,
        limit: int,
        window_seconds: int,
    ) -> bool:
        raise RedisError("redis unavailable")


def _service(cache: object, *, limit: int = 1, window: int = 60) -> AuthService:
    settings = Settings(
        environment="test",
        _env_file=None,
        oidc_issuer="https://idp.example",
        oidc_client_id="kyfab-desktop",
        oidc_client_secret="test-secret",
        auth_login_start_rate_limit=limit,
        auth_login_start_rate_window_seconds=window,
    )
    return AuthService(
        session_factory=cast(Any, None),
        settings=settings,
        oidc_client=cast(Any, None),
        cache=cast(Any, cache),
    )


async def test_login_start_is_rate_limited_before_touching_storage() -> None:
    cache = _DeniedCache()
    service = _service(cache, limit=1, window=60)

    with pytest.raises(DomainError) as exc_info:
        await service.start_oidc_login(
            enterprise_slug="acme",
            client_state="desktop-state-1234",
            client_ip="203.0.113.10",
        )

    assert exc_info.value.code == "rate_limited"
    assert DOMAIN_ERROR_STATUS_CODES[exc_info.value.code] == 429
    assert exc_info.value.details == {"retry_after_seconds": 60}
    assert cache.calls == [("kyfab:auth:login-start:203.0.113.10:acme", 1, 60)]


async def test_login_start_fails_closed_when_rate_limiter_is_unavailable() -> None:
    service = _service(_UnavailableCache())

    with pytest.raises(DomainError) as exc_info:
        await service.start_oidc_login(
            enterprise_slug="acme",
            client_state="desktop-state-1234",
            client_ip="203.0.113.10",
        )

    assert exc_info.value.code == "dependency_unavailable"
    assert DOMAIN_ERROR_STATUS_CODES[exc_info.value.code] == 503
