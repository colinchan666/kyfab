"""Create the initial control-plane schemas.

Revision ID: 0001_platform_baseline
Revises:
Create Date: 2026-12-18
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0001_platform_baseline"
down_revision: str | Sequence[str] | None = None
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

SCHEMAS = ("iam", "work", "agent", "runtime", "messaging", "knowledge", "platform")


def upgrade() -> None:
    """Create the schema ownership boundaries used by Phase 1."""

    for schema in SCHEMAS:
        op.execute(f'CREATE SCHEMA IF NOT EXISTS "{schema}"')


def downgrade() -> None:
    """Drop the schema boundaries; only safe before data exists."""

    for schema in reversed(SCHEMAS):
        op.execute(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')
