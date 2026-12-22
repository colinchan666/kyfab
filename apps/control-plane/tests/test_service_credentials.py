import json
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import pytest
from joserfc.jwk import ECKey

from kyfab.core.config import Settings
from kyfab.core.ids import new_id
from kyfab.modules.iam.service_credentials import (
    InvalidServiceCredentialError,
    ServiceCredentialConfigurationError,
    ServiceCredentialService,
    derive_runtime_registration_token,
    registration_token_hash,
)


def _credential_settings(**overrides: object) -> Settings:
    key = ECKey.generate_key("P-256", parameters={"kid": "test-credential-key-1"})
    values: dict[str, object] = {
        "environment": "test",
        "_env_file": None,
        "credential_signing_jwk": json.dumps(key.as_dict(private=True)),
        "credential_token_issuer": "https://control-plane.test",
        "credential_token_audience": "kyfab-control-plane",
    }
    values.update(overrides)
    return Settings(**values)


def _ids() -> dict[str, str]:
    return {
        key: new_id()
        for key in (
            "enterprise_id",
            "project_id",
            "runtime_id",
            "run_id",
            "agent_id",
            "binding_id",
            "owner_id",
        )
    }


def test_signing_key_is_required() -> None:
    settings = Settings(environment="test", _env_file=None)
    with pytest.raises(ServiceCredentialConfigurationError):
        ServiceCredentialService(settings)


async def test_run_token_verifies_and_rejects_cross_project_replay() -> None:
    settings = _credential_settings()
    service = ServiceCredentialService(settings)
    ids = _ids()
    now = datetime(2026, 12, 22, 12, 0, tzinfo=UTC)
    issued = service.issue_run_token(
        enterprise_id=ids["enterprise_id"],
        project_id=ids["project_id"],
        runtime_id=ids["runtime_id"],
        run_id=ids["run_id"],
        agent_id=ids["agent_id"],
        project_agent_binding_id=ids["binding_id"],
        role="worker",
        scope={"repository_ids": ["repo-1"], "allowed_tools": ["read_file"]},
        now=now,
    )
    session = AsyncMock()
    session.get = AsyncMock(return_value=None)

    claims = await service.verify_run_token(
        session,
        issued.token,
        expected_enterprise_id=ids["enterprise_id"],
        expected_project_id=ids["project_id"],
        expected_run_id=ids["run_id"],
        now=now,
    )
    assert claims == issued.claims
    assert claims.token_use == "run"
    assert claims.scope == {"repository_ids": ["repo-1"], "allowed_tools": ["read_file"]}

    with pytest.raises(InvalidServiceCredentialError):
        await service.verify_run_token(
            session,
            issued.token,
            expected_enterprise_id=ids["enterprise_id"],
            expected_project_id=new_id(),
            now=now,
        )


async def test_node_credential_is_scoped_and_uses_asymmetric_signature() -> None:
    settings = _credential_settings()
    service = ServiceCredentialService(settings)
    ids = _ids()
    now = datetime(2026, 12, 22, 12, 0, tzinfo=UTC)
    issued = service.issue_node_credential(
        enterprise_id=ids["enterprise_id"],
        runtime_id=ids["runtime_id"],
        owner_type="user",
        owner_id=ids["owner_id"],
        now=now,
    )
    session = AsyncMock()
    session.get = AsyncMock(return_value=None)
    claims = await service.verify_node_credential(
        session,
        issued.token,
        expected_enterprise_id=ids["enterprise_id"],
        expected_runtime_id=ids["runtime_id"],
        now=now,
    )
    assert claims.token_use == "node"
    assert str(claims.owner_id) == ids["owner_id"]

    other = _credential_settings(credential_token_audience="other-audience")
    with pytest.raises(InvalidServiceCredentialError):
        await ServiceCredentialService(other).verify_node_credential(
            session,
            issued.token,
            expected_enterprise_id=ids["enterprise_id"],
            now=now,
        )


async def test_expired_revoked_and_user_tokens_are_rejected() -> None:
    settings = _credential_settings()
    service = ServiceCredentialService(settings)
    ids = _ids()
    now = datetime(2026, 12, 22, 12, 0, tzinfo=UTC)
    issued = service.issue_run_token(
        enterprise_id=ids["enterprise_id"],
        project_id=ids["project_id"],
        runtime_id=ids["runtime_id"],
        run_id=ids["run_id"],
        agent_id=ids["agent_id"],
        project_agent_binding_id=ids["binding_id"],
        role="manager",
        scope={},
        now=now,
    )
    session = AsyncMock()
    session.get = AsyncMock(return_value=None)

    with pytest.raises(InvalidServiceCredentialError):
        await service.verify_run_token(
            session,
            issued.token,
            expected_enterprise_id=ids["enterprise_id"],
            expected_project_id=ids["project_id"],
            now=now + timedelta(seconds=settings.run_token_ttl_seconds + 1),
        )

    session.get = AsyncMock(return_value=object())
    with pytest.raises(InvalidServiceCredentialError):
        await service.verify_run_token(
            session,
            issued.token,
            expected_enterprise_id=ids["enterprise_id"],
            expected_project_id=ids["project_id"],
            now=now,
        )

    with pytest.raises(InvalidServiceCredentialError):
        await service.verify_run_token(
            session,
            "kfa_this-is-an-opaque-user-access-token",
            expected_enterprise_id=ids["enterprise_id"],
            expected_project_id=ids["project_id"],
            now=now,
        )


def test_not_after_caps_run_token_expiry() -> None:
    settings = _credential_settings()
    service = ServiceCredentialService(settings)
    ids = _ids()
    now = datetime(2026, 12, 22, 12, 0, tzinfo=UTC)
    deadline = now + timedelta(seconds=30)
    issued = service.issue_run_token(
        enterprise_id=ids["enterprise_id"],
        project_id=ids["project_id"],
        runtime_id=ids["runtime_id"],
        run_id=ids["run_id"],
        agent_id=ids["agent_id"],
        project_agent_binding_id=ids["binding_id"],
        role="worker",
        scope={},
        now=now,
        not_after=deadline,
    )
    assert issued.claims.exp == deadline


def test_registration_token_derivation_is_deterministic_and_never_returns_hash() -> None:
    settings = _credential_settings()
    token = derive_runtime_registration_token(
        settings,
        enterprise_id="enterprise-id",
        actor_id="actor-id",
        idempotency_key="idempotency-key",
    )
    same = derive_runtime_registration_token(
        settings,
        enterprise_id="enterprise-id",
        actor_id="actor-id",
        idempotency_key="idempotency-key",
    )
    other_actor = derive_runtime_registration_token(
        settings,
        enterprise_id="enterprise-id",
        actor_id="other-actor",
        idempotency_key="idempotency-key",
    )

    assert token == same
    assert token.startswith("kfrt_")
    assert token != other_actor
    assert token != registration_token_hash(token)
    assert len(registration_token_hash(token)) == 64
