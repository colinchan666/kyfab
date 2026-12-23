"""Create work schema task state machine tables.

Revision ID: 0011_work_tasks_state
Revises: 0010_service_credentials
Create Date: 2026-12-23

task_acceptances and task_execution_authorizations carry partial unique
indexes enforcing the state-machine invariants: one current acceptance
(offered/accepted) and one pending/approved authorization per task.

project_id is a plain indexed UUID: work.projects lands with C-02, which
will add the foreign key. enterprise_id references iam.enterprises.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0011_work_tasks_state"
down_revision: str | Sequence[str] | None = "0010_service_credentials"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Create tasks, task_acceptances, and task_execution_authorizations."""

    op.execute("CREATE SCHEMA IF NOT EXISTS work")

    op.create_table(
        "tasks",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("enterprise_id", sa.Uuid(), nullable=False),
        sa.Column("project_id", sa.Uuid(), nullable=False),
        sa.Column("parent_task_id", sa.Uuid(), nullable=True),
        sa.Column("human_owner_id", sa.Uuid(), nullable=False),
        sa.Column("created_by_type", sa.String(length=20), nullable=False),
        sa.Column("created_by_id", sa.Uuid(), nullable=False),
        sa.Column("assignee_type", sa.String(length=20), nullable=True),
        sa.Column("assignee_id", sa.Uuid(), nullable=True),
        sa.Column("title", sa.String(length=300), nullable=False),
        sa.Column("description", sa.String(length=10000), nullable=True),
        sa.Column("status", sa.String(length=30), nullable=False),
        sa.Column("state_version", sa.Integer(), nullable=False),
        sa.Column("offer_expires_at", sa.DateTime(timezone=True), nullable=True),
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
            name="fk_work_tasks_enterprise_id",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["parent_task_id"],
            ["work.tasks.id"],
            name="fk_work_tasks_parent_task_id",
        ),
        sa.PrimaryKeyConstraint("id", name="pk_work_tasks"),
        schema="work",
    )
    op.create_index(
        "ix_work_tasks_project_status",
        "tasks",
        ["project_id", "status"],
        schema="work",
    )
    op.create_index(
        "ix_work_tasks_project_owner_status",
        "tasks",
        ["project_id", "human_owner_id", "status"],
        schema="work",
    )
    op.create_index(
        "ix_work_tasks_project_assignee",
        "tasks",
        ["project_id", "assignee_type", "assignee_id"],
        schema="work",
    )
    op.create_index("ix_work_tasks_enterprise_id", "tasks", ["enterprise_id"], schema="work")

    op.create_table(
        "task_acceptances",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("enterprise_id", sa.Uuid(), nullable=False),
        sa.Column("project_id", sa.Uuid(), nullable=False),
        sa.Column("task_id", sa.Uuid(), nullable=False),
        sa.Column("actor_type", sa.String(length=20), nullable=False),
        sa.Column("actor_id", sa.Uuid(), nullable=False),
        sa.Column("mode", sa.String(length=10), nullable=False),
        sa.Column("status", sa.String(length=20), nullable=False),
        sa.Column("offered_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("accepted_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("declined_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("reason", sa.String(length=500), nullable=True),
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
            name="fk_work_task_acceptances_enterprise_id",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["task_id"],
            ["work.tasks.id"],
            name="fk_work_task_acceptances_task_id",
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name="pk_work_task_acceptances"),
        schema="work",
    )
    op.create_index(
        "ix_work_task_acceptances_task_id",
        "task_acceptances",
        ["task_id"],
        schema="work",
    )
    op.create_index(
        "ix_work_task_acceptances_enterprise_id",
        "task_acceptances",
        ["enterprise_id"],
        schema="work",
    )
    op.create_index(
        "uq_work_task_acceptances_task_current",
        "task_acceptances",
        ["task_id"],
        unique=True,
        postgresql_where=sa.text("status IN ('offered', 'accepted')"),
        schema="work",
    )

    op.create_table(
        "task_execution_authorizations",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("enterprise_id", sa.Uuid(), nullable=False),
        sa.Column("project_id", sa.Uuid(), nullable=False),
        sa.Column("task_id", sa.Uuid(), nullable=False),
        sa.Column("acceptance_id", sa.Uuid(), nullable=False),
        sa.Column("worker_agent_id", sa.Uuid(), nullable=False),
        sa.Column("agent_version_id", sa.Uuid(), nullable=True),
        sa.Column("status", sa.String(length=20), nullable=False),
        sa.Column("state_version", sa.Integer(), nullable=False),
        sa.Column("scope", postgresql.JSONB(), nullable=False),
        sa.Column("budget", postgresql.JSONB(), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("decided_by_user_id", sa.Uuid(), nullable=True),
        sa.Column("decided_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("consumed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("revoked_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["enterprise_id"],
            ["iam.enterprises.id"],
            name="fk_work_task_exec_auth_enterprise_id",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["task_id"],
            ["work.tasks.id"],
            name="fk_work_task_exec_auth_task_id",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["acceptance_id"],
            ["work.task_acceptances.id"],
            name="fk_work_task_exec_auth_acceptance_id",
        ),
        sa.PrimaryKeyConstraint("id", name="pk_work_task_exec_auth"),
        schema="work",
    )
    op.create_index(
        "ix_work_task_exec_auth_task_id",
        "task_execution_authorizations",
        ["task_id"],
        schema="work",
    )
    op.create_index(
        "ix_work_task_exec_auth_enterprise_id",
        "task_execution_authorizations",
        ["enterprise_id"],
        schema="work",
    )
    op.create_index(
        "uq_work_task_exec_auth_task_current",
        "task_execution_authorizations",
        ["task_id"],
        unique=True,
        postgresql_where=sa.text("status IN ('pending', 'approved')"),
        schema="work",
    )


def downgrade() -> None:
    """Drop the task state machine tables and the work schema."""

    op.drop_index(
        "uq_work_task_exec_auth_task_current",
        table_name="task_execution_authorizations",
        schema="work",
    )
    op.drop_index(
        "ix_work_task_exec_auth_enterprise_id",
        table_name="task_execution_authorizations",
        schema="work",
    )
    op.drop_index(
        "ix_work_task_exec_auth_task_id",
        table_name="task_execution_authorizations",
        schema="work",
    )
    op.drop_table("task_execution_authorizations", schema="work")
    op.drop_index(
        "uq_work_task_acceptances_task_current",
        table_name="task_acceptances",
        schema="work",
    )
    op.drop_index(
        "ix_work_task_acceptances_enterprise_id",
        table_name="task_acceptances",
        schema="work",
    )
    op.drop_index("ix_work_task_acceptances_task_id", table_name="task_acceptances", schema="work")
    op.drop_table("task_acceptances", schema="work")
    op.drop_index("ix_work_tasks_enterprise_id", table_name="tasks", schema="work")
    op.drop_index("ix_work_tasks_project_assignee", table_name="tasks", schema="work")
    op.drop_index("ix_work_tasks_project_owner_status", table_name="tasks", schema="work")
    op.drop_index("ix_work_tasks_project_status", table_name="tasks", schema="work")
    op.drop_table("tasks", schema="work")
    op.execute("DROP SCHEMA IF EXISTS work CASCADE")
