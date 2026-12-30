"""A-06 service credentials: one-time registration tokens and signed claims."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Literal, cast
from uuid import UUID

from joserfc import jwt
from joserfc.errors import JoseError
from joserfc.jwk import ECKey, KeySet
from pydantic import AwareDatetime, BaseModel, ConfigDict, ValidationError
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from kyfab.core.config import Settings
from kyfab.core.ids import new_id
from kyfab.modules.iam.models import RuntimeRegistrationToken, ServiceTokenRevocation
from kyfab.modules.iam.tokens import hash_token

RuntimeOwnerType = Literal["user", "team"]
RunTokenRole = Literal["manager", "worker"]
_ALGORITHM = "ES256"
_REGISTRATION_TOKEN_PREFIX = "kfrt_"


class ServiceCredentialError(Exception):
    """Base error for credential configuration or validation failures."""


class ServiceCredentialConfigurationError(ServiceCredentialError):
    """A signing key or verifier key set is missing or malformed."""


class InvalidServiceCredentialError(ServiceCredentialError):
    """A presented credential is invalid, expired, mismatched, or revoked."""


class NodeCredentialClaims(BaseModel):
    """Signed identity claims for a Runtime node credential."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    iss: str
    aud: str
    jti: UUID
    iat: AwareDatetime
    exp: AwareDatetime
    token_use: Literal["node"]
    enterprise_id: UUID
    runtime_id: UUID
    owner_type: RuntimeOwnerType
    owner_id: UUID


class RunTokenClaims(BaseModel):
    """Signed capability claims for one Run, copied from its authorization scope."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    iss: str
    aud: str
    jti: UUID
    iat: AwareDatetime
    exp: AwareDatetime
    token_use: Literal["run"]
    enterprise_id: UUID
    project_id: UUID
    runtime_id: UUID
    run_id: UUID
    agent_id: UUID
    project_agent_binding_id: UUID
    role: RunTokenRole
    scope: dict[str, Any]


@dataclass(frozen=True, slots=True)
class IssuedNodeCredential:
    token: str
    claims: NodeCredentialClaims


@dataclass(frozen=True, slots=True)
class IssuedRunToken:
    token: str
    claims: RunTokenClaims


def _parse_verification_keys(settings: Settings) -> list[dict[str, Any]]:
    raw = settings.credential_verification_jwks.get_secret_value().strip() or "[]"
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ServiceCredentialConfigurationError(
            "credential verification key set is not valid JSON"
        ) from exc
    keys: Any = parsed.get("keys") if isinstance(parsed, dict) else parsed
    if not isinstance(keys, list) or not all(isinstance(key, dict) for key in keys):
        raise ServiceCredentialConfigurationError(
            "credential verification key set must be a JSON array of JWKs"
        )
    return cast(list[dict[str, Any]], keys)


class ServiceCredentialService:
    """Issue and verify ES256 service credentials without storing token plaintext."""

    def __init__(self, settings: Settings) -> None:
        raw_signing = settings.credential_signing_jwk.get_secret_value().strip()
        if not raw_signing:
            raise ServiceCredentialConfigurationError("credential signing JWK is not configured")
        try:
            signing_jwk = json.loads(raw_signing)
            self._signing_key = ECKey.import_key(signing_jwk)
        except (JoseError, ValueError, TypeError, KeyError) as exc:
            raise ServiceCredentialConfigurationError(
                "credential signing JWK is malformed"
            ) from exc
        kid = self._signing_key.kid
        if not kid:
            raise ServiceCredentialConfigurationError("credential signing JWK must include a kid")

        public_keys = _parse_verification_keys(settings)
        active_public = self._signing_key.as_dict(private=False)
        # The active public key is always trusted for verification; additional
        # public JWKs support key rotation after the signing key changes.
        all_public = [cast(dict[str, Any], active_public)]
        all_public.extend(key for key in public_keys if key.get("kid") != kid)
        try:
            self._key_set = KeySet.import_key_set({"keys": all_public})
        except (JoseError, ValueError, TypeError, KeyError) as exc:
            raise ServiceCredentialConfigurationError(
                "credential verification key set is malformed"
            ) from exc
        self._settings = settings

    @staticmethod
    def _now(now: datetime | None) -> datetime:
        current = now or datetime.now(UTC)
        if current.tzinfo is None:
            raise ValueError("credential timestamps must be timezone-aware")
        return current.astimezone(UTC)

    def _encode(self, claims: BaseModel) -> str:
        header = {"alg": _ALGORITHM, "kid": self._signing_key.kid}
        return jwt.encode(
            header,
            claims.model_dump(mode="json"),
            self._signing_key,
            algorithms=[_ALGORITHM],
        )

    def issue_node_credential(
        self,
        *,
        enterprise_id: str,
        runtime_id: str,
        owner_type: RuntimeOwnerType,
        owner_id: str,
        now: datetime | None = None,
        ttl_seconds: int | None = None,
    ) -> IssuedNodeCredential:
        current = self._now(now)
        ttl = ttl_seconds if ttl_seconds is not None else self._settings.node_credential_ttl_seconds
        if ttl <= 0 or ttl > self._settings.node_credential_ttl_seconds:
            raise ValueError("node credential TTL exceeds the configured maximum")
        claims = NodeCredentialClaims(
            iss=self._settings.credential_token_issuer,
            aud=self._settings.credential_token_audience,
            jti=UUID(new_id()),
            iat=current,
            exp=current + timedelta(seconds=ttl),
            token_use="node",
            enterprise_id=UUID(enterprise_id),
            runtime_id=UUID(runtime_id),
            owner_type=owner_type,
            owner_id=UUID(owner_id),
        )
        return IssuedNodeCredential(token=self._encode(claims), claims=claims)

    def issue_run_token(
        self,
        *,
        enterprise_id: str,
        project_id: str,
        runtime_id: str,
        run_id: str,
        agent_id: str,
        project_agent_binding_id: str,
        role: RunTokenRole,
        scope: dict[str, Any],
        not_after: datetime | None = None,
        now: datetime | None = None,
    ) -> IssuedRunToken:
        current = self._now(now)
        expires_at = current + timedelta(seconds=self._settings.run_token_ttl_seconds)
        if not_after is not None:
            deadline = self._now(not_after)
            if deadline <= current:
                raise ValueError("run token not_after must be in the future")
            expires_at = min(expires_at, deadline)
        claims = RunTokenClaims(
            iss=self._settings.credential_token_issuer,
            aud=self._settings.credential_token_audience,
            jti=UUID(new_id()),
            iat=current,
            exp=expires_at,
            token_use="run",
            enterprise_id=UUID(enterprise_id),
            project_id=UUID(project_id),
            runtime_id=UUID(runtime_id),
            run_id=UUID(run_id),
            agent_id=UUID(agent_id),
            project_agent_binding_id=UUID(project_agent_binding_id),
            role=role,
            scope=scope,
        )
        return IssuedRunToken(token=self._encode(claims), claims=claims)

    def _verify(
        self,
        token: str,
        model: type[NodeCredentialClaims] | type[RunTokenClaims],
        expected_token_use: str,
        now: datetime | None = None,
    ) -> Any:
        try:
            decoded = jwt.decode(token, self._key_set, algorithms=[_ALGORITHM])
            claims = model.model_validate(decoded.claims)
        except (JoseError, ValidationError, ValueError, TypeError) as exc:
            raise InvalidServiceCredentialError("service credential validation failed") from exc
        if claims.iss != self._settings.credential_token_issuer:
            raise InvalidServiceCredentialError("service credential issuer mismatch")
        if claims.aud != self._settings.credential_token_audience:
            raise InvalidServiceCredentialError("service credential audience mismatch")
        if claims.token_use != expected_token_use:
            raise InvalidServiceCredentialError("service credential use mismatch")
        current = self._now(now)
        if claims.iat > current or claims.exp <= current:
            raise InvalidServiceCredentialError("service credential is not currently valid")
        return claims

    async def verify_node_credential(
        self,
        session: AsyncSession,
        token: str,
        *,
        expected_enterprise_id: str,
        expected_runtime_id: str | None = None,
        expected_owner_type: RuntimeOwnerType | None = None,
        expected_owner_id: str | None = None,
        now: datetime | None = None,
    ) -> NodeCredentialClaims:
        claims = cast(
            NodeCredentialClaims,
            self._verify(token, NodeCredentialClaims, "node", now),
        )
        _expect("enterprise_id", str(claims.enterprise_id), expected_enterprise_id)
        if expected_runtime_id is not None:
            _expect("runtime_id", str(claims.runtime_id), expected_runtime_id)
        if expected_owner_type is not None:
            _expect("owner_type", claims.owner_type, expected_owner_type)
        if expected_owner_id is not None:
            _expect("owner_id", str(claims.owner_id), expected_owner_id)
        await self._require_not_revoked(session, claims.jti)
        return claims

    async def verify_run_token(
        self,
        session: AsyncSession,
        token: str,
        *,
        expected_enterprise_id: str,
        expected_project_id: str,
        expected_runtime_id: str | None = None,
        expected_run_id: str | None = None,
        expected_agent_id: str | None = None,
        expected_project_agent_binding_id: str | None = None,
        expected_role: RunTokenRole | None = None,
        now: datetime | None = None,
    ) -> RunTokenClaims:
        claims = cast(
            RunTokenClaims,
            self._verify(token, RunTokenClaims, "run", now),
        )
        _expect("enterprise_id", str(claims.enterprise_id), expected_enterprise_id)
        _expect("project_id", str(claims.project_id), expected_project_id)
        for field, expected in (
            ("runtime_id", expected_runtime_id),
            ("run_id", expected_run_id),
            ("agent_id", expected_agent_id),
            ("project_agent_binding_id", expected_project_agent_binding_id),
            ("role", expected_role),
        ):
            if expected is not None:
                _expect(field, str(getattr(claims, field)), expected)
        await self._require_not_revoked(session, claims.jti)
        return claims

    async def verify_run_token_scoped(
        self,
        session: AsyncSession,
        token: str,
        *,
        now: datetime | None = None,
    ) -> RunTokenClaims:
        """Verify a run token against its own claims (scope-entry form).

        Used by scope-respecting entry points (B-07 MCP tools) that
        have no caller-supplied enterprise/project to compare against:
        the token itself defines the boundary and every subsequent
        operation is checked against its claims.
        """

        return await self._verify_scope_entry(session, token, now)

    async def _verify_scope_entry(
        self,
        session: AsyncSession,
        token: str,
        now: datetime | None,
    ) -> RunTokenClaims:
        """Internal: verify a run token without expectations."""

        claims = cast(
            RunTokenClaims,
            self._verify(token, RunTokenClaims, "run", now),
        )
        await self._require_not_revoked(session, claims.jti)
        return claims

    async def _require_not_revoked(self, session: AsyncSession, jti: UUID) -> None:
        revoked = await session.get(ServiceTokenRevocation, str(jti))
        if revoked is not None:
            raise InvalidServiceCredentialError("service credential has been revoked")

    async def revoke_service_token(
        self,
        session: AsyncSession,
        claims: NodeCredentialClaims | RunTokenClaims,
        *,
        reason: str | None = None,
        now: datetime | None = None,
    ) -> None:
        """Persist a jti revocation in the caller's transaction."""

        if reason is not None and len(reason) > 200:
            raise ValueError("revocation reason is too long")
        await session.execute(
            pg_insert(ServiceTokenRevocation)
            .values(
                jti=str(claims.jti),
                enterprise_id=str(claims.enterprise_id),
                token_use=claims.token_use,
                revoked_at=self._now(now),
                reason=reason,
            )
            .on_conflict_do_nothing(index_elements=["jti"])
        )


def _expect(field: str, actual: str, expected: str) -> None:
    if actual != expected:
        raise InvalidServiceCredentialError(f"service credential {field} mismatch")


def derive_runtime_registration_token(
    settings: Settings,
    *,
    enterprise_id: str,
    actor_id: str,
    idempotency_key: str,
) -> str:
    """Derive a deterministic one-time token so idempotent replay need not store it."""

    pepper = settings.credential_token_pepper.get_secret_value()
    if not pepper:
        raise ServiceCredentialConfigurationError("credential token pepper is not configured")
    material = "\x1f".join(
        ["kyfab-runtime-registration-token", enterprise_id, actor_id, idempotency_key]
    )
    digest = hmac.new(pepper.encode("utf-8"), material.encode("utf-8"), hashlib.sha256).digest()
    return _REGISTRATION_TOKEN_PREFIX + base64.urlsafe_b64encode(digest).rstrip(b"=").decode(
        "ascii"
    )


def registration_token_hash(token: str) -> str:
    """Return the only representation persisted for a registration token."""

    return hash_token(token)


async def consume_runtime_registration_token(
    session: AsyncSession,
    token: str,
    *,
    now: datetime | None = None,
) -> RuntimeRegistrationToken:
    """Atomically consume a one-time registration token.

    The caller commits.  A missing, expired, or already-consumed token raises
    the same generic error so callers cannot probe token state.
    """

    current = now or datetime.now(UTC)
    if current.tzinfo is None:
        current = current.replace(tzinfo=UTC)
    record = await session.scalar(
        select(RuntimeRegistrationToken)
        .where(RuntimeRegistrationToken.token_hash == registration_token_hash(token))
        .with_for_update()
    )
    if record is None or record.consumed_at is not None or record.expires_at <= current:
        raise InvalidServiceCredentialError("registration token is invalid")
    record.consumed_at = current
    await session.flush()
    return record
