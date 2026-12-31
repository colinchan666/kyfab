"""H-01 rev 2: worker two-phase start permits and delivery attempts.

Revision ID: 0017_worker_start_permits
Revises: 0016_messaging_minimal
Create Date: 2026-12-31

agent.run_start_permits holds the single start decision per
(run_id, lease_id): a grant (with its stable grant_command_id = permit
id, original deadline, delivery/ack/confirmation evidence) or a denial,
never both. agent_gateway_commands gains attempts / last_attempt_at so
the deliverer persists a delivery attempt before any network send;
agent.runs gains lease_command_id so run.start_requested's correlation
must match the current run.lease command.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0017_worker_start_permits"
down_revision: str | Sequence[str] | None = "0016_messaging_minimal"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Add worker start permits and delivery-attempt columns."""

    op.add_column(
        "runs",
        sa.Column("lease_command_id", sa.String(length=128), nullable=True),
        schema="agent",
    )
    op.add_column(
        "agent_gateway_commands",
        sa.Column("attempts", sa.Integer(), server_default="0", nullable=False),
        schema="agent",
    )
    op.add_column(
        "agent_gateway_commands",
        sa.Column("last_attempt_at", sa.DateTime(timezone=True), nullable=True),
        schema="agent",
    )
    op.create_table(
        "run_start_permits",
        sa.Column("run_id", sa.Uuid(), nullable=False),
        sa.Column("lease_id", sa.String(length=128), nullable=False),
        sa.Column("status", sa.String(length=20), nullable=False),
        sa.Column("runtime_id", sa.Uuid(), nullable=True),
        sa.Column("lease_command_id", sa.String(length=128), nullable=True),
        sa.Column("request_message_id", sa.String(length=128), nullable=True),
        sa.Column("deny_reason", sa.String(length=40), nullable=True),
        sa.Column("grant_command_id", sa.String(length=128), nullable=True),
        sa.Column("grant_expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("grant_attempts", sa.Integer(), server_default="0", nullable=False),
        sa.Column("grant_first_attempt_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("grant_last_attempt_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("grant_ack_status", sa.String(length=10), nullable=True),
        sa.Column("grant_acked_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("confirmed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("failure_code", sa.String(length=100), nullable=True),
        sa.Column("converged_at", sa.DateTime(timezone=True), nullable=True),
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
        sa.ForeignKeyConstraint(
            ["run_id"],
            ["agent.runs.id"],
            name="fk_agent_run_start_permits_run_id",
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("run_id", "lease_id", name="pk_agent_run_start_permits"),
        sa.UniqueConstraint(
            "grant_command_id",
            name="uq_agent_run_start_permits_grant_command_id",
        ),
        schema="agent",
    )
    op.create_index(
        "ix_agent_run_start_permits_status_expires",
        "run_start_permits",
        ["status", "grant_expires_at"],
        schema="agent",
    )


def downgrade() -> None:
    op.drop_index(
        "ix_agent_run_start_permits_status_expires",
        table_name="run_start_permits",
        schema="agent",
    )
    op.drop_table("run_start_permits", schema="agent")
    op.drop_column("agent_gateway_commands", "last_attempt_at", schema="agent")
    op.drop_column("agent_gateway_commands", "attempts", schema="agent")
    op.drop_column("runs", "lease_command_id", schema="agent")
