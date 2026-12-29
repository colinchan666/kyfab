"""SQLAlchemy models for the B-owned minimal messaging surface (B-13).

Rows follow the A2AMessage contract in openapi.yaml: project-scoped
agent-to-agent inbox messages, persisted on message.send and delivered
by message.deliver. offer/accept messages never grant authorization.
"""

from datetime import UTC, datetime

from sqlalchemy import JSON, DateTime, Index, Integer, String, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column
from sqlalchemy.types import Uuid

from kyfab.core.database import Base
from kyfab.core.ids import new_id


def _utcnow() -> datetime:
    return datetime.now(UTC)


class Message(Base):
    """One persisted A2A message; (project_id, idempotency_key) dedups."""

    __tablename__ = "messages"
    __table_args__ = (
        UniqueConstraint(
            "project_id", "idempotency_key", name="uq_messaging_messages_project_idem"
        ),
        Index("ix_messaging_messages_project_recipient", "project_id", "to_agent_id"),
        Index("ix_messaging_messages_task", "task_id"),
        {"schema": "messaging"},
    )

    message_id: Mapped[str] = mapped_column(Uuid(as_uuid=False), primary_key=True, default=new_id)
    project_id: Mapped[str] = mapped_column(Uuid(as_uuid=False), nullable=False)
    task_id: Mapped[str | None] = mapped_column(Uuid(as_uuid=False), nullable=True)
    from_type: Mapped[str] = mapped_column(String(10), nullable=False)
    from_id: Mapped[str] = mapped_column(Uuid(as_uuid=False), nullable=False)
    to_agent_id: Mapped[str] = mapped_column(Uuid(as_uuid=False), nullable=False)
    type: Mapped[str] = mapped_column(String(20), nullable=False)
    protocol_version: Mapped[int] = mapped_column(Integer, nullable=False)
    correlation_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    idempotency_key: Mapped[str] = mapped_column(String(128), nullable=False)
    payload: Mapped[dict[str, object]] = mapped_column(JSON, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_utcnow, nullable=False
    )
    delivered_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    delivery_command_id: Mapped[str | None] = mapped_column(String(128), nullable=True)


# A2AMessageType enum values (contract): informational, never authorization.
A2A_MESSAGE_TYPES = (
    "task.offer",
    "task.accept",
    "task.decline",
    "task.progress",
    "task.complete",
    "task.cancel",
    "message",
)
