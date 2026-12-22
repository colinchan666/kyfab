"""Create explicit quota policy overrides.

Revision ID: 0007_platform_quota_policies
Revises: 0006_platform_outbox_events
Create Date: 2026-12-22
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0007_platform_quota_policies"
down_revision: str | Sequence[str] | None = "0006_platform_outbox_events"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Create the enterprise/team/user quota-policy override table."""

    op.create_table(
        "quota_policies",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("enterprise_id", sa.Uuid(), nullable=False),
        sa.Column("scope_type", sa.String(length=20), nullable=False),
        sa.Column("scope_id", sa.Uuid(), nullable=False),
        sa.Column("key", sa.String(length=120), nullable=False),
        sa.Column("value", sa.Integer(), nullable=False),
        sa.Column("updated_by_user_id", sa.Uuid(), nullable=False),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["enterprise_id"],
            ["iam.enterprises.id"],
            name="fk_platform_quota_policies_enterprise_id",
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name="pk_platform_quota_policies"),
        sa.UniqueConstraint(
            "enterprise_id",
            "scope_type",
            "scope_id",
            "key",
            name="uq_platform_quota_policies_scope_key",
        ),
        schema="platform",
    )
    op.create_index(
        "ix_platform_quota_policies_enterprise_scope",
        "quota_policies",
        ["enterprise_id", "scope_type", "scope_id"],
        schema="platform",
    )


def downgrade() -> None:
    """Drop quota policy overrides."""

    op.drop_table("quota_policies", schema="platform")
