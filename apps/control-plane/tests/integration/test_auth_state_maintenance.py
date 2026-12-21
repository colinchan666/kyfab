import asyncio
import os
import uuid
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import delete

from kyfab.core.cache import create_cache
from kyfab.core.config import Settings
from kyfab.core.database import create_database
from kyfab.core.ids import new_id
from kyfab.modules.iam.models import (
    AuthSession,
    AuthTransaction,
    Enterprise,
    LoginTicket,
    User,
)
from kyfab.modules.iam.oidc import OIDCClient
from kyfab.modules.iam.service import AuthService
from kyfab.modules.iam.tokens import hash_token

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(
        os.getenv("KYFAB_RUN_INTEGRATION") != "1",
        reason="requires local PostgreSQL, Redis, and object storage",
    ),
]


async def test_redis_rate_limit_counts_a_fixed_window() -> None:
    settings = Settings(environment="test", _env_file=None)
    cache = create_cache(settings)
    key = f"kyfab:test:rate-limit:{uuid.uuid4().hex}"
    try:
        assert await cache.consume_rate_limit(key, limit=2, window_seconds=60) is True
        assert await cache.consume_rate_limit(key, limit=2, window_seconds=60) is True
        assert await cache.consume_rate_limit(key, limit=2, window_seconds=60) is False
    finally:
        await cache.client.delete(key)
        await cache.aclose()


def test_expired_auth_state_is_purged() -> None:
    async def run() -> None:
        settings = Settings(environment="test", _env_file=None)
        database = create_database(settings)
        cache = create_cache(settings)
        suffix = uuid.uuid4().hex[:10]
        slug = f"maintenance-{suffix}"
        now = datetime.now(UTC)

        try:
            async with database.session_factory() as session:
                enterprise = Enterprise(
                    id=new_id(),
                    name="Maintenance Test",
                    slug=slug,
                    status="active",
                    settings={},
                )
                user = User(
                    id=new_id(),
                    enterprise_id=enterprise.id,
                    oidc_issuer="https://idp.example.test",
                    oidc_subject=f"subject-{suffix}",
                    email=f"ada@{slug}.example",
                    display_name="Ada Lovelace",
                    enterprise_role="member",
                    status="active",
                )
                transaction_ids = [new_id(), new_id()]
                ticket_ids = [new_id(), new_id()]
                session_ids = [new_id(), new_id(), new_id()]
                session.add_all([enterprise, user])
                await session.flush()
                session.add_all(
                    [
                        AuthTransaction(
                            id=transaction_ids[0],
                            enterprise_id=enterprise.id,
                            state_hash=hash_token(f"expired-state-{suffix}"),
                            nonce=f"nonce-{suffix}-1",
                            code_verifier="verifier-1",
                            oidc_redirect_uri="http://localhost:8000/callback",
                            desktop_redirect_uri="kyfab://auth/callback",
                            client_state=f"client-state-{suffix}",
                            expires_at=now - timedelta(seconds=1),
                        ),
                        AuthTransaction(
                            id=transaction_ids[1],
                            enterprise_id=enterprise.id,
                            state_hash=hash_token(f"active-state-{suffix}"),
                            nonce=f"nonce-{suffix}-2",
                            code_verifier="verifier-2",
                            oidc_redirect_uri="http://localhost:8000/callback",
                            desktop_redirect_uri="kyfab://auth/callback",
                            client_state=f"client-state-{suffix}",
                            expires_at=now + timedelta(minutes=10),
                        ),
                        LoginTicket(
                            id=ticket_ids[0],
                            ticket_hash=hash_token(f"expired-ticket-{suffix}"),
                            enterprise_id=enterprise.id,
                            user_id=user.id,
                            expires_at=now - timedelta(seconds=1),
                        ),
                        LoginTicket(
                            id=ticket_ids[1],
                            ticket_hash=hash_token(f"active-ticket-{suffix}"),
                            enterprise_id=enterprise.id,
                            user_id=user.id,
                            expires_at=now + timedelta(minutes=10),
                        ),
                        AuthSession(
                            id=session_ids[0],
                            enterprise_id=enterprise.id,
                            user_id=user.id,
                            access_token_hash=hash_token(f"expired-access-{suffix}"),
                            refresh_token_hash=hash_token(f"expired-refresh-{suffix}"),
                            access_expires_at=now - timedelta(seconds=1),
                            refresh_expires_at=now - timedelta(seconds=1),
                        ),
                        AuthSession(
                            id=session_ids[1],
                            enterprise_id=enterprise.id,
                            user_id=user.id,
                            access_token_hash=hash_token(f"revoked-access-{suffix}"),
                            refresh_token_hash=hash_token(f"revoked-refresh-{suffix}"),
                            access_expires_at=now + timedelta(minutes=10),
                            refresh_expires_at=now + timedelta(minutes=10),
                            revoked_at=now - timedelta(seconds=1),
                        ),
                        AuthSession(
                            id=session_ids[2],
                            enterprise_id=enterprise.id,
                            user_id=user.id,
                            access_token_hash=hash_token(f"active-access-{suffix}"),
                            refresh_token_hash=hash_token(f"active-refresh-{suffix}"),
                            access_expires_at=now + timedelta(minutes=10),
                            refresh_expires_at=now + timedelta(minutes=10),
                        ),
                    ]
                )
                await session.commit()

            service = AuthService(
                session_factory=database.session_factory,
                settings=settings,
                oidc_client=OIDCClient(settings),
                cache=cache,
            )
            async with database.session_factory() as session:
                await service._purge_expired_auth_state(session, now)
                await session.commit()

            async with database.session_factory() as session:
                assert await session.get(AuthTransaction, transaction_ids[0]) is None
                assert await session.get(AuthTransaction, transaction_ids[1]) is not None
                assert await session.get(LoginTicket, ticket_ids[0]) is None
                assert await session.get(LoginTicket, ticket_ids[1]) is not None
                assert await session.get(AuthSession, session_ids[0]) is None
                assert await session.get(AuthSession, session_ids[1]) is None
                assert await session.get(AuthSession, session_ids[2]) is not None
        finally:
            async with database.session_factory() as session:
                await session.execute(delete(Enterprise).where(Enterprise.slug == slug))
                await session.commit()
            await database.dispose()
            await cache.aclose()

    asyncio.run(run())
