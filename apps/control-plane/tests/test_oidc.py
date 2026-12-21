import time
from typing import Any
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest

from kyfab.core.config import Settings
from kyfab.modules.iam.oidc import (
    OIDCClient,
    OIDCInvalidTokenError,
    OIDCUnavailableError,
)
from kyfab.modules.iam.tokens import code_challenge_s256, new_code_verifier
from tests.oidc_fake import CLIENT_ID, ISSUER, REDIRECT_URI, FakeProvider


def _settings() -> Settings:
    return Settings(
        environment="test",
        _env_file=None,
        oidc_issuer=ISSUER,
        oidc_client_id=CLIENT_ID,
        oidc_client_secret="test-secret",
        oidc_redirect_uri=REDIRECT_URI,
    )


@pytest.fixture
def provider() -> FakeProvider:
    return FakeProvider()


@pytest.fixture
def oidc_client(provider: FakeProvider) -> OIDCClient:
    return OIDCClient(_settings(), transport=httpx.MockTransport(provider.handler))


def _query(url: str) -> dict[str, str]:
    return {key: values[0] for key, values in parse_qs(urlsplit(url).query).items()}


async def test_authorization_url_uses_pkce_and_request_parameters(
    oidc_client: OIDCClient,
) -> None:
    verifier = new_code_verifier()

    url = await oidc_client.build_authorization_url(
        state="state-1",
        nonce="nonce-1",
        code_verifier=verifier,
        redirect_uri=REDIRECT_URI,
        scopes="openid email profile",
    )

    query = _query(url)
    assert query["response_type"] == "code"
    assert query["client_id"] == CLIENT_ID
    assert query["redirect_uri"] == REDIRECT_URI
    assert query["scope"] == "openid email profile"
    assert query["state"] == "state-1"
    assert query["nonce"] == "nonce-1"
    assert query["code_challenge_method"] == "S256"
    assert query["code_challenge"] == code_challenge_s256(verifier)


async def test_exchange_code_validates_id_token(
    oidc_client: OIDCClient,
    provider: FakeProvider,
) -> None:
    verifier = new_code_verifier()
    url = await oidc_client.build_authorization_url(
        state="state-1",
        nonce="nonce-1",
        code_verifier=verifier,
        redirect_uri=REDIRECT_URI,
        scopes="openid email profile",
    )
    query = _query(url)
    provider.nonce = query["nonce"]
    provider.code_verifier_challenge = query["code_challenge"]

    identity = await oidc_client.exchange_code(
        code=provider.authorization_code,
        code_verifier=verifier,
        redirect_uri=REDIRECT_URI,
        nonce=query["nonce"],
    )

    assert identity.issuer == ISSUER
    assert identity.subject == "subject-1"
    assert identity.email == "ada@acme.example"
    assert identity.email_verified is True
    assert identity.display_name == "Ada Lovelace"


def _validate(provider: FakeProvider, claims: dict[str, Any]) -> None:
    client = OIDCClient(_settings())
    client._validate_id_token(  # noqa: SLF001 - direct unit test of the validator
        provider.signed_id_token(claims),
        provider.public_jwks(),
        nonce="nonce-1",
    )


def test_id_token_validation_rejects_wrong_nonce(provider: FakeProvider) -> None:
    claims = provider.claims_for_nonce("nonce-1")
    claims["nonce"] = "nonce-2"

    with pytest.raises(OIDCInvalidTokenError):
        _validate(provider, claims)


def test_id_token_validation_rejects_wrong_audience(provider: FakeProvider) -> None:
    claims = provider.claims_for_nonce("nonce-1")
    claims["aud"] = "another-client"

    with pytest.raises(OIDCInvalidTokenError):
        _validate(provider, claims)


def test_id_token_validation_rejects_expired_token(provider: FakeProvider) -> None:
    claims = provider.claims_for_nonce("nonce-1")
    claims["exp"] = int(time.time()) - 120

    with pytest.raises(OIDCInvalidTokenError):
        _validate(provider, claims)


def test_id_token_validation_rejects_malformed_jwks(provider: FakeProvider) -> None:
    client = OIDCClient(_settings())

    with pytest.raises(OIDCInvalidTokenError):
        client._validate_id_token(  # noqa: SLF001 - direct unit test of the validator
            provider.signed_id_token(provider.claims_for_nonce("nonce-1")),
            {},
            nonce="nonce-1",
        )


def test_id_token_validation_requires_email_verification_claim(
    provider: FakeProvider,
) -> None:
    claims = provider.claims_for_nonce("nonce-1")
    claims["email_verified"] = False
    claims.pop("name")

    client = OIDCClient(_settings())
    identity = client._validate_id_token(  # noqa: SLF001
        provider.signed_id_token(claims),
        provider.public_jwks(),
        nonce="nonce-1",
    )

    assert identity.email_verified is False
    assert identity.display_name is None


async def test_discovery_requires_s256_pkce_support(provider: FakeProvider) -> None:
    provider.metadata_supported_methods = ["plain"]
    client = OIDCClient(_settings(), transport=httpx.MockTransport(provider.handler))

    with pytest.raises(OIDCUnavailableError):
        await client.build_authorization_url(
            state="state-1",
            nonce="nonce-1",
            code_verifier=new_code_verifier(),
            redirect_uri=REDIRECT_URI,
            scopes="openid",
        )


async def test_discovery_rejects_issuer_mismatch(provider: FakeProvider) -> None:
    provider.metadata_issuer = "https://evil.example.test"
    client = OIDCClient(_settings(), transport=httpx.MockTransport(provider.handler))

    with pytest.raises(OIDCUnavailableError):
        await client.build_authorization_url(
            state="state-1",
            nonce="nonce-1",
            code_verifier=new_code_verifier(),
            redirect_uri=REDIRECT_URI,
            scopes="openid",
        )


async def test_token_endpoint_failure_is_not_reflected(
    oidc_client: OIDCClient,
    provider: FakeProvider,
) -> None:
    provider.token_status = 500

    with pytest.raises(OIDCUnavailableError) as exc_info:
        await oidc_client.exchange_code(
            code="auth-code-1",
            code_verifier=new_code_verifier(),
            redirect_uri=REDIRECT_URI,
            nonce="nonce-1",
        )
    assert "provider-access-token" not in str(exc_info.value)


async def test_discovery_and_jwks_are_cached(
    oidc_client: OIDCClient,
    provider: FakeProvider,
) -> None:
    verifier = new_code_verifier()
    for nonce in ("nonce-1", "nonce-2"):
        await oidc_client.build_authorization_url(
            state="state-1",
            nonce=nonce,
            code_verifier=verifier,
            redirect_uri=REDIRECT_URI,
            scopes="openid email profile",
        )
    assert provider.request_counts["/.well-known/openid-configuration"] == 1

    metadata = await oidc_client._fetch_metadata()  # noqa: SLF001
    await oidc_client._fetch_jwks(metadata)  # noqa: SLF001
    await oidc_client._fetch_jwks(metadata)  # noqa: SLF001
    assert provider.request_counts["/jwks"] == 1


async def test_oidc_discovery_cache_can_be_disabled(provider: FakeProvider) -> None:
    settings = _settings().model_copy(
        update={"oidc_metadata_cache_ttl_seconds": 0, "oidc_jwks_cache_ttl_seconds": 0}
    )
    client = OIDCClient(settings, transport=httpx.MockTransport(provider.handler))

    for nonce in ("nonce-1", "nonce-2"):
        await client.build_authorization_url(
            state="state-1",
            nonce=nonce,
            code_verifier=new_code_verifier(),
            redirect_uri=REDIRECT_URI,
            scopes="openid email profile",
        )

    assert provider.request_counts["/.well-known/openid-configuration"] == 2


async def test_exchange_refreshes_jwks_for_an_unknown_key_id(
    oidc_client: OIDCClient,
    provider: FakeProvider,
) -> None:
    async def login(nonce_seed: str) -> None:
        verifier = new_code_verifier()
        url = await oidc_client.build_authorization_url(
            state="state-1",
            nonce=nonce_seed,
            code_verifier=verifier,
            redirect_uri=REDIRECT_URI,
            scopes="openid email profile",
        )
        query = _query(url)
        provider.nonce = query["nonce"]
        provider.code_verifier_challenge = query["code_challenge"]
        await oidc_client.exchange_code(
            code=provider.authorization_code,
            code_verifier=verifier,
            redirect_uri=REDIRECT_URI,
            nonce=query["nonce"],
        )

    await login("nonce-1")
    assert provider.request_counts["/jwks"] == 1

    provider.rotate_signing_key()
    await login("nonce-2")

    assert provider.request_counts["/jwks"] == 2
