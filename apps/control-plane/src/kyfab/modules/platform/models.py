"""A-owned platform records used by IAM governance endpoints."""

from datetime import UTC, datetime
from typing import Any

from sqlalchemy import (
    JSON,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    func,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column
from sqlalchemy.types import Uuid

from kyfab.core.database import Base
from kyfab.core.ids import new_id


def _utcnow() -> datetime:
    return datetime.now(UTC)


class AuditEvent(Base):
    """Append-only enterprise governance audit row."""

    __tablename__ = "audit_events"
    __table_args__ = (
        Index("ix_platform_audit_events_enterprise_occurred", "enterprise_id", "occurred_at"),
        {"schema": "platform"},
    )

    id: Mapped[str] = mapped_column(Uuid(as_uuid=False), primary_key=True, default=new_id)
    enterprise_id: Mapped[str] = mapped_column(
        Uuid(as_uuid=False),
        ForeignKey("iam.enterprises.id", ondelete="CASCADE"),
        nullable=False,
    )
    team_id: Mapped[str | None] = mapped_column(Uuid(as_uuid=False), nullable=True)
    project_id: Mapped[str | None] = mapped_column(Uuid(as_uuid=False), nullable=True)
    actor_type: Mapped[str] = mapped_column(String(20), nullable=False)
    actor_id: Mapped[str] = mapped_column(String(200), nullable=False)
    action: Mapped[str] = mapped_column(String(100), nullable=False)
    resource_type: Mapped[str] = mapped_column(String(60), nullable=False)
    resource_id: Mapped[str] = mapped_column(String(200), nullable=False)
    result: Mapped[str] = mapped_column(String(20), nullable=False)
    metadata_: Mapped[dict[str, Any]] = mapped_column(
        "metadata",
        JSON().with_variant(JSONB, "postgresql"),
        nullable=False,
        default=dict,
    )
    occurred_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=_utcnow,
        server_default=func.now(),
    )


class OutboxEvent(Base):
    """An event written in the same transaction as the state change that caused it."""

    __tablename__ = "outbox_events"
    __table_args__ = (
        Index("ix_platform_outbox_events_pending", "published_at", "occurred_at", "id"),
        CheckConstraint(
            "(actor_type IS NULL AND actor_id IS NULL) OR ("
            "actor_type IS NOT NULL AND actor_id IS NOT NULL "
            "AND actor_id <> '' AND actor_type IN ('user', 'agent', 'system'))",
            name="ck_platform_outbox_events_actor_pair",
        ),
        {"schema": "platform"},
    )

    id: Mapped[str] = mapped_column(Uuid(as_uuid=False), primary_key=True, default=new_id)
    enterprise_id: Mapped[str] = mapped_column(
        Uuid(as_uuid=False),
        ForeignKey("iam.enterprises.id", ondelete="CASCADE"),
        nullable=False,
    )
    aggregate_type: Mapped[str] = mapped_column(String(80), nullable=False)
    aggregate_id: Mapped[str] = mapped_column(String(200), nullable=False)
    type: Mapped[str] = mapped_column(String(100), nullable=False)
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    actor_type: Mapped[str | None] = mapped_column(String(20), nullable=True)
    actor_id: Mapped[str | None] = mapped_column(String(200), nullable=True)
    payload: Mapped[dict[str, Any]] = mapped_column(
        JSON().with_variant(JSONB, "postgresql"),
        nullable=False,
        default=dict,
    )
    occurred_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=_utcnow,
        server_default=func.now(),
    )
    published_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)


class Notification(Base):
    """A current-user inbox notification, a projection of a domain event."""

    __tablename__ = "notifications"
    __table_args__ = (
        UniqueConstraint(
            "enterprise_id",
            "user_id",
            "dedupe_key",
            name="uq_platform_notifications_user_dedupe",
        ),
        Index(
            "ix_platform_notifications_inbox",
            "enterprise_id",
            "user_id",
            "read_at",
            "created_at",
            "id",
        ),
        Index("ix_platform_notifications_source_event", "source_event_id"),
        {"schema": "platform"},
    )

    id: Mapped[str] = mapped_column(Uuid(as_uuid=False), primary_key=True, default=new_id)
    enterprise_id: Mapped[str] = mapped_column(
        Uuid(as_uuid=False),
        ForeignKey("iam.enterprises.id", ondelete="CASCADE"),
        nullable=False,
    )
    user_id: Mapped[str] = mapped_column(
        Uuid(as_uuid=False),
        ForeignKey("iam.users.id", ondelete="CASCADE"),
        nullable=False,
    )
    type: Mapped[str] = mapped_column(String(100), nullable=False)
    payload: Mapped[dict[str, Any]] = mapped_column(
        JSON().with_variant(JSONB, "postgresql"),
        nullable=False,
        default=dict,
    )
    dedupe_key: Mapped[str | None] = mapped_column(String(255), nullable=True)
    source_event_id: Mapped[str | None] = mapped_column(Uuid(as_uuid=False), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=_utcnow,
        server_default=func.now(),
    )
    read_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class OutboxCheckpoint(Base):
    """Per-consumer cursor over the append-only outbox."""

    __tablename__ = "outbox_checkpoints"
    __table_args__ = {"schema": "platform"}

    name: Mapped[str] = mapped_column(String(100), primary_key=True)
    last_event_id: Mapped[str | None] = mapped_column(Uuid(as_uuid=False), nullable=True)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=_utcnow,
        onupdate=_utcnow,
        server_default=func.now(),
    )


class QuotaPolicy(Base):
    """An explicit quota-policy override at enterprise, team, or user scope."""

    __tablename__ = "quota_policies"
    __table_args__ = (
        UniqueConstraint(
            "enterprise_id",
            "scope_type",
            "scope_id",
            "key",
            name="uq_platform_quota_policies_scope_key",
        ),
        Index(
            "ix_platform_quota_policies_enterprise_scope", "enterprise_id", "scope_type", "scope_id"
        ),
        {"schema": "platform"},
    )

    id: Mapped[str] = mapped_column(Uuid(as_uuid=False), primary_key=True, default=new_id)
    enterprise_id: Mapped[str] = mapped_column(
        Uuid(as_uuid=False),
        ForeignKey("iam.enterprises.id", ondelete="CASCADE"),
        nullable=False,
    )
    scope_type: Mapped[str] = mapped_column(String(20), nullable=False)
    scope_id: Mapped[str] = mapped_column(Uuid(as_uuid=False), nullable=False)
    key: Mapped[str] = mapped_column(String(120), nullable=False)
    value: Mapped[int] = mapped_column(Integer, nullable=False)
    updated_by_user_id: Mapped[str] = mapped_column(Uuid(as_uuid=False), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=_utcnow,
        onupdate=_utcnow,
        server_default=func.now(),
    )


class IdempotencyKey(Base):
    """Stored result for one scoped ``Idempotency-Key``."""

    __tablename__ = "idempotency_keys"
    __table_args__ = (
        UniqueConstraint(
            "enterprise_id",
            "actor_type",
            "actor_id",
            "scope",
            "key",
            name="uq_platform_idempotency_actor_scope_key",
        ),
        Index("ix_platform_idempotency_expires_at", "expires_at"),
        {"schema": "platform"},
    )

    id: Mapped[str] = mapped_column(Uuid(as_uuid=False), primary_key=True, default=new_id)
    enterprise_id: Mapped[str] = mapped_column(
        Uuid(as_uuid=False),
        ForeignKey("iam.enterprises.id", ondelete="CASCADE"),
        nullable=False,
    )
    actor_type: Mapped[str] = mapped_column(String(20), nullable=False)
    actor_id: Mapped[str] = mapped_column(String(200), nullable=False)
    scope: Mapped[str] = mapped_column(String(255), nullable=False)
    key: Mapped[str] = mapped_column(String(255), nullable=False)
    request_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    response_status: Mapped[int | None] = mapped_column(Integer, nullable=True)
    response_body: Mapped[dict[str, Any] | None] = mapped_column(
        JSON().with_variant(JSONB, "postgresql"),
        nullable=True,
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=_utcnow,
        server_default=func.now(),
    )
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
