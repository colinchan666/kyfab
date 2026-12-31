"""Integration tests for C task-event actor persistence and envelopes.

Reads OutboxEvent rows back from a fresh PostgreSQL session and verifies:
1. persisted actor_type / actor_id columns hold the real initiator;
2. A-08's build_domain_envelope maps them to a non-legacy envelope.actor;
3. both DomainEventEnvelope and TaskEventData pass Draft202012 + FormatChecker;
4. rolling back a business transaction leaves no task outbox row behind.
"""

import asyncio
import json
import os
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from jsonschema import Draft202012Validator, FormatChecker
from sqlalchemy import delete, func, select, update
from tests.integration.test_work_commands import PermissiveGuard

from kyfab.core.config import Settings
from kyfab.core.database import create_database
from kyfab.core.ids import new_id
from kyfab.modules.iam.models import Enterprise, Team, TeamMembership, User
from kyfab.modules.iam.service import AuthPrincipal
from kyfab.modules.platform.envelope import build_domain_envelope
from kyfab.modules.platform.models import AuditEvent, OutboxEvent
from kyfab.modules.work.models import (
    Project,
    ProjectMember,
    Task,
    TaskAcceptance,
    TaskExecutionAuthorization,
)
from kyfab.modules.work.projects import ProjectService
from kyfab.modules.work.service import TaskActor, TaskStateMachineService

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(
        os.getenv("KYFAB_RUN_INTEGRATION") != "1",
        reason="requires the local development services",
    ),
]

SCHEMAS = (
    Path(__file__).resolve().parents[4] / "packages" / "protocol" / "generated" / "json-schema"
)
ENVELOPE_SCHEMA = json.loads(
    (SCHEMAS / "DomainEventEnvelope.schema.json").read_text(encoding="utf-8")
)
TASK_EVENT_DATA_SCHEMA = json.loads(
    (SCHEMAS / "TaskEventData.schema.json").read_text(encoding="utf-8")
)

# (column_actor_type, column_actor_id, envelope_actor_dict)
ActorObservation = tuple[str | None, str | None, dict[str, Any]]


def _seed() -> tuple[Settings, dict[str, Any]]:
    async def run() -> tuple[Settings, dict[str, Any]]:
        settings = Settings(environment="test", _env_file=None)
        database = create_database(settings)
        suffix = uuid.uuid4().hex[:10]
        try:
            async with database.session_factory() as session:
                enterprise = Enterprise(
                    id=new_id(),
                    name=f"Actor Ent {suffix}",
                    slug=f"actor-ent-{suffix}",
                    status="active",
                    settings={},
                )
                session.add(enterprise)
                await session.flush()

                def make_user(tag: str) -> User:
                    return User(
                        id=new_id(),
                        enterprise_id=enterprise.id,
                        oidc_issuer="https://idp.example.test",
                        oidc_subject=f"{tag}-{suffix}",
                        email=f"{tag}-{suffix}@acme.example",
                        display_name=tag,
                        enterprise_role="member",
                        status="active",
                    )

                admin = make_user("admin")
                worker = make_user("worker")
                reviewer = make_user("reviewer")
                session.add_all([admin, worker, reviewer])
                await session.flush()

                team = Team(
                    id=new_id(),
                    enterprise_id=enterprise.id,
                    name="Actor team",
                    slug=f"actor-team-{suffix}",
                    status="active",
                )
                session.add(team)
                await session.flush()

                def make_project(name: str) -> Project:
                    project = Project(
                        id=new_id(),
                        enterprise_id=enterprise.id,
                        team_id=team.id,
                        name=name,
                        status="active",
                        state_version=1,
                        settings={},
                        created_by_user_id=admin.id,
                        manager_agent_id=new_id(),
                        manager_agent_version_id=new_id(),
                        manager_binding_id=new_id(),
                    )
                    session.add(project)
                    return project

                project_a = make_project("Actor project A")
                project_b = make_project("Actor project B")
                await session.flush()
                for project in (project_a, project_b):
                    session.add(
                        ProjectMember(
                            id=new_id(),
                            enterprise_id=enterprise.id,
                            project_id=project.id,
                            user_id=admin.id,
                            role="owner",
                        )
                    )
                session.add(
                    ProjectMember(
                        id=new_id(),
                        enterprise_id=enterprise.id,
                        project_id=project_b.id,
                        user_id=worker.id,
                        role="member",
                    )
                )
                await session.commit()
                data = {
                    "enterprise_id": enterprise.id,
                    "project_a_id": project_a.id,
                    "project_b_id": project_b.id,
                    "admin_id": admin.id,
                    "admin_email": admin.email,
                    "worker_id": worker.id,
                    "worker_email": worker.email,
                    "reviewer_id": reviewer.id,
                }
        finally:
            await database.dispose()
        return settings, data

    return asyncio.run(run())


def _cleanup(settings: Settings, data: dict[str, Any]) -> None:
    async def run() -> None:
        database = create_database(settings)
        try:
            async with database.session_factory() as session:
                ent_id = data["enterprise_id"]
                for model in (
                    OutboxEvent,
                    AuditEvent,
                    TaskExecutionAuthorization,
                    TaskAcceptance,
                    Task,
                    ProjectMember,
                    Project,
                    TeamMembership,
                    Team,
                    User,
                ):
                    await session.execute(delete(model).where(model.enterprise_id == ent_id))
                await session.execute(delete(Enterprise).where(Enterprise.id == ent_id))
                await session.commit()
        finally:
            await database.dispose()

    asyncio.run(run())


def _principal(data: dict[str, Any], who: str) -> AuthPrincipal:
    return AuthPrincipal(
        session_id=f"test-{who}",
        user_id=data[f"{who}_id"],
        enterprise_id=data["enterprise_id"],
        enterprise_role="owner" if who == "admin" else "member",
        email=data.get(f"{who}_email", f"{who}@acme.example"),
        display_name=who,
        enterprise_name="Acme",
        enterprise_slug="acme",
    )


async def _read_back_actors(
    settings: Settings, task_ids: list[str]
) -> tuple[int, dict[tuple[str, str], ActorObservation]]:
    """Read rows in a fresh session (no commit, ORM attrs stay attached)."""

    database = create_database(settings)
    try:
        async with database.session_factory() as session:
            rows = list(
                await session.scalars(
                    select(OutboxEvent).where(
                        OutboxEvent.aggregate_type == "task",
                        OutboxEvent.aggregate_id.in_(task_ids),
                    )
                )
            )
            envelope_validator = Draft202012Validator(
                ENVELOPE_SCHEMA, format_checker=FormatChecker()
            )
            data_validator = Draft202012Validator(
                TASK_EVENT_DATA_SCHEMA, format_checker=FormatChecker()
            )
            observations: dict[tuple[str, str], ActorObservation] = {}
            for row in rows:
                envelope = build_domain_envelope(row)
                envelope_validator.validate(envelope)
                data_validator.validate(envelope["data"])
                assert envelope["data"] == row.payload
                for key in ("actor", "actor_type", "actor_id", "cancelled_by"):
                    assert key not in envelope["data"]
                key = (row.aggregate_id, row.type)
                assert key not in observations, f"Duplicate event {key} in expectations"
                observations[key] = (
                    row.actor_type,
                    row.actor_id,
                    envelope["actor"],
                )
            return len(rows), observations
    finally:
        await database.dispose()


def _assert_observation(
    observation: ActorObservation | None, actor_type: str, actor_id: str
) -> None:
    assert observation is not None
    col_type, col_id, envelope_actor = observation
    assert (col_type, col_id) == (actor_type, actor_id)
    assert envelope_actor == {"type": actor_type, "id": actor_id}


def test_persisted_task_events_carry_real_actor_and_valid_envelopes() -> None:
    settings, data = _seed()
    admin_actor = TaskActor(type="user", id=data["admin_id"])
    worker_actor = TaskActor(type="user", id=data["worker_id"])
    reviewer_actor = TaskActor(type="user", id=data["reviewer_id"])
    agent_id = new_id()
    agent_actor = TaskActor(type="agent", id=agent_id)

    async def run() -> list[str]:
        database = create_database(settings)
        task_ids: list[str] = []
        try:
            async with database.session_factory() as session:
                service = TaskStateMachineService(session, PermissiveGuard())
                tasks = []
                for title in ("Human lifecycle", "Offer expiry", "Agent run"):
                    tasks.append(
                        await service.create_task(
                            enterprise_id=data["enterprise_id"],
                            project_id=data["project_a_id"],
                            title=title,
                            human_owner_id=data["admin_id"],
                            created_by=admin_actor,
                        )
                    )
                await session.commit()
                task_ids = [t.id for t in tasks]

            t1_id, t2_id, t3_id = task_ids

            async def step(fn: Any) -> None:
                async with database.session_factory() as session:
                    svc = TaskStateMachineService(session, PermissiveGuard())
                    await fn(svc)
                    await session.commit()

            await step(
                lambda s: s.offer_task(
                    task_id=t1_id,
                    expected_version=1,
                    actor=admin_actor,
                    assignee_type="user",
                    assignee_id=data["worker_id"],
                )
            )
            await step(
                lambda s: s.accept_task(task_id=t1_id, expected_version=2, actor=worker_actor)
            )
            await step(
                lambda s: s.start_task(task_id=t1_id, expected_version=3, actor=worker_actor)
            )
            await step(
                lambda s: s.submit_task(task_id=t1_id, expected_version=4, actor=worker_actor)
            )
            await step(
                lambda s: s.review_task(
                    task_id=t1_id,
                    expected_version=5,
                    actor=reviewer_actor,
                    decision="return",
                )
            )

            await step(
                lambda s: s.offer_task(
                    task_id=t2_id,
                    expected_version=1,
                    actor=admin_actor,
                    assignee_type="user",
                    assignee_id=data["worker_id"],
                )
            )
            async with database.session_factory() as session:
                await session.execute(
                    update(TaskAcceptance)
                    .where(TaskAcceptance.task_id == t2_id)
                    .values(expires_at=datetime.now(UTC) - timedelta(seconds=5))
                )
                await session.commit()
            await step(lambda s: s.expire_offer(task_id=t2_id))

            await step(
                lambda s: s.offer_task(
                    task_id=t3_id,
                    expected_version=1,
                    actor=admin_actor,
                    assignee_type="agent",
                    assignee_id=agent_id,
                )
            )
            await step(
                lambda s: s.accept_task(task_id=t3_id, expected_version=2, actor=agent_actor)
            )
            async with database.session_factory() as session:
                auth_id = await session.scalar(
                    select(TaskExecutionAuthorization.id).where(
                        TaskExecutionAuthorization.task_id == t3_id,
                        TaskExecutionAuthorization.status == "pending",
                    )
                )
            assert auth_id is not None
            await step(
                lambda s: s.decide_authorization(
                    authorization_id=auth_id,
                    expected_version=4,
                    actor=admin_actor,
                    decision="approve",
                )
            )
            await step(
                lambda s: s.run_started(
                    enterprise_id=data["enterprise_id"],
                    project_id=data["project_a_id"],
                    task_id=t3_id,
                    authorization_id=auth_id,
                    agent_id=agent_id,
                    agent_version_id=new_id(),
                    run_id=new_id(),
                    lease_expires_at=datetime.now(UTC) + timedelta(seconds=60),
                )
            )
            await step(lambda s: s.fail_execution(task_id=t3_id))
            return task_ids
        finally:
            await database.dispose()

    try:
        t1_id, t2_id, t3_id = asyncio.run(run())
        total, obs = asyncio.run(_read_back_actors(settings, [t1_id, t2_id, t3_id]))
        assert total == 13

        for (tid, etype), (actor_type, actor_id) in (
            ((t1_id, "task.offered"), ("user", data["admin_id"])),
            ((t1_id, "task.accepted"), ("user", data["worker_id"])),
            ((t1_id, "task.started"), ("user", data["worker_id"])),
            ((t1_id, "task.submitted"), ("user", data["worker_id"])),
            ((t1_id, "task.review_returned"), ("user", data["reviewer_id"])),
            ((t2_id, "task.offered"), ("user", data["admin_id"])),
            ((t2_id, "task.offer_expired"), ("system", "control-plane")),
            ((t3_id, "task.offered"), ("user", data["admin_id"])),
            ((t3_id, "task.accepted"), ("agent", agent_id)),
            ((t3_id, "task.authorization_requested"), ("agent", agent_id)),
            ((t3_id, "task.execution_authorized"), ("user", data["admin_id"])),
            ((t3_id, "task.started"), ("system", "control-plane")),
            ((t3_id, "task.execution_failed"), ("system", "control-plane")),
        ):
            _assert_observation(obs.get((tid, etype)), actor_type, actor_id)
    finally:
        _cleanup(settings, data)


def test_archive_and_member_removal_persist_acting_admin_not_subject() -> None:
    settings, data = _seed()
    admin_actor = TaskActor(type="user", id=data["admin_id"])
    admin_principal = _principal(data, "admin")

    async def run() -> tuple[list[str], str]:
        database = create_database(settings)
        try:
            async with database.session_factory() as session:
                service = TaskStateMachineService(session, PermissiveGuard())
                t_open = await service.create_task(
                    enterprise_id=data["enterprise_id"],
                    project_id=data["project_a_id"],
                    title="Open at archive",
                    human_owner_id=data["admin_id"],
                    created_by=admin_actor,
                )
                t_offered = await service.create_task(
                    enterprise_id=data["enterprise_id"],
                    project_id=data["project_a_id"],
                    title="Offered at archive",
                    human_owner_id=data["admin_id"],
                    created_by=admin_actor,
                )
                await service.offer_task(
                    task_id=t_offered.id,
                    expected_version=1,
                    actor=admin_actor,
                    assignee_type="user",
                    assignee_id=data["worker_id"],
                )
                t_release = await service.create_task(
                    enterprise_id=data["enterprise_id"],
                    project_id=data["project_b_id"],
                    title="Offered on member removal",
                    human_owner_id=data["admin_id"],
                    created_by=admin_actor,
                )
                await service.offer_task(
                    task_id=t_release.id,
                    expected_version=1,
                    actor=admin_actor,
                    assignee_type="user",
                    assignee_id=data["worker_id"],
                )
                await session.commit()
                archive_ids = [t_open.id, t_offered.id]
                release_id = t_release.id

            async with database.session_factory() as session:
                project_a = await session.get(Project, data["project_a_id"])
                assert project_a is not None
                version = project_a.state_version
            async with database.session_factory() as session:
                await ProjectService(session).update_project(
                    principal=admin_principal,
                    project_id=data["project_a_id"],
                    expected_version=version,
                    status="archived",
                )
                await session.commit()

            async with database.session_factory() as session:
                await ProjectService(session).remove_member(
                    principal=admin_principal,
                    project_id=data["project_b_id"],
                    user_id=data["worker_id"],
                )
                await session.commit()
            return archive_ids, release_id
        finally:
            await database.dispose()

    async def read_all(
        ids: list[str],
    ) -> tuple[int, dict[tuple[str, str], ActorObservation], dict[str, Any]]:
        database = create_database(settings)
        try:
            async with database.session_factory() as session:
                cancelled_payloads = list(
                    await session.scalars(
                        select(OutboxEvent.payload).where(
                            OutboxEvent.aggregate_id.in_(ids),
                            OutboxEvent.type == "task.cancelled",
                        )
                    )
                )
        finally:
            await database.dispose()
        total, obs = await _read_back_actors(settings, ids)
        return total, obs, {p["task_id"]: p for p in cancelled_payloads}

    try:
        archive_ids, release_id = asyncio.run(run())
        total, obs, payloads = asyncio.run(read_all(archive_ids + [release_id]))
        assert total == 5  # offered-open, offered-cancelled, cancelled-open, offer+decline
        # Two task.cancelled rows (each has its own task_id key).
        cancelled_entries = [(k, v) for k, v in obs.items() if k[1] == "task.cancelled"]
        assert len(cancelled_entries) == 2
        for (aggregate_id, _), observation in cancelled_entries:
            assert aggregate_id in archive_ids
            _assert_observation(observation, "user", data["admin_id"])
            assert payloads[aggregate_id]["reason"] == "project archived"

        _assert_observation(
            obs.get((release_id, "task.acceptance_declined")), "user", data["admin_id"]
        )
    finally:
        _cleanup(settings, data)


def test_rolled_back_task_command_leaves_no_outbox_row() -> None:
    settings, data = _seed()
    admin_actor = TaskActor(type="user", id=data["admin_id"])

    async def run() -> tuple[str, int, str]:
        database = create_database(settings)
        try:
            async with database.session_factory() as session:
                task = await TaskStateMachineService(session, PermissiveGuard()).create_task(
                    enterprise_id=data["enterprise_id"],
                    project_id=data["project_a_id"],
                    title="Rollback check",
                    human_owner_id=data["admin_id"],
                    created_by=admin_actor,
                )
                await session.commit()
                task_id = task.id

            async with database.session_factory() as session:
                await TaskStateMachineService(session, PermissiveGuard()).cancel_task(
                    task_id=task_id,
                    expected_version=1,
                    actor=admin_actor,
                    reason="will roll back",
                )
                # Outbox row is added to the transaction but never committed.
                await session.rollback()

            async with database.session_factory() as fresh:
                outbox_count = await fresh.scalar(
                    select(func.count())
                    .select_from(OutboxEvent)
                    .where(OutboxEvent.aggregate_id == task_id)
                )
                stored_task = await fresh.get(Task, task_id)
                assert stored_task is not None
                return task_id, int(outbox_count or 0), stored_task.status
        finally:
            await database.dispose()

    try:
        task_id, outbox_count, status = asyncio.run(run())
        assert status == "open"
        assert outbox_count == 0
    finally:
        _cleanup(settings, data)
