"""Create runtime registration tokens and service token revocations.

Revision ID: 0010_service_credentials
Revises: 0009_notification_dedupe_worker
Create Date: 2026-12-22
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0010_service_credentials"
down_revision: str | Sequence[str] | None = "0009_notification_dedupe_worker"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Create the one-time registration token and revocation tables."""

    op.create_table(
        "runtime_registration_tokens",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("enterprise_id", sa.Uuid(), nullable=False),
        sa.Column("owner_type", sa.String(length=20), nullable=False),
        sa.Column("owner_id", sa.Uuid(), nullable=False),
        sa.Column("token_hash", sa.String(length=64), nullable=False),
        sa.Column("created_by_user_id", sa.Uuid(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("consumed_at", sa.DateTime(timezone=True), nullable=True),
        sa.ForeignKeyConstraint(
            ["enterprise_id"],
            ["iam.enterprises.id"],
            name="fk_iam_runtime_registration_tokens_enterprise_id",
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name="pk_iam_runtime_registration_tokens"),
        sa.UniqueConstraint("token_hash", name="uq_iam_runtime_registration_token_hash"),
        schema="iam",
    )
    op.create_index(
        "ix_iam_runtime_registration_tokens_enterprise_created",
        "runtime_registration_tokens",
        ["enterprise_id", "created_at"],
        schema="iam",
    )
    op.create_index(
        "ix_iam_runtime_registration_tokens_expires_at",
        "runtime_registration_tokens",
        ["expires_at"],
        schema="iam",
    )

    op.create_table(
        "service_token_revocations",
        sa.Column("jti", sa.Uuid(), nullable=False),
        sa.Column("enterprise_id", sa.Uuid(), nullable=False),
        sa.Column("token_use", sa.String(length=20), nullable=False),
        sa.Column(
            "revoked_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("reason", sa.String(length=200), nullable=True),
        sa.ForeignKeyConstraint(
            ["enterprise_id"],
            ["iam.enterprises.id"],
            name="fk_iam_service_token_revocations_enterprise_id",
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("jti", name="pk_iam_service_token_revocations"),
        schema="iam",
    )


def downgrade() -> None:
    """Drop the service credential tables."""

    op.drop_table("service_token_revocations", schema="iam")
    op.drop_table("runtime_registration_tokens", schema="iam")
