"""SQLAlchemy models for the C-owned task state machine.

Columns follow docs/architecture/data-model.md section 2 (work schema).
``project_id`` is a plain indexed UUID for now: the projects table lands
with C-02 and the foreign key will be added in that slice's migration.
"""

from datetime import UTC, datetime
from typing import Any

from sqlalchemy import JSON, DateTime, ForeignKey, Index, String, func
from sqlalchemy import text as sa_text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column
from sqlalchemy.types import Uuid

from kyfab.core.database import Base
from kyfab.core.ids import new_id


def _utcnow() -> datetime:
    return datetime.now(UTC)


class Task(Base):
    """A project task; state transitions follow docs/architecture/state-machines.md 1."""

    __tablename__ = "tasks"
    __table_args__ = (
        Index("ix_work_tasks_project_status", "project_id", "status"),
        Index("ix_work_tasks_project_owner_status", "project_id", "human_owner_id", "status"),
        Index(
            "ix_work_tasks_project_assignee",
            "project_id",
            "assignee_type",
            "assignee_id",
        ),
        Index("ix_work_tasks_enterprise_id", "enterprise_id"),
        {"schema": "work"},
    )

    id: Mapped[str] = mapped_column(Uuid(as_uuid=False), primary_key=True, default=new_id)
    enterprise_id: Mapped[str] = mapped_column(
        Uuid(as_uuid=False),
        ForeignKey("iam.enterprises.id", ondelete="CASCADE"),
        nullable=False,
    )
    # No foreign key yet: work.projects is created by C-02.
    project_id: Mapped[str] = mapped_column(Uuid(as_uuid=False), nullable=False)
    parent_task_id: Mapped[str | None] = mapped_column(
        Uuid(as_uuid=False),
        ForeignKey("work.tasks.id"),
        nullable=True,
    )
    human_owner_id: Mapped[str] = mapped_column(Uuid(as_uuid=False), nullable=False)
    created_by_type: Mapped[str] = mapped_column(String(20), nullable=False)
    created_by_id: Mapped[str] = mapped_column(Uuid(as_uuid=False), nullable=False)
    assignee_type: Mapped[str | None] = mapped_column(String(20), nullable=True)
    assignee_id: Mapped[str | None] = mapped_column(Uuid(as_uuid=False), nullable=True)
    title: Mapped[str] = mapped_column(String(300), nullable=False)
    description: Mapped[str] = mapped_column(String(10000), nullable=True)
    status: Mapped[str] = mapped_column(String(30), nullable=False, default="open")
    state_version: Mapped[int] = mapped_column(nullable=False, default=1)
    offer_expires_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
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


class TaskAcceptance(Base):
    """One offer/acceptance attempt; the task keeps at most one offered/accepted row."""

    __tablename__ = "task_acceptances"
    __table_args__ = (
        Index(
            "uq_work_task_acceptances_task_current",
            "task_id",
            unique=True,
            postgresql_where=sa_text("status IN ('offered', 'accepted')"),
        ),
        Index("ix_work_task_acceptances_task_id", "task_id"),
        Index("ix_work_task_acceptances_enterprise_id", "enterprise_id"),
        {"schema": "work"},
    )

    id: Mapped[str] = mapped_column(Uuid(as_uuid=False), primary_key=True, default=new_id)
    enterprise_id: Mapped[str] = mapped_column(
        Uuid(as_uuid=False),
        ForeignKey("iam.enterprises.id", ondelete="CASCADE"),
        nullable=False,
    )
    project_id: Mapped[str] = mapped_column(Uuid(as_uuid=False), nullable=False)
    task_id: Mapped[str] = mapped_column(
        Uuid(as_uuid=False),
        ForeignKey("work.tasks.id", ondelete="CASCADE"),
        nullable=False,
    )
    actor_type: Mapped[str] = mapped_column(String(20), nullable=False)
    actor_id: Mapped[str] = mapped_column(Uuid(as_uuid=False), nullable=False)
    mode: Mapped[str] = mapped_column(String(10), nullable=False, default="manual")
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="offered")
    offered_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_utcnow
    )
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    accepted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    declined_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    reason: Mapped[str | None] = mapped_column(String(500), nullable=True)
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


class TaskExecutionAuthorization(Base):
    """Human decision record gating worker Runs; one pending/approved row per task."""

    __tablename__ = "task_execution_authorizations"
    __table_args__ = (
        Index(
            "uq_work_task_exec_auth_task_current",
            "task_id",
            unique=True,
            postgresql_where=sa_text("status IN ('pending', 'approved')"),
        ),
        Index("ix_work_task_exec_auth_task_id", "task_id"),
        Index("ix_work_task_exec_auth_enterprise_id", "enterprise_id"),
        {"schema": "work"},
    )

    id: Mapped[str] = mapped_column(Uuid(as_uuid=False), primary_key=True, default=new_id)
    enterprise_id: Mapped[str] = mapped_column(
        Uuid(as_uuid=False),
        ForeignKey("iam.enterprises.id", ondelete="CASCADE"),
        nullable=False,
    )
    project_id: Mapped[str] = mapped_column(Uuid(as_uuid=False), nullable=False)
    task_id: Mapped[str] = mapped_column(
        Uuid(as_uuid=False),
        ForeignKey("work.tasks.id", ondelete="CASCADE"),
        nullable=False,
    )
    acceptance_id: Mapped[str] = mapped_column(
        Uuid(as_uuid=False),
        ForeignKey("work.task_acceptances.id"),
        nullable=False,
    )
    worker_agent_id: Mapped[str] = mapped_column(Uuid(as_uuid=False), nullable=False)
    agent_version_id: Mapped[str | None] = mapped_column(Uuid(as_uuid=False), nullable=True)
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="pending")
    state_version: Mapped[int] = mapped_column(nullable=False, default=1)
    scope: Mapped[dict[str, Any]] = mapped_column(
        JSON().with_variant(JSONB, "postgresql"),
        nullable=False,
        default=dict,
    )
    budget: Mapped[dict[str, Any]] = mapped_column(
        JSON().with_variant(JSONB, "postgresql"),
        nullable=False,
        default=dict,
    )
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    decided_by_user_id: Mapped[str | None] = mapped_column(Uuid(as_uuid=False), nullable=True)
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    consumed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=_utcnow,
        server_default=func.now(),
    )
