from datetime import UTC, datetime

from kyfab.core.config import Settings
from kyfab.core.logging import redact_access_log_path
from kyfab.modules.iam.models import Enterprise, User
from kyfab.modules.iam.oidc import OIDCIdentity
from kyfab.modules.iam.service import (
    _build_deep_link,
    _display_name_for,
    _provisioning_allowed,
)
from kyfab.modules.iam.tokens import (
    code_challenge_s256,
    hash_token,
    new_code_verifier,
    new_opaque_token,
)


def test_pkce_s256_matches_rfc_7636_example() -> None:
    verifier = "dBjftJeZ4CVP-mB92K27uhbUJU1p1r_wW1gFWFOEjXk"

    assert code_challenge_s256(verifier) == "E9Melhoa2OwvFrEMTJguCHaoeK1t8URWbuGJSstw-cM"
    assert 43 <= len(new_code_verifier()) <= 128


def test_tokens_are_hashed_and_randomized() -> None:
    first = new_opaque_token("kfa_")
    second = new_opaque_token("kfa_")

    assert first.startswith("kfa_")
    assert first != second
    assert hash_token(first) != first
    assert len(hash_token(first)) == 64


def test_access_log_redacts_oidc_callback_query() -> None:
    assert (
        redact_access_log_path("/api/v1/auth/oidc/callback?code=auth-code&state=raw-state")
        == "/api/v1/auth/oidc/callback?<redacted>"
    )
    assert redact_access_log_path("/api/v1/me") == "/api/v1/me"
    assert redact_access_log_path("/health/live?probe=1") == "/health/live?probe=1"


def test_deep_link_preserves_query_and_fragment_and_encodes_state() -> None:
    link = _build_deep_link(
        "kyfab://auth/callback?existing=1#section",
        ticket="kft_ticket",
        client_state="a&b c",
    )

    assert link == (
        "kyfab://auth/callback?existing=1&ticket=kft_ticket&client_state=a%26b+c#section"
    )


def test_display_name_falls_back_to_email_and_is_truncated() -> None:
    identity = OIDCIdentity(
        issuer="https://idp.example",
        subject="s",
        email="person@example.com",
        email_verified=True,
        display_name=None,
    )
    assert _display_name_for(identity) == "person@example.com"

    long_name = "x" * 250
    long_identity = OIDCIdentity(
        issuer=identity.issuer,
        subject="s",
        email=identity.email,
        email_verified=True,
        display_name=long_name,
    )
    assert _display_name_for(long_identity) == "x" * 200


def _enterprise(settings: dict[str, object]) -> Enterprise:
    return Enterprise(
        id="enterprise-test",
        name="Acme",
        slug="acme",
        status="active",
        settings=settings,
        created_at=datetime.now(UTC),
        updated_at=datetime.now(UTC),
    )


def _identity(email: str, verified: bool = True) -> OIDCIdentity:
    return OIDCIdentity(
        issuer="https://idp.example",
        subject="subject",
        email=email,
        email_verified=verified,
        display_name="Ada",
    )


def test_provisioning_allowed_requires_verified_allowed_domain() -> None:
    enterprise = _enterprise(
        {"sso": {"allowed_email_domains": ["acme.example"], "auto_provision": True}}
    )

    assert _provisioning_allowed(enterprise, _identity("ada@acme.example"))
    assert not _provisioning_allowed(enterprise, _identity("ada@other.example"))
    assert not _provisioning_allowed(
        enterprise,
        _identity("ada@acme.example", verified=False),
    )


def test_provisioning_can_be_disabled() -> None:
    enterprise = _enterprise(
        {"sso": {"allowed_email_domains": ["acme.example"], "auto_provision": False}}
    )
    assert not _provisioning_allowed(enterprise, _identity("ada@acme.example"))
    assert not _provisioning_allowed(_enterprise({}), _identity("ada@acme.example"))


def test_identity_models_do_not_store_passwords() -> None:
    assert "password" not in {column.name for column in User.__table__.columns}
    assert "password_hash" not in {column.name for column in User.__table__.columns}


def test_oidc_configuration_helper(settings: Settings) -> None:
    unconfigured = Settings(environment="test", _env_file=None)
    configured = Settings(
        environment="test",
        _env_file=None,
        oidc_issuer="https://idp.example/",
        oidc_client_id="kyfab-desktop",
        oidc_client_secret="test-secret",
    )
    missing_secret = Settings(
        environment="test",
        _env_file=None,
        oidc_issuer="https://idp.example/",
        oidc_client_id="kyfab-desktop",
    )
    missing_desktop_redirect = Settings(
        environment="test",
        _env_file=None,
        oidc_issuer="https://idp.example/",
        oidc_client_id="kyfab-desktop",
        oidc_client_secret="test-secret",
        oidc_desktop_redirect_uri="",
    )

    assert settings.oidc_is_configured is False
    assert unconfigured.oidc_is_configured is False
    assert missing_secret.oidc_is_configured is False
    assert missing_desktop_redirect.oidc_is_configured is False
    assert configured.oidc_is_configured is True
    assert (
        configured.oidc_discovery_endpoint == "https://idp.example/.well-known/openid-configuration"
    )
