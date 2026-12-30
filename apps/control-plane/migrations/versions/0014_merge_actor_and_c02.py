"""Merge parallel outbox-actor and C-02 project migration heads.

Revision ID: 0014_merge_actor_and_c02
Revises: 0012_platform_outbox_actor, 0013_work_project_state_version
Create Date: 2026-12-30

Both chains are already merged on main: A-08's 0012_platform_outbox_actor and
C-02's 0012_work_projects_members -> 0013_work_project_state_version both
descend from 0011_work_tasks_state. This no-op merge revision reconciles them
to a single head without rewriting either published migration history.
"""

from collections.abc import Sequence

revision: str = "0014_merge_actor_and_c02"
down_revision: str | Sequence[str] | None = (
    "0012_platform_outbox_actor",
    "0013_work_project_state_version",
)
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Unify the two parallel revision branches (schema unchanged)."""


def downgrade() -> None:
    """Split back to the two parent heads (schema unchanged)."""
