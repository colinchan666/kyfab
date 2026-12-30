"""Create the B-owned messaging tables (B-13 minimal).

Revision ID: 0016_messaging_minimal
Revises: 0015_agent_gateway
Create Date: 2026-12-28

messaging.messages is the project-scoped A2A inbox: persisted on
message.send (node frame), audited, and delivered via message.deliver
commands. idempotency_key is unique per project so replays dedup;
offer/accept/progress/complete/cancel are informational and never
change authorization state (per the A2AMessage contract).
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0016_messaging_minimal"
down_revision: str | Sequence[str] | None = "0015_agent_gateway"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Create messaging.messages with per-project idempotency."""

    op.create_table(
        "messages",
        sa.Column("message_id", sa.Uuid(), nullable=False),
        sa.Column("project_id", sa.Uuid(), nullable=False),
        sa.Column("task_id", sa.Uuid(), nullable=True),
        sa.Column("from_type", sa.String(length=10), nullable=False),
        sa.Column("from_id", sa.Uuid(), nullable=False),
        sa.Column("to_agent_id", sa.Uuid(), nullable=False),
        sa.Column("type", sa.String(length=20), nullable=False),
        sa.Column("protocol_version", sa.Integer(), nullable=False),
        sa.Column("correlation_id", sa.String(length=128), nullable=True),
        sa.Column("idempotency_key", sa.String(length=128), nullable=False),
        sa.Column("payload", sa.JSON(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
        ),
        sa.Column("delivered_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("delivery_command_id", sa.String(length=128), nullable=True),
        sa.PrimaryKeyConstraint("message_id", name="pk_messaging_messages"),
        sa.UniqueConstraint(
            "project_id",
            "idempotency_key",
            name="uq_messaging_messages_project_idem",
        ),
        schema="messaging",
    )
    op.create_index(
        "ix_messaging_messages_project_recipient",
        "messages",
        ["project_id", "to_agent_id"],
        schema="messaging",
    )
    op.create_index(
        "ix_messaging_messages_task",
        "messages",
        ["task_id"],
        schema="messaging",
    )


def downgrade() -> None:
    """Drop the messaging tables."""

    op.drop_index(
        "ix_messaging_messages_task",
        table_name="messages",
        schema="messaging",
    )
    op.drop_index(
        "ix_messaging_messages_project_recipient",
        table_name="messages",
        schema="messaging",
    )
    op.drop_table("messages", schema="messaging")
