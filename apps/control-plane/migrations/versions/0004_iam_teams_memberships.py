"""Create team and team membership tables.

Revision ID: 0004_iam_teams_memberships
Revises: 0003_iam_auth_state_indexes
Create Date: 2026-12-21
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0004_iam_teams_memberships"
down_revision: str | Sequence[str] | None = "0003_iam_auth_state_indexes"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Create enterprise-scoped teams and their user memberships."""

    op.create_table(
        "teams",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("enterprise_id", sa.Uuid(), nullable=False),
        sa.Column("name", sa.String(length=200), nullable=False),
        sa.Column("slug", sa.String(length=80), nullable=False),
        sa.Column("status", sa.String(length=20), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["enterprise_id"],
            ["iam.enterprises.id"],
            name="fk_iam_teams_enterprise_id",
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name="pk_iam_teams"),
        sa.UniqueConstraint(
            "enterprise_id",
            "slug",
            name="uq_iam_teams_enterprise_slug",
        ),
        schema="iam",
    )
    op.create_index("ix_iam_teams_enterprise_id", "teams", ["enterprise_id"], schema="iam")

    op.create_table(
        "team_memberships",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("enterprise_id", sa.Uuid(), nullable=False),
        sa.Column("team_id", sa.Uuid(), nullable=False),
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("role", sa.String(length=20), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["enterprise_id"],
            ["iam.enterprises.id"],
            name="fk_iam_team_memberships_enterprise_id",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["team_id"],
            ["iam.teams.id"],
            name="fk_iam_team_memberships_team_id",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["user_id"],
            ["iam.users.id"],
            name="fk_iam_team_memberships_user_id",
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name="pk_iam_team_memberships"),
        sa.UniqueConstraint(
            "team_id",
            "user_id",
            name="uq_iam_team_memberships_team_user",
        ),
        schema="iam",
    )
    op.create_index(
        "ix_iam_team_memberships_enterprise_id",
        "team_memberships",
        ["enterprise_id"],
        schema="iam",
    )
    op.create_index(
        "ix_iam_team_memberships_team_id",
        "team_memberships",
        ["team_id"],
        schema="iam",
    )
    op.create_index(
        "ix_iam_team_memberships_user_id",
        "team_memberships",
        ["user_id"],
        schema="iam",
    )


def downgrade() -> None:
    """Drop team membership and team tables."""

    op.drop_table("team_memberships", schema="iam")
    op.drop_table("teams", schema="iam")
