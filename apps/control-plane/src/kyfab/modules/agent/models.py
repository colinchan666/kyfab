"""SQLAlchemy models for the B-owned gateway domain (B-04).

Tables follow docs/architecture/data-model.md (agent schema) and the
B-19 gateway contract in contracts/openapi/openapi.yaml: runtimes are
the registry node credentials bind to, runs carry the lease
lifecycle, run_events enforce the per-run monotonic seq, and
agent_gateway_commands give server commands at-most-once dispatch with
ack reconciliation.
"""

from datetime import UTC, datetime
from typing import Any

from sqlalchemy import JSON, DateTime, ForeignKey, Index, Integer, String, UniqueConstraint, text
from sqlalchemy.orm import Mapped, mapped_column
from sqlalchemy.types import Uuid

from kyfab.core.database import Base
from kyfab.core.ids import new_id


def _utcnow() -> datetime:
    return datetime.now(UTC)


class Runtime(Base):
    """A registered Agent Node runtime; node credentials bind to it."""

    __tablename__ = "runtimes"
    __table_args__ = (
        Index(
            "ix_agent_runtimes_enterprise_owner",
            "enterprise_id",
            "owner_type",
            "owner_id",
        ),
        {"schema": "agent"},
    )

    id: Mapped[str] = mapped_column(Uuid(as_uuid=False), primary_key=True, default=new_id)
    enterprise_id: Mapped[str] = mapped_column(
        Uuid(as_uuid=False),
        ForeignKey("iam.enterprises.id", ondelete="CASCADE"),
        nullable=False,
    )
    name: Mapped[str] = mapped_column(String(300), nullable=False)
    owner_type: Mapped[str] = mapped_column(String(20), nullable=False)
    owner_id: Mapped[str] = mapped_column(Uuid(as_uuid=False), nullable=False)
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="offline")
    last_seen_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_utcnow, nullable=False
    )


# Run lifecycle statuses per the B-19 contract: queued -> leased ->
# running (-> waiting_approval) -> completed | failed | cancelled | lost.
RUN_STATUS_QUEUED = "queued"
RUN_STATUS_LEASED = "leased"
RUN_STATUS_RUNNING = "running"
RUN_STATUS_WAITING_APPROVAL = "waiting_approval"
RUN_STATUS_COMPLETED = "completed"
RUN_STATUS_FAILED = "failed"
RUN_STATUS_CANCELLED = "cancelled"
RUN_STATUS_LOST = "lost"
RUN_TERMINAL_STATUSES = (
    RUN_STATUS_COMPLETED,
    RUN_STATUS_FAILED,
    RUN_STATUS_CANCELLED,
    RUN_STATUS_LOST,
)


class Run(Base):
    """A gateway-leased run; the lease is the only node start entry."""

    __tablename__ = "runs"
    __table_args__ = (
        Index("ix_agent_runs_project_status", "project_id", "status"),
        Index("ix_agent_runs_runtime", "runtime_id"),
        Index(
            "ix_agent_runs_task_active",
            "task_id",
            unique=True,
            postgresql_where=text("kind = 'worker' AND status IN ('queued', 'leased', 'running')"),
        ),
        {"schema": "agent"},
    )

    id: Mapped[str] = mapped_column(Uuid(as_uuid=False), primary_key=True, default=new_id)
    enterprise_id: Mapped[str] = mapped_column(
        Uuid(as_uuid=False),
        ForeignKey("iam.enterprises.id", ondelete="CASCADE"),
        nullable=False,
    )
    # No foreign keys yet: work.projects lands with C-02, agents with B-02.
    project_id: Mapped[str] = mapped_column(Uuid(as_uuid=False), nullable=False)
    task_id: Mapped[str | None] = mapped_column(Uuid(as_uuid=False), nullable=True)
    agent_id: Mapped[str] = mapped_column(Uuid(as_uuid=False), nullable=False)
    agent_version_id: Mapped[str] = mapped_column(Uuid(as_uuid=False), nullable=False)
    project_agent_binding_id: Mapped[str] = mapped_column(Uuid(as_uuid=False), nullable=False)
    runtime_id: Mapped[str | None] = mapped_column(
        Uuid(as_uuid=False),
        ForeignKey("agent.runtimes.id", ondelete="SET NULL"),
        nullable=True,
    )
    kind: Mapped[str] = mapped_column(String(10), nullable=False)
    status: Mapped[str] = mapped_column(String(20), nullable=False, default=RUN_STATUS_QUEUED)
    authorization_id: Mapped[str | None] = mapped_column(Uuid(as_uuid=False), nullable=True)
    lease_id: Mapped[str] = mapped_column(String(128), nullable=False)
    # H-01: the current run.lease command id; run.start_requested's
    # correlation_id must match it.
    lease_command_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    lease_expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    cancel_reason_code: Mapped[str | None] = mapped_column(String(100), nullable=True)
    cancel_reason_detail: Mapped[str | None] = mapped_column(String(500), nullable=True)
    failure_code: Mapped[str | None] = mapped_column(String(100), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_utcnow, nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_utcnow, onupdate=_utcnow, nullable=False
    )
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    terminal_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class RunEvent(Base):
    """One run stream record; (run_id, seq) is the replay-dedup key."""

    __tablename__ = "run_events"
    __table_args__ = (
        Index("ix_agent_run_events_type", "type"),
        {"schema": "agent"},
    )

    run_id: Mapped[str] = mapped_column(
        Uuid(as_uuid=False),
        ForeignKey("agent.runs.id", ondelete="CASCADE"),
        primary_key=True,
    )
    seq: Mapped[int] = mapped_column(primary_key=True)
    type: Mapped[str] = mapped_column(String(40), nullable=False)
    occurred_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    data: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False)
    received_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_utcnow, nullable=False
    )


class GatewayCommand(Base):
    """A server-originated gateway command; command_id is the idempotency key."""

    __tablename__ = "agent_gateway_commands"
    __table_args__ = (
        Index("ix_agent_gateway_commands_runtime", "runtime_id"),
        {"schema": "agent"},
    )

    command_id: Mapped[str] = mapped_column(String(128), primary_key=True)
    command_type: Mapped[str] = mapped_column(String(40), nullable=False)
    run_id: Mapped[str | None] = mapped_column(Uuid(as_uuid=False), nullable=True)
    runtime_id: Mapped[str | None] = mapped_column(Uuid(as_uuid=False), nullable=True)
    payload: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False)
    ack_status: Mapped[str | None] = mapped_column(String(10), nullable=True)
    sent_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    acked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # H-01 / rev 2: a delivery attempt is persisted BEFORE any network send;
    # an attempt without an ACK is unknown evidence, never "not delivered".
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    last_attempt_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


# H-01 rev 2: one start decision per (run_id, lease_id). A grant and a
# denial can never coexist; status granted -> failed/lost is written only
# by the recovery reconciler after a committed grant.
PERMIT_STATUS_GRANTED = "granted"
PERMIT_STATUS_DENIED = "denied"
PERMIT_STATUS_FAILED = "failed"
PERMIT_STATUS_LOST = "lost"


class RunStartPermit(Base):
    """The single start decision for a worker lease generation."""

    __tablename__ = "run_start_permits"
    __table_args__ = (
        UniqueConstraint("run_id", "lease_id", name="uq_agent_run_start_permits_run_lease"),
        UniqueConstraint("grant_command_id", name="uq_agent_run_start_permits_grant_command_id"),
        Index("ix_agent_run_start_permits_status_expires", "status", "grant_expires_at"),
        {"schema": "agent"},
    )

    run_id: Mapped[str] = mapped_column(
        Uuid(as_uuid=False),
        ForeignKey("agent.runs.id", ondelete="CASCADE"),
        primary_key=True,
    )
    lease_id: Mapped[str] = mapped_column(String(128), primary_key=True)
    status: Mapped[str] = mapped_column(String(20), nullable=False)
    runtime_id: Mapped[str | None] = mapped_column(Uuid(as_uuid=False), nullable=True)
    lease_command_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    request_message_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    deny_reason: Mapped[str | None] = mapped_column(String(40), nullable=True)
    grant_command_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    grant_expires_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    grant_attempts: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )
    grant_first_attempt_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    grant_last_attempt_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    grant_ack_status: Mapped[str | None] = mapped_column(String(10), nullable=True)
    grant_acked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    confirmed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    failure_code: Mapped[str | None] = mapped_column(String(100), nullable=True)
    converged_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_utcnow, nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_utcnow, onupdate=_utcnow, nullable=False
    )
