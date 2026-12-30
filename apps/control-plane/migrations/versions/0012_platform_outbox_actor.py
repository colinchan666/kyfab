"""Store the event actor on the transactional outbox.

Revision ID: 0012_platform_outbox_actor
Revises: 0011_work_tasks_state
Create Date: 2026-12-30

actor_type/actor_id stay nullable so rows written before this migration and
callers that have not adopted the optional append_outbox_event parameters keep
working; the check constraint only allows both columns to be NULL or both to
carry a valid EventActor pair.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0012_platform_outbox_actor"
down_revision: str | Sequence[str] | None = "0011_work_tasks_state"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Add nullable outbox actor columns and the pair/value invariant."""

    op.add_column(
        "outbox_events",
        sa.Column("actor_type", sa.String(length=20), nullable=True),
        schema="platform",
    )
    op.add_column(
        "outbox_events",
        sa.Column("actor_id", sa.String(length=200), nullable=True),
        schema="platform",
    )
    op.create_check_constraint(
        "ck_platform_outbox_events_actor_pair",
        "outbox_events",
        "(actor_type IS NULL AND actor_id IS NULL) OR ("
        "actor_type IS NOT NULL AND actor_id IS NOT NULL "
        "AND actor_id <> '' AND actor_type IN ('user', 'agent', 'system'))",
        schema="platform",
    )


def downgrade() -> None:
    """Drop the outbox actor invariant and columns."""

    op.drop_constraint(
        "ck_platform_outbox_events_actor_pair",
        "outbox_events",
        type_="check",
        schema="platform",
    )
    op.drop_column("outbox_events", "actor_id", schema="platform")
    op.drop_column("outbox_events", "actor_type", schema="platform")
