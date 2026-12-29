"""Integration tests for C task-event actor attribution at the outbox seam.

Verifies that every C task event resolves the right envelope actor (human
commander, worker agent, or system timer/Run driver, acting admin for project
cascades) while persisted payloads stay strictly TaskEventData-valid. Runs
against PostgreSQL when KYFAB_RUN_INTEGRATION=1.
"""

import asyncio
import json
import os
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import jsonschema
import pytest
from sqlalchemy import delete, select, update
from tests.integration.test_work_commands import PermissiveGuard

from kyfab.core.config import Settings
from kyfab.core.database import create_database
from kyfab.core.ids import new_id
from kyfab.modules.iam.models import Enterprise, Team, TeamMembership, User
from kyfab.modules.iam.service import AuthPrincipal
from kyfab.modules.platform.models import AuditEvent, OutboxEvent
from kyfab.modules.work import projects as projects_module
from kyfab.modules.work import service as service_module
from kyfab.modules.work.events import append_task_outbox_event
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
TASK_EVENT_DATA_SCHEMA = json.loads(
    (SCHEMAS / "TaskEventData.schema.json").read_text(encoding="utf-8")
)

ActorKey = tuple[str, str, str, str]  # (aggregate_id, event_type, actor_type, actor_id)


@pytest.fixture
def actor_spy(monkeypatch: pytest.MonkeyPatch) -> list[ActorKey]:
    calls: list[ActorKey] = []

    def spy(*args: Any, **kwargs: Any) -> OutboxEvent:
        calls.append(
            (
                kwargs["aggregate_id"],
                kwargs["event_type"],
                kwargs.get("actor_type", "system"),
                kwargs.get("actor_id", "control-plane"),
            )
        )
        return append_task_outbox_event(*args, **kwargs)

    monkeypatch.setattr(service_module, "append_task_outbox_event", spy)
    monkeypatch.setattr(projects_module, "append_task_outbox_event", spy)
    return calls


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
    user_id = data[f"{who}_id"]
    return AuthPrincipal(
        session_id=f"test-{who}",
        user_id=user_id,
        enterprise_id=data["enterprise_id"],
        enterprise_role="owner" if who == "admin" else "member",
        email=data.get(f"{who}_email", f"{who}@acme.example"),
        display_name=who,
        enterprise_name="Acme",
        enterprise_slug="acme",
    )


async def _load_outbox_payloads(settings: Settings, task_ids: list[str]) -> list[OutboxEvent]:
    database = create_database(settings)
    try:
        async with database.session_factory() as session:
            return list(
                await session.scalars(
                    select(OutboxEvent).where(
                        OutboxEvent.aggregate_type == "task",
                        OutboxEvent.aggregate_id.in_(task_ids),
                    )
                )
            )
    finally:
        await database.dispose()


def _assert_clean_task_payloads(events: list[OutboxEvent]) -> None:
    for event in events:
        jsonschema.validate(event.payload, TASK_EVENT_DATA_SCHEMA)
        assert "actor" not in event.payload
        assert "cancelled_by" not in event.payload


def test_task_events_resolve_human_agent_and_system_actors(
    actor_spy: list[ActorKey],
) -> None:
    settings, data = _seed()
    admin_actor = TaskActor(type="user", id=data["admin_id"])
    worker_actor = TaskActor(type="user", id=data["worker_id"])
    reviewer_actor = TaskActor(type="user", id=data["reviewer_id"])
    agent_id = new_id()
    agent_actor = TaskActor(type="agent", id=agent_id)

    async def run() -> tuple[list[str], dict[str, list[ActorKey]]]:
        database = create_database(settings)
        task_ids: list[str] = []
        try:
            async with database.session_factory() as session:
                service = TaskStateMachineService(session, PermissiveGuard())
                t1 = await service.create_task(
                    enterprise_id=data["enterprise_id"],
                    project_id=data["project_a_id"],
                    title="Human lifecycle",
                    human_owner_id=data["admin_id"],
                    created_by=admin_actor,
                )
                t2 = await service.create_task(
                    enterprise_id=data["enterprise_id"],
                    project_id=data["project_a_id"],
                    title="Offer expiry",
                    human_owner_id=data["admin_id"],
                    created_by=admin_actor,
                )
                t3 = await service.create_task(
                    enterprise_id=data["enterprise_id"],
                    project_id=data["project_a_id"],
                    title="Agent run",
                    human_owner_id=data["admin_id"],
                    created_by=admin_actor,
                )
                await session.commit()
                t1_id, t2_id, t3_id = t1.id, t2.id, t3.id
                task_ids.extend([t1_id, t2_id, t3_id])

            async def step(fn: Any) -> None:
                async with database.session_factory() as session:
                    svc = TaskStateMachineService(session, PermissiveGuard())
                    await fn(svc)
                    await session.commit()

            v = {"t1": 1}
            await step(
                lambda s: s.offer_task(
                    task_id=t1_id,
                    expected_version=1,
                    actor=admin_actor,
                    assignee_type="user",
                    assignee_id=data["worker_id"],
                )
            )
            v["t1"] += 1
            await step(
                lambda s: s.accept_task(task_id=t1_id, expected_version=v["t1"], actor=worker_actor)
            )
            v["t1"] += 1
            await step(
                lambda s: s.start_task(task_id=t1_id, expected_version=v["t1"], actor=worker_actor)
            )
            v["t1"] += 1
            await step(
                lambda s: s.submit_task(task_id=t1_id, expected_version=v["t1"], actor=worker_actor)
            )
            v["t1"] += 1
            await step(
                lambda s: s.review_task(
                    task_id=t1_id, expected_version=v["t1"], actor=reviewer_actor, decision="return"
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
            await step(lambda s: s.run_started(task_id=t3_id))
            await step(lambda s: s.fail_execution(task_id=t3_id))
        finally:
            await database.dispose()

        grouped: dict[str, list[ActorKey]] = {tid: [] for tid in task_ids}
        for aggregate_id, event_type, actor_type, actor_id in actor_spy:
            grouped[aggregate_id].append((aggregate_id, event_type, actor_type, actor_id))
        return task_ids, grouped

    try:
        task_ids, grouped = asyncio.run(run())
        t1_id, t2_id, t3_id = task_ids
        assert [c[1:] for c in grouped[t1_id]] == [
            ("task.offered", "user", data["admin_id"]),
            ("task.accepted", "user", data["worker_id"]),
            ("task.started", "user", data["worker_id"]),
            ("task.submitted", "user", data["worker_id"]),
            ("task.review_returned", "user", data["reviewer_id"]),
        ]
        assert [c[1:] for c in grouped[t2_id]] == [
            ("task.offered", "user", data["admin_id"]),
            ("task.offer_expired", "system", "control-plane"),
        ]
        assert [c[1:] for c in grouped[t3_id]] == [
            ("task.offered", "user", data["admin_id"]),
            ("task.accepted", "agent", agent_id),
            ("task.authorization_requested", "agent", agent_id),
            ("task.execution_authorized", "user", data["admin_id"]),
            ("task.started", "system", "control-plane"),
            ("task.execution_failed", "system", "control-plane"),
        ]
        persisted = asyncio.run(_load_outbox_payloads(settings, task_ids))
        assert len(persisted) == len(actor_spy)
        _assert_clean_task_payloads(persisted)
    finally:
        _cleanup(settings, data)


def test_archive_and_member_removal_attribute_acting_admin(
    actor_spy: list[ActorKey],
) -> None:
    settings, data = _seed()
    admin_actor = TaskActor(type="user", id=data["admin_id"])
    admin_principal = _principal(data, "admin")

    async def run() -> tuple[list[str], list[str], int]:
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
                release_ids = [t_release.id]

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

            actor_spy_before_release = len(actor_spy)
            async with database.session_factory() as session:
                await ProjectService(session).remove_member(
                    principal=admin_principal,
                    project_id=data["project_b_id"],
                    user_id=data["worker_id"],
                )
                await session.commit()
            return archive_ids, release_ids, actor_spy_before_release
        finally:
            await database.dispose()

    try:
        archive_ids, release_ids, release_start = asyncio.run(run())
        cancelled_calls = [c for c in actor_spy if c[1] == "task.cancelled"]
        assert len(cancelled_calls) == 2
        for aggregate_id, _, actor_type, actor_id in cancelled_calls:
            assert aggregate_id in archive_ids
            assert (actor_type, actor_id) == ("user", data["admin_id"])

        release_calls = [c for c in actor_spy[release_start:] if c[1] == "task.acceptance_declined"]
        assert len(release_calls) == 1
        assert release_calls[0][0] in release_ids
        # Attributed to the admin performing removal, not the removed member.
        assert release_calls[0][2:] == ("user", data["admin_id"])

        persisted = asyncio.run(_load_outbox_payloads(settings, archive_ids + release_ids))
        cancelled_rows = [e for e in persisted if e.type == "task.cancelled"]
        assert len(cancelled_rows) == 2
        for row in cancelled_rows:
            assert row.payload["reason"] == "project archived"
        _assert_clean_task_payloads(persisted)
    finally:
        _cleanup(settings, data)
