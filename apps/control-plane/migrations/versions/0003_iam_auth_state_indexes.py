"""Add expiry indexes for the A-03 auth-state cleanup.

Revision ID: 0003_iam_auth_state_indexes
Revises: 0002_iam_oidc_sessions
Create Date: 2026-12-21
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0003_iam_auth_state_indexes"
down_revision: str | Sequence[str] | None = "0002_iam_oidc_sessions"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Index the rows removed by the opportunistic auth-state cleanup."""

    op.create_index(
        "ix_iam_auth_transactions_expires_at",
        "auth_transactions",
        ["expires_at"],
        schema="iam",
    )
    op.create_index(
        "ix_iam_login_tickets_expires_at",
        "login_tickets",
        ["expires_at"],
        schema="iam",
    )
    op.create_index(
        "ix_iam_auth_sessions_access_expires_at",
        "auth_sessions",
        ["access_expires_at"],
        schema="iam",
    )
    op.create_index(
        "ix_iam_auth_sessions_refresh_expires_at",
        "auth_sessions",
        ["refresh_expires_at"],
        schema="iam",
    )
    op.create_index(
        "ix_iam_auth_sessions_revoked_at",
        "auth_sessions",
        ["revoked_at"],
        schema="iam",
    )


def downgrade() -> None:
    """Drop the auth-state cleanup indexes."""

    op.drop_index("ix_iam_auth_sessions_revoked_at", table_name="auth_sessions", schema="iam")
    op.drop_index(
        "ix_iam_auth_sessions_refresh_expires_at", table_name="auth_sessions", schema="iam"
    )
    op.drop_index(
        "ix_iam_auth_sessions_access_expires_at", table_name="auth_sessions", schema="iam"
    )
    op.drop_index("ix_iam_login_tickets_expires_at", table_name="login_tickets", schema="iam")
    op.drop_index(
        "ix_iam_auth_transactions_expires_at", table_name="auth_transactions", schema="iam"
    )
