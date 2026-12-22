"""OIDC authorization-code + PKCE client and ID-token validation."""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass
from typing import Any, cast

import httpx
from authlib.integrations.httpx_client import AsyncOAuth2Client
from joserfc import jwt
from joserfc.errors import InvalidKeyIdError, JoseError
from joserfc.jwk import KeySet
from joserfc.jwt import JWTClaimsRegistry

from kyfab.core.config import Settings

logger = logging.getLogger(__name__)

_ALLOWED_ID_TOKEN_ALGORITHMS = (
    "RS256",
    "RS384",
    "RS512",
    "PS256",
    "PS384",
    "PS512",
    "ES256",
    "ES384",
    "ES512",
    "EdDSA",
)


class OIDCError(Exception):
    """Base class for safe, user-facing OIDC failures."""


class OIDCNotConfiguredError(OIDCError):
    """The deployment did not configure an OIDC provider."""


class OIDCUnavailableError(OIDCError):
    """Discovery, key lookup, or the token endpoint failed."""


class OIDCInvalidTokenError(OIDCError):
    """The provider returned an ID token that did not pass validation."""


@dataclass(frozen=True, slots=True)
class OIDCIdentity:
    """The validated claims needed to bind an OIDC identity to a user."""

    issuer: str
    subject: str
    email: str | None
    email_verified: bool
    display_name: str | None


class OIDCClient:
    """Small OIDC client that never exposes provider tokens to callers."""

    def __init__(
        self,
        settings: Settings,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._settings = settings
        self._transport = transport
        self._metadata_cache: tuple[float, dict[str, Any]] | None = None
        self._jwks_cache: tuple[str, float, dict[str, Any]] | None = None
        self._metadata_lock = asyncio.Lock()
        self._jwks_lock = asyncio.Lock()

    def _require_configuration(self) -> None:
        if not self._settings.oidc_is_configured:
            raise OIDCNotConfiguredError("OIDC is not configured")

    async def _fetch_metadata(self) -> dict[str, Any]:
        self._require_configuration()
        ttl = self._settings.oidc_metadata_cache_ttl_seconds
        if ttl > 0:
            cached = self._metadata_cache
            if cached is not None and cached[0] > time.monotonic():
                return cached[1]

        async with self._metadata_lock:
            if ttl > 0:
                cached = self._metadata_cache
                if cached is not None and cached[0] > time.monotonic():
                    return cached[1]
            try:
                async with httpx.AsyncClient(
                    timeout=self._settings.oidc_http_timeout_seconds,
                    transport=self._transport,
                ) as client:
                    response = await client.get(self._settings.oidc_discovery_endpoint)
                    response.raise_for_status()
                    read = response.json()
            except (httpx.HTTPError, ValueError) as exc:
                raise OIDCUnavailableError("OIDC discovery failed") from exc

            if not isinstance(read, dict):
                raise OIDCUnavailableError("OIDC discovery returned invalid metadata")
            metadata = cast(dict[str, Any], read)

            if metadata.get("issuer") != self._settings.oidc_issuer:
                raise OIDCUnavailableError("OIDC discovery issuer does not match configuration")
            for key in ("authorization_endpoint", "token_endpoint", "jwks_uri"):
                if not isinstance(metadata.get(key), str) or not metadata[key]:
                    raise OIDCUnavailableError(f"OIDC discovery is missing {key}")
            response_types = metadata.get("response_types_supported")
            if not isinstance(response_types, list) or "code" not in response_types:
                raise OIDCUnavailableError(
                    "OIDC provider does not advertise authorization code flow"
                )
            methods = metadata.get("code_challenge_methods_supported")
            if not isinstance(methods, list) or "S256" not in methods:
                raise OIDCUnavailableError("OIDC provider does not advertise PKCE S256 support")
            if ttl > 0:
                self._metadata_cache = (time.monotonic() + ttl, metadata)
            return metadata

    async def _fetch_jwks(
        self,
        metadata: dict[str, Any],
        *,
        force: bool = False,
    ) -> dict[str, Any]:
        jwks_uri = metadata["jwks_uri"]
        if not isinstance(jwks_uri, str):
            raise OIDCUnavailableError("OIDC provider has an invalid JWKS URI")
        ttl = self._settings.oidc_jwks_cache_ttl_seconds
        if not force and ttl > 0:
            cached = self._jwks_cache
            if cached is not None and cached[0] == jwks_uri and cached[1] > time.monotonic():
                return cached[2]

        async with self._jwks_lock:
            if not force and ttl > 0:
                cached = self._jwks_cache
                if cached is not None and cached[0] == jwks_uri and cached[1] > time.monotonic():
                    return cached[2]
            try:
                async with httpx.AsyncClient(
                    timeout=self._settings.oidc_http_timeout_seconds,
                    transport=self._transport,
                ) as client:
                    response = await client.get(jwks_uri)
                    response.raise_for_status()
                    read = response.json()
            except (httpx.HTTPError, ValueError) as exc:
                raise OIDCUnavailableError("OIDC JWKS lookup failed") from exc
            if not isinstance(read, dict) or not isinstance(read.get("keys"), list):
                raise OIDCUnavailableError("OIDC provider returned invalid JWKS")
            jwks = cast(dict[str, Any], read)
            if ttl > 0:
                self._jwks_cache = (jwks_uri, time.monotonic() + ttl, jwks)
            return jwks

    async def build_authorization_url(
        self,
        *,
        state: str,
        nonce: str,
        code_verifier: str,
        redirect_uri: str,
        scopes: str,
    ) -> str:
        """Return the provider authorization URL with PKCE S256 parameters."""

        metadata = await self._fetch_metadata()
        authorization_endpoint = metadata["authorization_endpoint"]
        if not isinstance(authorization_endpoint, str):
            raise OIDCUnavailableError("OIDC provider has an invalid authorization endpoint")
        async with AsyncOAuth2Client(
            client_id=self._settings.oidc_client_id,
            client_secret=self._settings.oidc_client_secret.get_secret_value() or None,
            scope=scopes,
            redirect_uri=redirect_uri,
            code_challenge_method="S256",
            timeout=self._settings.oidc_http_timeout_seconds,
            transport=self._transport,
        ) as client:
            url, _ = client.create_authorization_url(
                authorization_endpoint,
                state=state,
                code_verifier=code_verifier,
                nonce=nonce,
            )
        return str(url)

    async def exchange_code(
        self,
        *,
        code: str,
        code_verifier: str,
        redirect_uri: str,
        nonce: str,
    ) -> OIDCIdentity:
        """Exchange a one-time code and validate the provider-issued ID token."""

        metadata = await self._fetch_metadata()
        token_endpoint = metadata["token_endpoint"]
        if not isinstance(token_endpoint, str):
            raise OIDCUnavailableError("OIDC provider has an invalid token endpoint")
        try:
            async with AsyncOAuth2Client(
                client_id=self._settings.oidc_client_id,
                client_secret=self._settings.oidc_client_secret.get_secret_value() or None,
                scope=self._settings.oidc_scopes,
                redirect_uri=redirect_uri,
                code_challenge_method="S256",
                timeout=self._settings.oidc_http_timeout_seconds,
                transport=self._transport,
            ) as client:
                token = await client.fetch_token(
                    token_endpoint,
                    code=code,
                    code_verifier=code_verifier,
                    redirect_uri=redirect_uri,
                )
        except Exception as exc:  # Authlib raises several provider-specific errors.
            logger.warning("OIDC token exchange failed type=%s", type(exc).__name__)
            raise OIDCUnavailableError("OIDC token exchange failed") from exc

        id_token = token.get("id_token")
        if not isinstance(id_token, str) or not id_token:
            raise OIDCInvalidTokenError("OIDC provider did not return an ID token")
        jwks = await self._fetch_jwks(metadata)
        try:
            return self._validate_id_token(id_token, jwks, nonce=nonce)
        except OIDCInvalidTokenError as exc:
            # A cached JWKS may predate a provider key rotation. Refresh once
            # for an unknown key id, then accept a normal validation failure.
            if not isinstance(exc.__cause__, InvalidKeyIdError):
                raise
            jwks = await self._fetch_jwks(metadata, force=True)
            return self._validate_id_token(id_token, jwks, nonce=nonce)

    def _validate_id_token(
        self,
        id_token: str,
        jwks: dict[str, Any],
        *,
        nonce: str,
    ) -> OIDCIdentity:
        try:
            key_set = KeySet.import_key_set(cast(Any, jwks))
            decoded = jwt.decode(
                id_token,
                key_set,
                algorithms=list(_ALLOWED_ID_TOKEN_ALGORITHMS),
            )
            claims = decoded.claims
            registry = JWTClaimsRegistry(
                leeway=self._settings.oidc_clock_skew_seconds,
                iss={"essential": True, "value": self._settings.oidc_issuer},
                aud={"essential": True, "value": self._settings.oidc_client_id},
                nonce={"essential": True, "value": nonce},
                exp={"essential": True},
                iat={"essential": True},
                sub={"essential": True},
            )
            registry.validate(claims)
        except (JoseError, ValueError, KeyError, TypeError) as exc:
            raise OIDCInvalidTokenError("OIDC ID token validation failed") from exc

        subject = claims.get("sub")
        if not isinstance(subject, str) or not subject:
            raise OIDCInvalidTokenError("OIDC ID token has no subject")
        if len(subject) > 500:
            raise OIDCInvalidTokenError("OIDC ID token subject is too long")

        azp = claims.get("azp")
        if azp is not None and azp != self._settings.oidc_client_id:
            raise OIDCInvalidTokenError("OIDC ID token is authorized for another client")
        audience = claims.get("aud")
        if (
            isinstance(audience, list)
            and len(audience) > 1
            and azp != self._settings.oidc_client_id
        ):
            raise OIDCInvalidTokenError("OIDC ID token has an invalid authorized party")

        email = claims.get("email")
        normalized_email = (
            email.strip().lower() if isinstance(email, str) and email.strip() else None
        )
        if normalized_email is not None and len(normalized_email) > 320:
            raise OIDCInvalidTokenError("OIDC ID token email is too long")
        display_name = claims.get("name")
        normalized_name = (
            display_name.strip() if isinstance(display_name, str) and display_name.strip() else None
        )
        return OIDCIdentity(
            issuer=self._settings.oidc_issuer,
            subject=subject,
            email=normalized_email,
            email_verified=claims.get("email_verified") is True,
            display_name=normalized_name,
        )
