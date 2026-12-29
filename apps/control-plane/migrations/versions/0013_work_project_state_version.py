"""Add state_version to work.projects for optimistic concurrency.

Revision ID: 0013_work_project_state_version
Revises: 0012_work_projects_members
Create Date: 2026-12-29

Project is now a state-machine resource (state-machines.md section 9):
state transitions and field updates carry expected_version and bump
state_version on real changes, returning 409 state_conflict on mismatch.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0013_work_project_state_version"
down_revision: str | Sequence[str] | None = "0012_work_projects_members"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Add the non-null state_version column with initial value 1."""

    op.add_column(
        "projects",
        sa.Column("state_version", sa.Integer(), server_default="1", nullable=False),
        schema="work",
    )


def downgrade() -> None:
    """Drop project state_version."""

    op.drop_column("projects", "state_version", schema="work")
