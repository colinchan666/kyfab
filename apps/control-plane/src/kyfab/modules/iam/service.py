"""A-03 OIDC login, user provisioning, and opaque session lifecycle."""

import logging
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import cast
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from redis.exceptions import RedisError
from sqlalchemy import and_, delete, or_, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from kyfab.api.errors import AppError
from kyfab.core.cache import Cache
from kyfab.core.config import Settings
from kyfab.core.ids import new_id
from kyfab.modules.iam.models import (
    AuthSession,
    AuthTransaction,
    Enterprise,
    LoginTicket,
    User,
)
from kyfab.modules.iam.oidc import (
    OIDCClient,
    OIDCError,
    OIDCIdentity,
    OIDCInvalidTokenError,
    OIDCNotConfiguredError,
)
from kyfab.modules.iam.tokens import (
    hash_token,
    new_code_verifier,
    new_opaque_token,
)

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class LoginStart:
    """The browser URL and expiry for a newly created login transaction."""

    authorization_url: str
    expires_at: datetime


@dataclass(frozen=True, slots=True)
class TokenBundle:
    """Tokens returned to the desktop client after exchange or refresh."""

    access_token: str
    refresh_token: str
    token_type: str
    expires_in: int
    refresh_expires_in: int


@dataclass(frozen=True, slots=True)
class AuthPrincipal:
    """Authenticated control-plane principal resolved from a bearer token."""

    session_id: str
    user_id: str
    enterprise_id: str
    enterprise_role: str
    email: str
    display_name: str
    enterprise_name: str
    enterprise_slug: str


class AuthService:
    """Transactional service for OIDC login and session issuance."""

    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        settings: Settings,
        oidc_client: OIDCClient,
        cache: Cache,
    ) -> None:
        self._session_factory = session_factory
        self._settings = settings
        self._oidc = oidc_client
        self._cache = cache

    async def start_oidc_login(
        self,
        *,
        enterprise_slug: str,
        client_state: str,
        client_ip: str,
    ) -> LoginStart:
        """Create a one-time login transaction and return the provider URL."""

        if not self._settings.oidc_is_configured:
            raise AppError(
                "oidc_not_configured",
                "OIDC login is not configured",
                status_code=503,
            )
        await self._enforce_login_start_rate_limit(client_ip, enterprise_slug)
        now = _utcnow()
        async with self._session_factory() as session:
            enterprise = await self._get_active_enterprise(session, enterprise_slug)
            await self._purge_expired_auth_state(session, now)
            enterprise_id = enterprise.id
            await session.commit()

        state = new_opaque_token()
        nonce = new_opaque_token()
        code_verifier = new_code_verifier()
        expires_at = now + timedelta(seconds=self._settings.auth_login_transaction_ttl_seconds)
        try:
            authorization_url = await self._oidc.build_authorization_url(
                state=state,
                nonce=nonce,
                code_verifier=code_verifier,
                redirect_uri=self._settings.oidc_redirect_uri,
                scopes=self._settings.oidc_scopes,
            )
        except OIDCError as exc:
            raise self._oidc_error(exc) from exc

        async with self._session_factory() as session:
            session.add(
                AuthTransaction(
                    id=new_id(),
                    enterprise_id=enterprise_id,
                    state_hash=hash_token(state),
                    nonce=nonce,
                    code_verifier=code_verifier,
                    oidc_redirect_uri=self._settings.oidc_redirect_uri,
                    desktop_redirect_uri=self._settings.oidc_desktop_redirect_uri,
                    client_state=client_state,
                    expires_at=expires_at,
                )
            )
            await session.commit()
        return LoginStart(authorization_url=authorization_url, expires_at=expires_at)

    async def complete_oidc_callback(self, *, code: str, state: str) -> str:
        """Consume the state, exchange the code, bind the user, and issue a ticket."""

        now = _utcnow()
        async with self._session_factory() as session:
            transaction = await session.scalar(
                select(AuthTransaction)
                .where(AuthTransaction.state_hash == hash_token(state))
                .with_for_update()
            )
            if (
                transaction is None
                or transaction.consumed_at is not None
                or _is_expired(transaction.expires_at, now)
            ):
                raise AppError(
                    "invalid_login_state",
                    "Login state is invalid or expired",
                    status_code=400,
                )
            transaction.consumed_at = now
            await session.commit()
            transaction_data = (
                transaction.enterprise_id,
                transaction.nonce,
                transaction.code_verifier,
                transaction.oidc_redirect_uri,
                transaction.desktop_redirect_uri,
                transaction.client_state,
            )

        enterprise_id, nonce, code_verifier, oidc_redirect_uri, deep_link, client_state = (
            transaction_data
        )
        try:
            identity = await self._oidc.exchange_code(
                code=code,
                code_verifier=code_verifier,
                redirect_uri=oidc_redirect_uri,
                nonce=nonce,
            )
        except OIDCError as exc:
            raise self._oidc_error(exc) from exc

        async with self._session_factory() as session:
            enterprise = await session.get(Enterprise, enterprise_id)
            if enterprise is None:
                raise AppError("enterprise_not_found", "Enterprise not found", status_code=404)
            if enterprise.status != "active":
                raise AppError(
                    "enterprise_disabled",
                    "Enterprise is not active",
                    status_code=403,
                )
            user = await self._resolve_user(session, enterprise, identity)
            ticket_value = new_opaque_token("kft_")
            session.add(
                LoginTicket(
                    id=new_id(),
                    ticket_hash=hash_token(ticket_value),
                    enterprise_id=enterprise.id,
                    user_id=user.id,
                    expires_at=now
                    + timedelta(seconds=self._settings.auth_login_ticket_ttl_seconds),
                )
            )
            await session.commit()

        return _build_deep_link(
            deep_link,
            ticket=ticket_value,
            client_state=client_state,
        )

    async def exchange_login_ticket(self, ticket: str) -> TokenBundle:
        """Consume a one-time deep-link ticket and create a session."""

        now = _utcnow()
        async with self._session_factory() as session:
            stored = await session.scalar(
                select(LoginTicket)
                .where(LoginTicket.ticket_hash == hash_token(ticket))
                .with_for_update()
            )
            if (
                stored is None
                or stored.consumed_at is not None
                or _is_expired(stored.expires_at, now)
            ):
                raise AppError(
                    "invalid_login_ticket",
                    "Login ticket is invalid or expired",
                    status_code=400,
                )
            stored.consumed_at = now
            user = await session.get(User, stored.user_id)
            enterprise = await session.get(Enterprise, stored.enterprise_id)
            await _require_active_identity(user, enterprise)
            assert user is not None
            assert enterprise is not None
            token_bundle = self._issue_tokens(session, user, enterprise, now)
            await session.commit()
        return token_bundle

    async def refresh_session(self, refresh_token: str) -> TokenBundle:
        """Rotate both opaque tokens after checking the refresh token."""

        now = _utcnow()
        async with self._session_factory() as session:
            stored = await session.scalar(
                select(AuthSession)
                .where(AuthSession.refresh_token_hash == hash_token(refresh_token))
                .with_for_update()
            )
            if (
                stored is None
                or stored.revoked_at is not None
                or _is_expired(stored.refresh_expires_at, now)
            ):
                raise AppError(
                    "unauthenticated",
                    "Refresh token is invalid or expired",
                    status_code=401,
                )
            user = await session.get(User, stored.user_id)
            enterprise = await session.get(Enterprise, stored.enterprise_id)
            await _require_active_identity(user, enterprise)
            assert user is not None
            assert enterprise is not None
            tokens = self._new_tokens(now)
            stored.access_token_hash = hash_token(tokens.access_token)
            stored.refresh_token_hash = hash_token(tokens.refresh_token)
            stored.access_expires_at = now + timedelta(
                seconds=self._settings.auth_access_token_ttl_seconds
            )
            stored.refresh_expires_at = now + timedelta(
                seconds=self._settings.auth_refresh_token_ttl_seconds
            )
            stored.rotated_at = now
            await session.commit()
        return tokens

    async def authenticate_access_token(self, access_token: str) -> AuthPrincipal:
        """Resolve a bearer access token to an active user/enterprise principal."""

        now = _utcnow()
        async with self._session_factory() as session:
            stored = await session.scalar(
                select(AuthSession).where(AuthSession.access_token_hash == hash_token(access_token))
            )
            if (
                stored is None
                or stored.revoked_at is not None
                or _is_expired(stored.access_expires_at, now)
            ):
                raise AppError(
                    "unauthenticated",
                    "Authentication is required",
                    status_code=401,
                )
            user = await session.get(User, stored.user_id)
            enterprise = await session.get(Enterprise, stored.enterprise_id)
            if (
                user is None
                or enterprise is None
                or user.status != "active"
                or enterprise.status != "active"
                or user.enterprise_id != enterprise.id
            ):
                raise AppError(
                    "unauthenticated",
                    "Authentication is required",
                    status_code=401,
                )
            return AuthPrincipal(
                session_id=stored.id,
                user_id=user.id,
                enterprise_id=enterprise.id,
                enterprise_role=user.enterprise_role,
                email=user.email,
                display_name=user.display_name,
                enterprise_name=enterprise.name,
                enterprise_slug=enterprise.slug,
            )

    async def logout(self, session_id: str) -> None:
        """Revoke the current session; repeated logout is idempotent."""

        async with self._session_factory() as session:
            stored = await session.get(AuthSession, session_id)
            if stored is None:
                return
            if stored.revoked_at is None:
                stored.revoked_at = _utcnow()
                await session.commit()

    async def _enforce_login_start_rate_limit(self, client_ip: str, enterprise_slug: str) -> None:
        """Limit unauthenticated login-start attempts per client IP and enterprise."""

        key = f"kyfab:auth:login-start:{client_ip}:{enterprise_slug}"
        try:
            allowed = await self._cache.consume_rate_limit(
                key,
                limit=self._settings.auth_login_start_rate_limit,
                window_seconds=self._settings.auth_login_start_rate_window_seconds,
            )
        except RedisError as exc:
            logger.warning(
                "OIDC login-start rate limiter unavailable type=%s",
                type(exc).__name__,
            )
            raise AppError(
                "dependency_unavailable",
                "Login rate limiter is unavailable",
                status_code=503,
            ) from exc
        if not allowed:
            raise AppError(
                "rate_limited",
                "Too many login attempts; retry later",
                status_code=429,
                details={
                    "retry_after_seconds": self._settings.auth_login_start_rate_window_seconds,
                },
            )

    async def _purge_expired_auth_state(self, session: AsyncSession, now: datetime) -> None:
        """Remove expired login state and dead sessions during a login start."""

        await session.execute(delete(AuthTransaction).where(AuthTransaction.expires_at <= now))
        await session.execute(delete(LoginTicket).where(LoginTicket.expires_at <= now))
        await session.execute(
            delete(AuthSession).where(
                or_(
                    AuthSession.revoked_at.is_not(None),
                    and_(
                        AuthSession.refresh_expires_at <= now,
                        AuthSession.access_expires_at <= now,
                    ),
                )
            )
        )

    async def _get_active_enterprise(self, session: AsyncSession, slug: str) -> Enterprise:
        enterprise = await session.scalar(select(Enterprise).where(Enterprise.slug == slug))
        if enterprise is None:
            raise AppError("enterprise_not_found", "Enterprise not found", status_code=404)
        if enterprise.status != "active":
            raise AppError(
                "enterprise_disabled",
                "Enterprise is not active",
                status_code=403,
            )
        return enterprise

    async def _find_identity_user(
        self,
        session: AsyncSession,
        enterprise: Enterprise,
        identity: OIDCIdentity,
    ) -> User | None:
        return await session.scalar(
            select(User).where(
                User.enterprise_id == enterprise.id,
                User.oidc_issuer == identity.issuer,
                User.oidc_subject == identity.subject,
            )
        )

    async def _resolve_user(
        self,
        session: AsyncSession,
        enterprise: Enterprise,
        identity: OIDCIdentity,
    ) -> User:
        user = await self._find_identity_user(session, enterprise, identity)
        if user is not None:
            if user.status != "active":
                raise AppError(
                    "account_disabled",
                    "Account is not active",
                    status_code=403,
                )
            return user

        if not identity.email or not identity.email_verified:
            raise AppError(
                "account_not_provisioned",
                "No account is provisioned for this identity",
                status_code=403,
            )
        if not _provisioning_allowed(enterprise, identity):
            raise AppError(
                "account_not_provisioned",
                "No account is provisioned for this identity",
                status_code=403,
            )

        now = _utcnow()
        inserted = await session.scalar(
            pg_insert(User)
            .values(
                id=new_id(),
                enterprise_id=enterprise.id,
                oidc_issuer=identity.issuer,
                oidc_subject=identity.subject,
                email=identity.email,
                display_name=_display_name_for(identity),
                enterprise_role="member",
                status="active",
                created_at=now,
                updated_at=now,
            )
            .on_conflict_do_nothing(index_elements=["enterprise_id", "oidc_issuer", "oidc_subject"])
            .returning(User)
        )
        if inserted is not None:
            return cast(User, inserted)

        # Another callback provisioned the same identity concurrently. The
        # unique constraint selected one winner; use its row instead of
        # failing the losing login with an IntegrityError.
        user = await self._find_identity_user(session, enterprise, identity)
        if user is None:
            raise AppError(
                "account_not_provisioned",
                "No account is provisioned for this identity",
                status_code=403,
            )
        if user.status != "active":
            raise AppError(
                "account_disabled",
                "Account is not active",
                status_code=403,
            )
        return user

    def _new_tokens(self, now: datetime) -> TokenBundle:
        access_token = new_opaque_token("kfa_")
        refresh_token = new_opaque_token("kfr_")
        return TokenBundle(
            access_token=access_token,
            refresh_token=refresh_token,
            token_type="Bearer",
            expires_in=self._settings.auth_access_token_ttl_seconds,
            refresh_expires_in=self._settings.auth_refresh_token_ttl_seconds,
        )

    def _issue_tokens(
        self,
        session: AsyncSession,
        user: User,
        enterprise: Enterprise,
        now: datetime,
    ) -> TokenBundle:
        tokens = self._new_tokens(now)
        session.add(
            AuthSession(
                id=new_id(),
                enterprise_id=enterprise.id,
                user_id=user.id,
                access_token_hash=hash_token(tokens.access_token),
                refresh_token_hash=hash_token(tokens.refresh_token),
                access_expires_at=now
                + timedelta(seconds=self._settings.auth_access_token_ttl_seconds),
                refresh_expires_at=now
                + timedelta(seconds=self._settings.auth_refresh_token_ttl_seconds),
            )
        )
        return tokens

    def _oidc_error(self, exc: OIDCError) -> AppError:
        if isinstance(exc, OIDCNotConfiguredError):
            return AppError(
                "oidc_not_configured",
                "OIDC login is not configured",
                status_code=503,
            )
        if isinstance(exc, OIDCInvalidTokenError):
            return AppError(
                "oidc_token_invalid",
                "OIDC identity token validation failed",
                status_code=401,
            )
        return AppError(
            "oidc_unavailable",
            "OIDC provider is unavailable",
            status_code=503,
        )


async def _require_active_identity(
    user: User | None,
    enterprise: Enterprise | None,
) -> None:
    if (
        user is None
        or enterprise is None
        or user.status != "active"
        or enterprise.status != "active"
        or user.enterprise_id != enterprise.id
    ):
        raise AppError(
            "account_unavailable",
            "Account or enterprise is not active",
            status_code=403,
        )


def _provisioning_allowed(enterprise: Enterprise, identity: OIDCIdentity) -> bool:
    if not identity.email or not identity.email_verified:
        return False
    sso = enterprise.settings.get("sso") if isinstance(enterprise.settings, dict) else None
    if not isinstance(sso, dict) or sso.get("auto_provision", True) is not True:
        return False
    _, separator, domain = identity.email.rpartition("@")
    if not separator or not domain:
        return False
    allowed = sso.get("allowed_email_domains")
    if not isinstance(allowed, list):
        return False
    return domain in {
        item.strip().lower() for item in allowed if isinstance(item, str) and item.strip()
    }


def _display_name_for(identity: OIDCIdentity) -> str:
    candidate = identity.display_name or identity.email or identity.subject
    return candidate[:200]


def _build_deep_link(base_uri: str, *, ticket: str, client_state: str | None) -> str:
    parts = urlsplit(base_uri)
    if not parts.scheme:
        raise AppError(
            "oidc_configuration_invalid",
            "Desktop redirect URI is invalid",
            status_code=500,
        )
    query = dict(parse_qsl(parts.query, keep_blank_values=True))
    query["ticket"] = ticket
    if client_state is not None:
        query["client_state"] = client_state
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(query), parts.fragment))


def _utcnow() -> datetime:
    return datetime.now(UTC)


def _is_expired(value: datetime, now: datetime) -> bool:
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    return value <= now
