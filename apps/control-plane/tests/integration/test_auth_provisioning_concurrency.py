import asyncio
import os
import uuid

import pytest
from sqlalchemy import delete, select

from kyfab.core.cache import create_cache
from kyfab.core.config import Settings
from kyfab.core.database import create_database
from kyfab.core.ids import new_id
from kyfab.modules.iam.models import Enterprise, User
from kyfab.modules.iam.oidc import OIDCClient, OIDCIdentity
from kyfab.modules.iam.service import AuthService

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(
        os.getenv("KYFAB_RUN_INTEGRATION") != "1",
        reason="requires local PostgreSQL, Redis, and object storage",
    ),
]


def test_concurrent_first_logins_provision_one_user() -> None:
    """A unique collision during JIT provisioning must resolve to the winner."""

    async def run() -> None:
        settings = Settings(environment="test", _env_file=None)
        database = create_database(settings)
        slug = f"concurrency-{uuid.uuid4().hex[:10]}"
        domain = f"{slug}.example"
        identity = OIDCIdentity(
            issuer="https://idp.example.test",
            subject=f"subject-{uuid.uuid4().hex}",
            email=f"ada@{domain}",
            email_verified=True,
            display_name="Ada Lovelace",
        )
        enterprise = Enterprise(
            id=new_id(),
            name="Concurrency Test",
            slug=slug,
            status="active",
            settings={"sso": {"allowed_email_domains": [domain]}},
        )
        cache = create_cache(settings)
        service = AuthService(
            session_factory=database.session_factory,
            settings=settings,
            oidc_client=OIDCClient(settings),
            cache=cache,
        )

        try:
            async with database.session_factory() as session:
                session.add(enterprise)
                await session.commit()
                enterprise_id = enterprise.id

            async def provision() -> str:
                async with database.session_factory() as session:
                    stored_enterprise = await session.get(Enterprise, enterprise_id)
                    assert stored_enterprise is not None
                    user = await service._resolve_user(session, stored_enterprise, identity)
                    await session.commit()
                    return user.id

            user_ids = await asyncio.gather(*(provision() for _ in range(8)))
            assert len(set(user_ids)) == 1

            async with database.session_factory() as session:
                users = list(
                    await session.scalars(
                        select(User).where(
                            User.enterprise_id == enterprise_id,
                            User.oidc_issuer == identity.issuer,
                            User.oidc_subject == identity.subject,
                        )
                    )
                )
                assert len(users) == 1
                assert users[0].id == user_ids[0]
        finally:
            async with database.session_factory() as session:
                await session.execute(delete(Enterprise).where(Enterprise.slug == slug))
                await session.commit()
            await database.dispose()
            await cache.aclose()

    asyncio.run(run())
