"""Create the B-owned gateway tables: runtimes, runs, run events, commands.

Revision ID: 0013_agent_gateway
Revises: 0014_merge_actor_and_c02
Create Date: 2026-12-28

agent_gateway_commands logs every server-originated gateway command
(command_id unique) for at-most-once command dispatch and ack
reconciliation; run_events enforces per-run monotonic seq with a
primary key on (run_id, seq) so replays after reconnect deduplicate in
the database. agent.runtimes is the Runtime registry the gateway
authenticates (node credentials from A-06 bind to it); agent.runs
records the lease lifecycle. The one-active-worker-run-per-task product
rule lands with B-10's orchestration, not this table.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0013_agent_gateway"
down_revision: str | Sequence[str] | None = "0014_merge_actor_and_c02"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Create runtimes, runs, run_events, and agent_gateway_commands."""

    op.create_table(
        "runtimes",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("enterprise_id", sa.Uuid(), nullable=False),
        sa.Column("name", sa.String(length=300), nullable=False),
        sa.Column("owner_type", sa.String(length=20), nullable=False),
        sa.Column("owner_id", sa.Uuid(), nullable=False),
        sa.Column("status", sa.String(length=20), nullable=False),
        sa.Column("last_seen_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["enterprise_id"],
            ["iam.enterprises.id"],
            name="fk_agent_runtimes_enterprise_id",
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name="pk_agent_runtimes"),
        schema="agent",
    )
    op.create_index(
        "ix_agent_runtimes_enterprise_owner",
        "runtimes",
        ["enterprise_id", "owner_type", "owner_id"],
        schema="agent",
    )

    op.create_table(
        "runs",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("enterprise_id", sa.Uuid(), nullable=False),
        sa.Column("project_id", sa.Uuid(), nullable=False),
        sa.Column("task_id", sa.Uuid(), nullable=True),
        sa.Column("agent_id", sa.Uuid(), nullable=False),
        sa.Column("agent_version_id", sa.Uuid(), nullable=False),
        sa.Column("project_agent_binding_id", sa.Uuid(), nullable=False),
        sa.Column("runtime_id", sa.Uuid(), nullable=True),
        sa.Column("kind", sa.String(length=10), nullable=False),
        sa.Column("status", sa.String(length=20), nullable=False),
        sa.Column("authorization_id", sa.Uuid(), nullable=True),
        sa.Column("lease_id", sa.String(length=128), nullable=False),
        sa.Column("lease_expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("cancel_reason_code", sa.String(length=100), nullable=True),
        sa.Column("cancel_reason_detail", sa.String(length=500), nullable=True),
        sa.Column("failure_code", sa.String(length=100), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("terminal_at", sa.DateTime(timezone=True), nullable=True),
        sa.ForeignKeyConstraint(
            ["enterprise_id"],
            ["iam.enterprises.id"],
            name="fk_agent_runs_enterprise_id",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["runtime_id"],
            ["agent.runtimes.id"],
            name="fk_agent_runs_runtime_id",
            ondelete="SET NULL",
        ),
        sa.PrimaryKeyConstraint("id", name="pk_agent_runs"),
        schema="agent",
    )
    op.create_index(
        "ix_agent_runs_project_status",
        "runs",
        ["project_id", "status"],
        schema="agent",
    )
    op.create_index(
        "ix_agent_runs_runtime",
        "runs",
        ["runtime_id"],
        schema="agent",
    )
    op.create_index(
        "ix_agent_runs_task_active",
        "runs",
        ["task_id"],
        unique=True,
        postgresql_where=sa.text("kind = 'worker' AND status IN ('queued', 'leased', 'running')"),
        schema="agent",
    )

    op.create_table(
        "run_events",
        sa.Column("run_id", sa.Uuid(), nullable=False),
        sa.Column("seq", sa.Integer(), nullable=False),
        sa.Column("type", sa.String(length=40), nullable=False),
        sa.Column("occurred_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("data", sa.JSON(), nullable=False),
        sa.Column(
            "received_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["run_id"],
            ["agent.runs.id"],
            name="fk_agent_run_events_run_id",
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("run_id", "seq", name="pk_agent_run_events"),
        schema="agent",
    )
    op.create_index(
        "ix_agent_run_events_type",
        "run_events",
        ["type"],
        schema="agent",
    )

    op.create_table(
        "agent_gateway_commands",
        sa.Column("command_id", sa.String(length=128), nullable=False),
        sa.Column("command_type", sa.String(length=40), nullable=False),
        sa.Column("run_id", sa.Uuid(), nullable=True),
        sa.Column("runtime_id", sa.Uuid(), nullable=True),
        sa.Column("payload", sa.JSON(), nullable=False),
        sa.Column("ack_status", sa.String(length=10), nullable=True),
        sa.Column("sent_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("acked_at", sa.DateTime(timezone=True), nullable=True),
        sa.PrimaryKeyConstraint("command_id", name="pk_agent_gateway_commands"),
        schema="agent",
    )
    op.create_index(
        "ix_agent_gateway_commands_runtime",
        "agent_gateway_commands",
        ["runtime_id"],
        schema="agent",
    )


def downgrade() -> None:
    """Drop the B-owned gateway tables."""

    op.drop_index(
        "ix_agent_gateway_commands_runtime",
        table_name="agent_gateway_commands",
        schema="agent",
    )
    op.drop_table("agent_gateway_commands", schema="agent")
    op.drop_index("ix_agent_run_events_type", table_name="run_events", schema="agent")
    op.drop_table("run_events", schema="agent")
    op.drop_index("ix_agent_runs_task_active", table_name="runs", schema="agent")
    op.drop_index("ix_agent_runs_runtime", table_name="runs", schema="agent")
    op.drop_index("ix_agent_runs_project_status", table_name="runs", schema="agent")
    op.drop_table("runs", schema="agent")
    op.drop_index(
        "ix_agent_runtimes_enterprise_owner",
        table_name="runtimes",
        schema="agent",
    )
    op.drop_table("runtimes", schema="agent")
