"""Create work.projects and work.project_members (C-02).

Revision ID: 0012_work_projects_members
Revises: 0011_work_tasks_state
Create Date: 2026-12-28

work.projects carries the contract-mandated manager reference columns
(manager_agent_id, manager_agent_version_id, manager_binding_id). The
binding row itself lands in agent.project_agent_bindings with the B
slice; until then these are plain UUIDs with no foreign key, and C-03
will re-point them at the real binding row. work.tasks gains its
project_id foreign key, promised by migration 0011.

project_members enforces uniqueness of (project_id, user_id); the
"at least one owner/admin" invariant is enforced by the service layer
because role updates and removals need row-level checks.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import context, op

revision: str = "0012_work_projects_members"
down_revision: str | Sequence[str] | None = "0011_work_tasks_state"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Create projects, project_members, and the tasks project foreign key."""

    op.create_table(
        "projects",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("enterprise_id", sa.Uuid(), nullable=False),
        sa.Column("team_id", sa.Uuid(), nullable=False),
        sa.Column("name", sa.String(length=200), nullable=False),
        sa.Column("description", sa.String(length=2000), nullable=True),
        sa.Column("status", sa.String(length=20), nullable=False),
        sa.Column(
            "settings",
            sa.JSON().with_variant(sa.dialects.postgresql.JSONB(), "postgresql"),
            nullable=False,
        ),
        sa.Column("created_by_user_id", sa.Uuid(), nullable=False),
        sa.Column("manager_agent_id", sa.Uuid(), nullable=False),
        sa.Column("manager_agent_version_id", sa.Uuid(), nullable=False),
        sa.Column("manager_binding_id", sa.Uuid(), nullable=False),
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
            name="fk_work_projects_enterprise_id",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["team_id"],
            ["iam.teams.id"],
            name="fk_work_projects_team_id",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["created_by_user_id"],
            ["iam.users.id"],
            name="fk_work_projects_created_by_user_id",
        ),
        sa.PrimaryKeyConstraint("id", name="pk_work_projects"),
        schema="work",
    )
    op.create_index(
        "ix_work_projects_enterprise_id",
        "projects",
        ["enterprise_id"],
        schema="work",
    )
    op.create_index(
        "ix_work_projects_team_id",
        "projects",
        ["team_id"],
        schema="work",
    )

    op.create_table(
        "project_members",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("enterprise_id", sa.Uuid(), nullable=False),
        sa.Column("project_id", sa.Uuid(), nullable=False),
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
            name="fk_work_project_members_enterprise_id",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["project_id"],
            ["work.projects.id"],
            name="fk_work_project_members_project_id",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["user_id"],
            ["iam.users.id"],
            name="fk_work_project_members_user_id",
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name="pk_work_project_members"),
        sa.UniqueConstraint(
            "project_id",
            "user_id",
            name="uq_work_project_members_project_user",
        ),
        schema="work",
    )
    op.create_index(
        "ix_work_project_members_project_id",
        "project_members",
        ["project_id"],
        schema="work",
    )
    op.create_index(
        "ix_work_project_members_enterprise_id",
        "project_members",
        ["enterprise_id"],
        schema="work",
    )
    op.create_index(
        "ix_work_project_members_user_id",
        "project_members",
        ["user_id"],
        schema="work",
    )

    if not context.is_offline_mode():
        # H-02 / ADR 0006: map legacy C-01 task projects from the reviewed
        # KYFAB_LEGACY_PROJECT_MAP file before validating the new FK. Fails
        # closed when tasks exist without complete real team/owner mappings.
        from kyfab.modules.work.legacy_mapping import apply_legacy_project_mapping

        apply_legacy_project_mapping(op.get_bind())

    op.create_foreign_key(
        "fk_work_tasks_project_id",
        source_table="tasks",
        referent_table="projects",
        local_cols=["project_id"],
        remote_cols=["id"],
        ondelete="CASCADE",
        source_schema="work",
        referent_schema="work",
    )


def downgrade() -> None:
    """Drop the tasks project foreign key, project_members, and projects."""

    op.drop_constraint(
        "fk_work_tasks_project_id",
        "tasks",
        schema="work",
        type_="foreignkey",
    )
    op.drop_index(
        "ix_work_project_members_user_id",
        table_name="project_members",
        schema="work",
    )
    op.drop_index(
        "ix_work_project_members_enterprise_id",
        table_name="project_members",
        schema="work",
    )
    op.drop_index(
        "ix_work_project_members_project_id",
        table_name="project_members",
        schema="work",
    )
    op.drop_table("project_members", schema="work")
    op.drop_index(
        "ix_work_projects_team_id",
        table_name="projects",
        schema="work",
    )
    op.drop_index(
        "ix_work_projects_enterprise_id",
        table_name="projects",
        schema="work",
    )
    op.drop_table("projects", schema="work")
