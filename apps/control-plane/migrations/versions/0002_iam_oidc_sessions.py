"""Create IAM identity tables and OIDC session state.

Revision ID: 0002_iam_oidc_sessions
Revises: 0001_platform_baseline
Create Date: 2026-12-21
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0002_iam_oidc_sessions"
down_revision: str | Sequence[str] | None = "0001_platform_baseline"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Create the minimum IAM entities required for OIDC login and sessions."""

    op.create_table(
        "enterprises",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("name", sa.String(length=200), nullable=False),
        sa.Column("slug", sa.String(length=80), nullable=False),
        sa.Column("status", sa.String(length=20), nullable=False),
        sa.Column("settings", postgresql.JSONB(), nullable=False),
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
        sa.PrimaryKeyConstraint("id", name="pk_iam_enterprises"),
        sa.UniqueConstraint("slug", name="uq_iam_enterprises_slug"),
        schema="iam",
    )

    op.create_table(
        "users",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("enterprise_id", sa.Uuid(), nullable=False),
        sa.Column("oidc_issuer", sa.String(length=500), nullable=True),
        sa.Column("oidc_subject", sa.String(length=500), nullable=True),
        sa.Column("email", sa.String(length=320), nullable=False),
        sa.Column("display_name", sa.String(length=200), nullable=False),
        sa.Column("enterprise_role", sa.String(length=20), nullable=False),
        sa.Column("status", sa.String(length=20), nullable=False),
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
            ["enterprise_id"],
            ["iam.enterprises.id"],
            name="fk_iam_users_enterprise_id",
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name="pk_iam_users"),
        sa.UniqueConstraint(
            "enterprise_id",
            "oidc_issuer",
            "oidc_subject",
            name="uq_iam_users_identity",
        ),
        schema="iam",
    )
    op.create_index("ix_iam_users_enterprise_id", "users", ["enterprise_id"], schema="iam")

    op.create_table(
        "auth_transactions",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("enterprise_id", sa.Uuid(), nullable=False),
        sa.Column("state_hash", sa.String(length=64), nullable=False),
        sa.Column("nonce", sa.String(length=200), nullable=False),
        sa.Column("code_verifier", sa.String(length=300), nullable=False),
        sa.Column("oidc_redirect_uri", sa.String(length=500), nullable=False),
        sa.Column("desktop_redirect_uri", sa.String(length=500), nullable=False),
        sa.Column("client_state", sa.String(length=500), nullable=True),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("consumed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["enterprise_id"],
            ["iam.enterprises.id"],
            name="fk_iam_auth_transactions_enterprise_id",
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name="pk_iam_auth_transactions"),
        sa.UniqueConstraint("state_hash", name="uq_iam_auth_transactions_state_hash"),
        schema="iam",
    )
    op.create_index(
        "ix_iam_auth_transactions_enterprise_id",
        "auth_transactions",
        ["enterprise_id"],
        schema="iam",
    )

    op.create_table(
        "login_tickets",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("ticket_hash", sa.String(length=64), nullable=False),
        sa.Column("enterprise_id", sa.Uuid(), nullable=False),
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("consumed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["enterprise_id"],
            ["iam.enterprises.id"],
            name="fk_iam_login_tickets_enterprise_id",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["user_id"],
            ["iam.users.id"],
            name="fk_iam_login_tickets_user_id",
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name="pk_iam_login_tickets"),
        sa.UniqueConstraint("ticket_hash", name="uq_iam_login_tickets_ticket_hash"),
        schema="iam",
    )
    op.create_index(
        "ix_iam_login_tickets_enterprise_id", "login_tickets", ["enterprise_id"], schema="iam"
    )
    op.create_index("ix_iam_login_tickets_user_id", "login_tickets", ["user_id"], schema="iam")

    op.create_table(
        "auth_sessions",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("enterprise_id", sa.Uuid(), nullable=False),
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("access_token_hash", sa.String(length=64), nullable=False),
        sa.Column("refresh_token_hash", sa.String(length=64), nullable=False),
        sa.Column("access_expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("refresh_expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("revoked_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("rotated_at", sa.DateTime(timezone=True), nullable=True),
        sa.ForeignKeyConstraint(
            ["enterprise_id"],
            ["iam.enterprises.id"],
            name="fk_iam_auth_sessions_enterprise_id",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["user_id"],
            ["iam.users.id"],
            name="fk_iam_auth_sessions_user_id",
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name="pk_iam_auth_sessions"),
        sa.UniqueConstraint("access_token_hash", name="uq_iam_auth_sessions_access_token_hash"),
        sa.UniqueConstraint("refresh_token_hash", name="uq_iam_auth_sessions_refresh_token_hash"),
        schema="iam",
    )
    op.create_index(
        "ix_iam_auth_sessions_enterprise_id", "auth_sessions", ["enterprise_id"], schema="iam"
    )
    op.create_index("ix_iam_auth_sessions_user_id", "auth_sessions", ["user_id"], schema="iam")


def downgrade() -> None:
    """Drop IAM authentication state and the minimum identity tables."""

    op.drop_table("auth_sessions", schema="iam")
    op.drop_table("login_tickets", schema="iam")
    op.drop_table("auth_transactions", schema="iam")
    op.drop_table("users", schema="iam")
    op.drop_table("enterprises", schema="iam")
