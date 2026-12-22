"""Add notification dedupe fields and outbox consumer checkpoints.

Revision ID: 0009_notification_dedupe_worker
Revises: 0008_platform_notifications
Create Date: 2026-12-22
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0009_notification_dedupe_worker"
down_revision: str | Sequence[str] | None = "0008_platform_notifications"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Add per-user notification dedupe and outbox consumer checkpoints."""

    op.add_column(
        "notifications",
        sa.Column("dedupe_key", sa.String(length=255), nullable=True),
        schema="platform",
    )
    op.add_column(
        "notifications",
        sa.Column("source_event_id", sa.Uuid(), nullable=True),
        schema="platform",
    )
    op.create_unique_constraint(
        "uq_platform_notifications_user_dedupe",
        "notifications",
        ["enterprise_id", "user_id", "dedupe_key"],
        schema="platform",
    )
    op.create_index(
        "ix_platform_notifications_source_event",
        "notifications",
        ["source_event_id"],
        schema="platform",
    )

    op.create_table(
        "outbox_checkpoints",
        sa.Column("name", sa.String(length=100), nullable=False),
        sa.Column("last_event_id", sa.Uuid(), nullable=True),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("name", name="pk_platform_outbox_checkpoints"),
        schema="platform",
    )


def downgrade() -> None:
    """Remove outbox consumer checkpoints and notification dedupe fields."""

    op.drop_table("outbox_checkpoints", schema="platform")
    op.drop_index(
        "ix_platform_notifications_source_event",
        table_name="notifications",
        schema="platform",
    )
    op.drop_constraint(
        "uq_platform_notifications_user_dedupe",
        "notifications",
        type_="unique",
        schema="platform",
    )
    op.drop_column("notifications", "source_event_id", schema="platform")
    op.drop_column("notifications", "dedupe_key", schema="platform")
