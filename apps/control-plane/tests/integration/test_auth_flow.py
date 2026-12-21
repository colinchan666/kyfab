import asyncio
import os
import uuid
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import delete, select
from tests.oidc_fake import CLIENT_ID, ISSUER, REDIRECT_URI, FakeProvider

from kyfab.api.app import create_app
from kyfab.core.config import Settings
from kyfab.core.database import create_database
from kyfab.core.ids import new_id
from kyfab.modules.iam.models import Enterprise, User
from kyfab.modules.iam.oidc import OIDCClient

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(
        os.getenv("KYFAB_RUN_INTEGRATION") != "1",
        reason="requires local PostgreSQL, Redis, and object storage",
    ),
]


def _settings() -> Settings:
    return Settings(
        environment="test",
        _env_file=None,
        oidc_issuer=ISSUER,
        oidc_client_id=CLIENT_ID,
        oidc_client_secret="test-secret",
        oidc_redirect_uri=REDIRECT_URI,
        oidc_desktop_redirect_uri="kyfab://auth/callback",
    )


async def _seed(settings: Settings, slugs: list[tuple[str, str, str]]) -> None:
    database = create_database(settings)
    try:
        async with database.session_factory() as session:
            for slug, name, domain in slugs:
                session.add(
                    Enterprise(
                        id=new_id(),
                        name=name,
                        slug=slug,
                        status="active",
                        settings={"sso": {"allowed_email_domains": [domain]}} if domain else {},
                    )
                )
            await session.commit()
    finally:
        await database.dispose()


async def _cleanup(settings: Settings, slugs: list[str]) -> None:
    database = create_database(settings)
    try:
        async with database.session_factory() as session:
            await session.execute(delete(Enterprise).where(Enterprise.slug.in_(slugs)))
            await session.commit()
    finally:
        await database.dispose()


async def _users_for_slug(settings: Settings, slug: str) -> list[User]:
    database = create_database(settings)
    try:
        async with database.session_factory() as session:
            enterprise = await session.scalar(select(Enterprise).where(Enterprise.slug == slug))
            if enterprise is None:
                return []
            result = await session.scalars(select(User).where(User.enterprise_id == enterprise.id))
            return list(result)
    finally:
        await database.dispose()


def _query_params(url: str) -> dict[str, str]:
    return {key: values[0] for key, values in parse_qs(urlsplit(url).query).items()}


def test_oidc_login_session_lifecycle_with_real_postgres() -> None:
    suffix = uuid.uuid4().hex[:10]
    acme_slug = f"acme-{suffix}"
    beta_slug = f"beta-{suffix}"
    acme_domain = f"{acme_slug}.example"
    settings = _settings()
    provider = FakeProvider()
    provider.claims["email"] = f"ada@{acme_domain}"
    provider.authorization_code = f"auth-code-{suffix}"
    app = create_app(settings)
    app.state.oidc_client = OIDCClient(
        settings,
        transport=httpx.MockTransport(provider.handler),
    )

    slugs = [
        (acme_slug, "Acme", acme_domain),
        (beta_slug, "Beta", ""),
    ]
    asyncio.run(_seed(settings, slugs))
    try:
        with TestClient(app) as client:
            started = client.post(
                "/api/v1/auth/oidc/start",
                json={
                    "enterprise_slug": acme_slug,
                    "client_state": "desktop-state-0001",
                },
            )
            assert started.status_code == 200, started.text
            start_body = started.json()
            authorization = _query_params(start_body["authorization_url"])
            assert authorization["response_type"] == "code"
            assert authorization["code_challenge_method"] == "S256"
            assert authorization["redirect_uri"] == REDIRECT_URI
            assert "openid" in authorization["scope"].split()
            assert started.headers["cache-control"] == "no-store"

            provider.nonce = authorization["nonce"]
            provider.code_verifier_challenge = authorization["code_challenge"]
            callback = client.get(
                "/api/v1/auth/oidc/callback",
                params={
                    "code": provider.authorization_code,
                    "state": authorization["state"],
                },
                follow_redirects=False,
            )
            assert callback.status_code == 302, callback.text
            location = callback.headers["location"]
            assert location.startswith("kyfab://auth/callback?")
            deep_link = _query_params(location)
            assert deep_link["client_state"] == "desktop-state-0001"
            ticket = deep_link["ticket"]

            replay = client.get(
                "/api/v1/auth/oidc/callback",
                params={
                    "code": provider.authorization_code,
                    "state": authorization["state"],
                },
                follow_redirects=False,
            )
            assert replay.status_code == 400
            assert replay.json()["error"]["code"] == "invalid_login_state"

            exchanged = client.post(
                "/api/v1/auth/session/exchange",
                json={"ticket": ticket},
            )
            assert exchanged.status_code == 200, exchanged.text
            assert exchanged.headers["cache-control"] == "no-store"
            tokens = exchanged.json()
            assert tokens["token_type"] == "Bearer"
            assert tokens["expires_in"] > 0
            assert tokens["refresh_expires_in"] > 0
            access = tokens["access_token"]
            refresh = tokens["refresh_token"]

            reused_ticket = client.post(
                "/api/v1/auth/session/exchange",
                json={"ticket": ticket},
            )
            assert reused_ticket.status_code == 400
            assert reused_ticket.json()["error"]["code"] == "invalid_login_ticket"

            me = client.get(
                "/api/v1/me",
                headers={"Authorization": f"Bearer {access}"},
            )
            assert me.status_code == 200, me.text
            assert me.json()["user"]["email"] == f"ada@{acme_domain}"
            assert me.json()["user"]["enterprise_role"] == "member"
            assert me.json()["enterprise"]["slug"] == acme_slug

            refreshed = client.post(
                "/api/v1/auth/session/refresh",
                json={"refresh_token": refresh},
            )
            assert refreshed.status_code == 200, refreshed.text
            new_tokens = refreshed.json()
            assert new_tokens["access_token"] != access
            assert new_tokens["refresh_token"] != refresh

            old_access = client.get(
                "/api/v1/me",
                headers={"Authorization": f"Bearer {access}"},
            )
            assert old_access.status_code == 401
            old_refresh = client.post(
                "/api/v1/auth/session/refresh",
                json={"refresh_token": refresh},
            )
            assert old_refresh.status_code == 401

            me_after_refresh = client.get(
                "/api/v1/me",
                headers={"Authorization": f"Bearer {new_tokens['access_token']}"},
            )
            assert me_after_refresh.status_code == 200

            logout = client.post(
                "/api/v1/auth/logout",
                headers={"Authorization": f"Bearer {new_tokens['access_token']}"},
            )
            assert logout.status_code == 204
            after_logout = client.get(
                "/api/v1/me",
                headers={"Authorization": f"Bearer {new_tokens['access_token']}"},
            )
            assert after_logout.status_code == 401
            refresh_after_logout = client.post(
                "/api/v1/auth/session/refresh",
                json={"refresh_token": new_tokens["refresh_token"]},
            )
            assert refresh_after_logout.status_code == 401

            other = client.post(
                "/api/v1/auth/oidc/start",
                json={
                    "enterprise_slug": beta_slug,
                    "client_state": "desktop-state-0002",
                },
            )
            assert other.status_code == 200, other.text
            other_auth = _query_params(other.json()["authorization_url"])
            provider.nonce = other_auth["nonce"]
            provider.code_verifier_challenge = other_auth["code_challenge"]
            denied = client.get(
                "/api/v1/auth/oidc/callback",
                params={
                    "code": provider.authorization_code,
                    "state": other_auth["state"],
                },
                follow_redirects=False,
            )
            assert denied.status_code == 403, denied.text
            assert denied.json()["error"]["code"] == "account_not_provisioned"

            unknown = client.post(
                "/api/v1/auth/oidc/start",
                json={
                    "enterprise_slug": f"missing-{suffix}",
                    "client_state": "desktop-state-0003",
                },
            )
            assert unknown.status_code == 404
            assert unknown.json()["error"]["code"] == "enterprise_not_found"
    finally:
        asyncio.run(_cleanup(settings, [acme_slug, beta_slug]))

    assert asyncio.run(_users_for_slug(settings, acme_slug)) == []
    assert asyncio.run(_users_for_slug(settings, beta_slug)) == []
