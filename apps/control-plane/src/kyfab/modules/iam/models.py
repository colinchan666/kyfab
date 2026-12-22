"""SQLAlchemy models for Kyfab IAM identities and OIDC sessions."""

from datetime import UTC, datetime
from typing import Any

from sqlalchemy import JSON, DateTime, ForeignKey, Index, String, UniqueConstraint, func
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column
from sqlalchemy.types import Uuid

from kyfab.core.database import Base
from kyfab.core.ids import new_id


def _utcnow() -> datetime:
    return datetime.now(UTC)


class Enterprise(Base):
    """Tenant root. The full enterprise CRUD API is owned by A-04."""

    __tablename__ = "enterprises"
    __table_args__ = {"schema": "iam"}

    id: Mapped[str] = mapped_column(Uuid(as_uuid=False), primary_key=True, default=new_id)
    name: Mapped[str] = mapped_column(String(200), nullable=False)
    slug: Mapped[str] = mapped_column(String(80), nullable=False, unique=True)
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="active")
    settings: Mapped[dict[str, Any]] = mapped_column(
        JSON().with_variant(JSONB, "postgresql"),
        nullable=False,
        default=dict,
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=_utcnow,
        server_default=func.now(),
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=_utcnow,
        onupdate=_utcnow,
        server_default=func.now(),
    )


class User(Base):
    """Enterprise-scoped business user bound to an OIDC subject."""

    __tablename__ = "users"
    __table_args__ = (
        UniqueConstraint(
            "enterprise_id",
            "oidc_issuer",
            "oidc_subject",
            name="uq_iam_users_identity",
        ),
        {"schema": "iam"},
    )

    id: Mapped[str] = mapped_column(Uuid(as_uuid=False), primary_key=True, default=new_id)
    enterprise_id: Mapped[str] = mapped_column(
        Uuid(as_uuid=False),
        ForeignKey("iam.enterprises.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    oidc_issuer: Mapped[str | None] = mapped_column(String(500), nullable=True)
    oidc_subject: Mapped[str | None] = mapped_column(String(500), nullable=True)
    email: Mapped[str] = mapped_column(String(320), nullable=False)
    display_name: Mapped[str] = mapped_column(String(200), nullable=False)
    enterprise_role: Mapped[str] = mapped_column(String(20), nullable=False, default="member")
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="active")
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=_utcnow,
        server_default=func.now(),
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=_utcnow,
        onupdate=_utcnow,
        server_default=func.now(),
    )


class Team(Base):
    """Enterprise-scoped team; teams are not nested and are not tenants."""

    __tablename__ = "teams"
    __table_args__ = (
        UniqueConstraint("enterprise_id", "slug", name="uq_iam_teams_enterprise_slug"),
        {"schema": "iam"},
    )

    id: Mapped[str] = mapped_column(Uuid(as_uuid=False), primary_key=True, default=new_id)
    enterprise_id: Mapped[str] = mapped_column(
        Uuid(as_uuid=False),
        ForeignKey("iam.enterprises.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    name: Mapped[str] = mapped_column(String(200), nullable=False)
    slug: Mapped[str] = mapped_column(String(80), nullable=False)
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="active")
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=_utcnow,
        server_default=func.now(),
    )


class TeamMembership(Base):
    """A user's role in one team."""

    __tablename__ = "team_memberships"
    __table_args__ = (
        UniqueConstraint("team_id", "user_id", name="uq_iam_team_memberships_team_user"),
        {"schema": "iam"},
    )

    id: Mapped[str] = mapped_column(Uuid(as_uuid=False), primary_key=True, default=new_id)
    enterprise_id: Mapped[str] = mapped_column(
        Uuid(as_uuid=False),
        ForeignKey("iam.enterprises.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    team_id: Mapped[str] = mapped_column(
        Uuid(as_uuid=False),
        ForeignKey("iam.teams.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    user_id: Mapped[str] = mapped_column(
        Uuid(as_uuid=False),
        ForeignKey("iam.users.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    role: Mapped[str] = mapped_column(String(20), nullable=False, default="member")
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=_utcnow,
        server_default=func.now(),
    )


class AuthTransaction(Base):
    """Short-lived, single-use OIDC authorization-code transaction."""

    __tablename__ = "auth_transactions"
    __table_args__ = {"schema": "iam"}

    id: Mapped[str] = mapped_column(Uuid(as_uuid=False), primary_key=True, default=new_id)
    enterprise_id: Mapped[str] = mapped_column(
        Uuid(as_uuid=False),
        ForeignKey("iam.enterprises.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    state_hash: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)
    nonce: Mapped[str] = mapped_column(String(200), nullable=False)
    code_verifier: Mapped[str] = mapped_column(String(300), nullable=False)
    oidc_redirect_uri: Mapped[str] = mapped_column(String(500), nullable=False)
    desktop_redirect_uri: Mapped[str] = mapped_column(String(500), nullable=False)
    client_state: Mapped[str | None] = mapped_column(String(500), nullable=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    consumed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=_utcnow,
        server_default=func.now(),
    )


class LoginTicket(Base):
    """One-time ticket carried by the desktop deep-link callback."""

    __tablename__ = "login_tickets"
    __table_args__ = {"schema": "iam"}

    id: Mapped[str] = mapped_column(Uuid(as_uuid=False), primary_key=True, default=new_id)
    ticket_hash: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)
    enterprise_id: Mapped[str] = mapped_column(
        Uuid(as_uuid=False),
        ForeignKey("iam.enterprises.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    user_id: Mapped[str] = mapped_column(
        Uuid(as_uuid=False),
        ForeignKey("iam.users.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    consumed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=_utcnow,
        server_default=func.now(),
    )


class AuthSession(Base):
    """Opaque control-plane session with hashed access and refresh tokens."""

    __tablename__ = "auth_sessions"
    __table_args__ = {"schema": "iam"}

    id: Mapped[str] = mapped_column(Uuid(as_uuid=False), primary_key=True, default=new_id)
    enterprise_id: Mapped[str] = mapped_column(
        Uuid(as_uuid=False),
        ForeignKey("iam.enterprises.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    user_id: Mapped[str] = mapped_column(
        Uuid(as_uuid=False),
        ForeignKey("iam.users.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    access_token_hash: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)
    refresh_token_hash: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)
    access_expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    refresh_expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=_utcnow,
        server_default=func.now(),
    )
    rotated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class RuntimeRegistrationToken(Base):
    """A short-lived, single-use secret for an agent node registration handshake."""

    __tablename__ = "runtime_registration_tokens"
    __table_args__ = (
        Index(
            "ix_iam_runtime_registration_tokens_enterprise_created",
            "enterprise_id",
            "created_at",
        ),
        Index("ix_iam_runtime_registration_tokens_expires_at", "expires_at"),
        {"schema": "iam"},
    )

    id: Mapped[str] = mapped_column(Uuid(as_uuid=False), primary_key=True, default=new_id)
    enterprise_id: Mapped[str] = mapped_column(
        Uuid(as_uuid=False),
        ForeignKey("iam.enterprises.id", ondelete="CASCADE"),
        nullable=False,
    )
    owner_type: Mapped[str] = mapped_column(String(20), nullable=False)
    owner_id: Mapped[str] = mapped_column(Uuid(as_uuid=False), nullable=False)
    token_hash: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)
    created_by_user_id: Mapped[str] = mapped_column(Uuid(as_uuid=False), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=_utcnow,
        server_default=func.now(),
    )
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    consumed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class ServiceTokenRevocation(Base):
    """A revoked node credential or Run Token, keyed by its jti."""

    __tablename__ = "service_token_revocations"
    __table_args__ = {"schema": "iam"}

    jti: Mapped[str] = mapped_column(Uuid(as_uuid=False), primary_key=True)
    enterprise_id: Mapped[str] = mapped_column(
        Uuid(as_uuid=False),
        ForeignKey("iam.enterprises.id", ondelete="CASCADE"),
        nullable=False,
    )
    token_use: Mapped[str] = mapped_column(String(20), nullable=False)
    revoked_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=_utcnow,
        server_default=func.now(),
    )
    reason: Mapped[str | None] = mapped_column(String(200), nullable=True)
