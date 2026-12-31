"""Integration tests for the task state machine service (C-01).

Runs against the local development PostgreSQL when
KYFAB_RUN_INTEGRATION=1; the guard is a permissive fake because project
roles land with C-02 (the real adapter wires A-05).
"""

import asyncio
import os
import uuid
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import delete, select

from kyfab.core.config import Settings
from kyfab.core.database import create_database
from kyfab.core.errors import DomainError
from kyfab.core.ids import new_id
from kyfab.modules.iam.models import Enterprise
from kyfab.modules.platform.models import OutboxEvent
from kyfab.modules.work.models import Project, Task, TaskAcceptance, TaskExecutionAuthorization
from kyfab.modules.work.service import TaskActor, TaskStateMachineService

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(
        os.getenv("KYFAB_RUN_INTEGRATION") != "1",
        reason="requires the local development services",
    ),
]


class PermissiveGuard:
    """Fake authorization port: allows every documented actor."""

    async def may_offer(self, *, task: Task, actor: TaskActor) -> bool:
        return True

    async def assignee_is_eligible(
        self,
        *,
        project_id: str,
        assignee_type: str,
        assignee_id: str,
    ) -> bool:
        return True

    async def may_accept(self, *, task: Task, actor: TaskActor) -> bool:
        return True

    async def may_start(self, *, task: Task, actor: TaskActor) -> bool:
        return True

    async def may_submit(self, *, task: Task, actor: TaskActor) -> bool:
        return True

    async def may_review(self, *, task: Task, actor: TaskActor) -> bool:
        return True

    async def may_cancel(self, *, task: Task, actor: TaskActor) -> bool:
        return True

    async def may_decide(self, *, task: Task, actor: TaskActor) -> bool:
        return True


async def _seed_enterprise() -> tuple[Settings, str, str]:
    settings = Settings(environment="test", _env_file=None)
    database = create_database(settings)
    suffix = uuid.uuid4().hex[:10]
    enterprise_id = new_id()
    owner_id = new_id()
    async with database.session_factory() as session:
        session.add(
            Enterprise(
                id=enterprise_id,
                name=f"Acme {suffix}",
                slug=f"acme-{suffix}",
                status="active",
                settings={},
            )
        )
        await session.commit()
    await database.dispose()
    return settings, enterprise_id, owner_id


async def _seed_project(database, enterprise_id: str) -> str:
    """C-02 gave tasks a real project FK; seed a team + project row per test."""

    from kyfab.modules.iam.models import Team, User

    project_id = new_id()
    team_id = new_id()
    creator_id = new_id()
    async with database.session_factory() as session:
        session.add(
            Team(
                id=team_id,
                enterprise_id=enterprise_id,
                name="Task host team",
                slug=f"task-host-{project_id[:8]}",
                status="active",
            )
        )
        session.add(
            User(
                id=creator_id,
                enterprise_id=enterprise_id,
                oidc_issuer="https://idp.example.test",
                oidc_subject=f"host-{project_id[:12]}",
                email=f"host-{project_id[:12]}@acme.example",
                display_name="Task Host",
                enterprise_role="member",
                status="active",
            )
        )
        await session.flush()
        session.add(
            Project(
                id=project_id,
                enterprise_id=enterprise_id,
                team_id=team_id,
                name="Task host project",
                status="active",
                settings={},
                created_by_user_id=creator_id,
                manager_agent_id=new_id(),
                manager_agent_version_id=new_id(),
                manager_binding_id=new_id(),
            )
        )
        await session.commit()
    return project_id


def test_task_human_lifecycle_persists_state_and_events() -> None:
    settings, enterprise_id, owner_id = asyncio.run(_seed_enterprise())
    asyncio.run(_run_human_lifecycle(settings, enterprise_id, owner_id))


async def _run_human_lifecycle(settings: Settings, enterprise_id: str, owner_id: str) -> None:
    database = create_database(settings)
    project_id = await _seed_project(database, enterprise_id)
    assignee_id = new_id()
    human = TaskActor(type="user", id=owner_id)
    assignee = TaskActor(type="user", id=assignee_id)
    try:
        async with database.session_factory() as session:
            service = TaskStateMachineService(session, PermissiveGuard())
            task = await service.create_task(
                enterprise_id=enterprise_id,
                project_id=project_id,
                title="Consolidate payment providers",
                human_owner_id=owner_id,
                created_by=human,
            )
            await session.commit()
            task_id = task.id

        async with database.session_factory() as session:
            service = TaskStateMachineService(session, PermissiveGuard())
            task = await service.offer_task(
                task_id=task_id,
                expected_version=1,
                actor=human,
                assignee_type="user",
                assignee_id=assignee_id,
            )
            await session.commit()
        assert task.status == "offered"
        assert task.state_version == 2

        async with database.session_factory() as session:
            service = TaskStateMachineService(session, PermissiveGuard())
            task = await service.accept_task(task_id=task_id, expected_version=2, actor=assignee)
            await session.commit()
        assert task.status == "accepted"
        assert task.state_version == 3

        async with database.session_factory() as session:
            service = TaskStateMachineService(session, PermissiveGuard())
            task = await service.start_task(task_id=task_id, expected_version=3, actor=assignee)
            await session.commit()
        assert task.status == "in_progress"

        async with database.session_factory() as session:
            service = TaskStateMachineService(session, PermissiveGuard())
            task = await service.submit_task(
                task_id=task_id,
                expected_version=4,
                actor=assignee,
                summary="Facade drafted",
            )
            await session.commit()
        assert task.status == "in_review"

        async with database.session_factory() as session:
            service = TaskStateMachineService(session, PermissiveGuard())
            task = await service.review_task(
                task_id=task_id,
                expected_version=5,
                actor=human,
                decision="approve",
            )
            await session.commit()
        assert task.status == "done"
        assert task.state_version == 6

        async with database.session_factory() as session:
            events = list(
                await session.scalars(
                    select(OutboxEvent)
                    .where(OutboxEvent.aggregate_id == task_id)
                    .order_by(OutboxEvent.occurred_at)
                )
            )
            assert [event.type for event in events] == [
                "task.offered",
                "task.accepted",
                "task.started",
                "task.submitted",
                "task.review_approved",
            ]
            offered_payload = events[0].payload
            assert offered_payload["from_state"] == "open"
            assert offered_payload["to_state"] == "offered"
            assert offered_payload["state_version"] == 2
            acceptances = list(
                await session.scalars(
                    select(TaskAcceptance).where(TaskAcceptance.task_id == task_id)
                )
            )
            assert [record.status for record in acceptances] == ["accepted"]
            assert acceptances[0].mode == "manual"
            authorizations = list(
                await session.scalars(
                    select(TaskExecutionAuthorization).where(
                        TaskExecutionAuthorization.task_id == task_id
                    )
                )
            )
            assert authorizations == []
    finally:
        await _cleanup(database, enterprise_id)


def test_task_agent_path_requires_human_authorization() -> None:
    settings, enterprise_id, owner_id = asyncio.run(_seed_enterprise())
    asyncio.run(_run_agent_lifecycle(settings, enterprise_id, owner_id))


async def _run_agent_lifecycle(settings: Settings, enterprise_id: str, owner_id: str) -> None:
    database = create_database(settings)
    project_id = await _seed_project(database, enterprise_id)
    worker_agent_id = new_id()
    human = TaskActor(type="user", id=owner_id)
    agent = TaskActor(type="agent", id=worker_agent_id)
    try:
        async with database.session_factory() as session:
            service = TaskStateMachineService(session, PermissiveGuard())
            task = await service.create_task(
                enterprise_id=enterprise_id,
                project_id=project_id,
                title="Draft provider comparison",
                human_owner_id=owner_id,
                created_by=human,
            )
            await session.commit()
            task_id = task.id

        async with database.session_factory() as session:
            service = TaskStateMachineService(session, PermissiveGuard())
            task = await service.offer_task(
                task_id=task_id,
                expected_version=1,
                actor=human,
                assignee_type="agent",
                assignee_id=worker_agent_id,
            )
            await session.commit()

        async with database.session_factory() as session:
            service = TaskStateMachineService(session, PermissiveGuard())
            task = await service.accept_task(task_id=task_id, expected_version=2, actor=agent)
            await session.commit()
        assert task.status == "pending_authorization"
        assert task.state_version == 4

        async with database.session_factory() as session:
            service = TaskStateMachineService(session, PermissiveGuard())
            authorization = await service.get_current_authorization(task_id)
            assert authorization is not None
            assert authorization.status == "pending"
            # Agent can never decide.
            with pytest.raises(DomainError) as error:
                await service.decide_authorization(
                    authorization_id=authorization.id,
                    expected_version=4,
                    actor=agent,
                    decision="approve",
                )
            assert error.value.code == "forbidden"
            await session.rollback()

        async with database.session_factory() as session:
            service = TaskStateMachineService(session, PermissiveGuard())
            authorization = await service.get_current_authorization(task_id)
            assert authorization is not None
            authorization_id = authorization.id
            task = await service.decide_authorization(
                authorization_id=authorization.id,
                expected_version=4,
                actor=human,
                decision="approve",
                scope={"repositories": ["acme/payment-facade"]},
                budget={"max_cost_units": 300},
            )
            await session.commit()
        assert task.status == "authorized"
        assert task.state_version == 5

        async with database.session_factory() as session:
            service = TaskStateMachineService(session, PermissiveGuard())
            # A Run can only start against the exact approved authorization.
            task = await service.run_started(
                enterprise_id=enterprise_id,
                project_id=project_id,
                task_id=task_id,
                authorization_id=authorization_id,
                agent_id=worker_agent_id,
                agent_version_id=new_id(),
                run_id=new_id(),
                lease_expires_at=datetime.now(UTC) + timedelta(seconds=60),
            )
            await session.commit()
        assert task.status == "in_progress"
        async with database.session_factory() as session:
            authorization = await TaskStateMachineService(
                session, PermissiveGuard()
            ).get_current_authorization(task_id)
            assert authorization is None  # consumed is no longer current
            row = await session.scalar(
                select(TaskExecutionAuthorization).where(
                    TaskExecutionAuthorization.task_id == task_id
                )
            )
            assert row is not None
            assert row.status == "consumed"
            assert row.scope == {"repositories": ["acme/payment-facade"]}

        async with database.session_factory() as session:
            service = TaskStateMachineService(session, PermissiveGuard())
            task = await service.run_submitted(task_id=task_id)
            await session.commit()
        assert task.status == "in_review"

        async with database.session_factory() as session:
            service = TaskStateMachineService(session, PermissiveGuard())
            task = await service.review_task(
                task_id=task_id,
                expected_version=task.state_version,
                actor=human,
                decision="approve",
            )
            await session.commit()
        assert task.status == "done"
    finally:
        await _cleanup(database, enterprise_id)


def test_version_conflicts_and_agent_task_guards() -> None:
    settings, enterprise_id, owner_id = asyncio.run(_seed_enterprise())
    asyncio.run(_run_conflicts(settings, enterprise_id, owner_id))


async def _run_conflicts(settings: Settings, enterprise_id: str, owner_id: str) -> None:
    database = create_database(settings)
    project_id = await _seed_project(database, enterprise_id)
    worker_agent_id = new_id()
    human = TaskActor(type="user", id=owner_id)
    agent = TaskActor(type="agent", id=worker_agent_id)
    try:
        async with database.session_factory() as session:
            service = TaskStateMachineService(session, PermissiveGuard())
            task = await service.create_task(
                enterprise_id=enterprise_id,
                project_id=project_id,
                title="Version guard task",
                human_owner_id=owner_id,
                created_by=human,
            )
            await session.commit()
            task_id = task.id

        async with database.session_factory() as session:
            service = TaskStateMachineService(session, PermissiveGuard())
            with pytest.raises(DomainError) as error:
                await service.offer_task(
                    task_id=task_id,
                    expected_version=99,
                    actor=human,
                    assignee_type="user",
                    assignee_id=owner_id,
                )
            await session.rollback()
            assert error.value.code == "state_conflict"

        # Agent-created tasks need an explicit human owner.
        async with database.session_factory() as session:
            service = TaskStateMachineService(session, PermissiveGuard())
            with pytest.raises(DomainError) as error:
                await service.create_task(
                    enterprise_id=enterprise_id,
                    project_id=project_id,
                    title="Agent task without owner",
                    human_owner_id=owner_id,
                    created_by=agent,
                )
            await session.rollback()
            assert error.value.code == "forbidden"

        # An agent offer accepted puts the task into pending_authorization;
        # the human start command is not applicable there.
        async with database.session_factory() as session:
            service = TaskStateMachineService(session, PermissiveGuard())
            task = await service.offer_task(
                task_id=task_id,
                expected_version=1,
                actor=human,
                assignee_type="agent",
                assignee_id=worker_agent_id,
            )
            await session.commit()
        async with database.session_factory() as session:
            service = TaskStateMachineService(session, PermissiveGuard())
            task = await service.accept_task(task_id=task_id, expected_version=2, actor=agent)
            await session.commit()
        async with database.session_factory() as session:
            service = TaskStateMachineService(session, PermissiveGuard())
            with pytest.raises(DomainError):
                await service.start_task(task_id=task_id, expected_version=4, actor=human)
            await session.rollback()

        # Cancelling revokes the pending authorization and closes the cycle.
        async with database.session_factory() as session:
            service = TaskStateMachineService(session, PermissiveGuard())
            task = await service.cancel_task(
                task_id=task_id,
                expected_version=4,
                actor=human,
                reason="Superseded",
            )
            await session.commit()
        assert task.status == "cancelled"
        async with database.session_factory() as session:
            row = await session.scalar(
                select(TaskExecutionAuthorization).where(
                    TaskExecutionAuthorization.task_id == task_id
                )
            )
            assert row is not None
            assert row.status == "revoked"
            acceptance = await session.scalar(
                select(TaskAcceptance).where(TaskAcceptance.task_id == task_id)
            )
            assert acceptance is not None
            assert acceptance.status == "superseded"
    finally:
        await _cleanup(database, enterprise_id)


def test_concurrent_decide_and_cancel_never_deadlock() -> None:
    settings, enterprise_id, owner_id = asyncio.run(_seed_enterprise())
    asyncio.run(_run_decide_vs_cancel(settings, enterprise_id, owner_id))


async def _run_decide_vs_cancel(settings: Settings, enterprise_id: str, owner_id: str) -> None:
    """decide_authorization and cancel_task race: exactly one wins, no deadlock."""

    database = create_database(settings)
    project_id = await _seed_project(database, enterprise_id)
    worker_agent_id = new_id()
    human = TaskActor(type="user", id=owner_id)
    agent = TaskActor(type="agent", id=worker_agent_id)
    try:
        async with database.session_factory() as session:
            service = TaskStateMachineService(session, PermissiveGuard())
            task = await service.create_task(
                enterprise_id=enterprise_id,
                project_id=project_id,
                title="Race task",
                human_owner_id=owner_id,
                created_by=human,
            )
            await session.commit()
            task_id = task.id
        async with database.session_factory() as session:
            service = TaskStateMachineService(session, PermissiveGuard())
            task = await service.offer_task(
                task_id=task_id,
                expected_version=1,
                actor=human,
                assignee_type="agent",
                assignee_id=worker_agent_id,
            )
            await session.commit()
        async with database.session_factory() as session:
            service = TaskStateMachineService(session, PermissiveGuard())
            task = await service.accept_task(task_id=task_id, expected_version=2, actor=agent)
            await session.commit()
        async with database.session_factory() as session:
            service = TaskStateMachineService(session, PermissiveGuard())
            authorization = await service.get_current_authorization(task_id)
        assert authorization is not None
        authorization_id = authorization.id

        async def _decide() -> None:
            async with database.session_factory() as session:
                service = TaskStateMachineService(session, PermissiveGuard())
                await service.decide_authorization(
                    authorization_id=authorization_id,
                    expected_version=4,
                    actor=human,
                    decision="approve",
                )
                await session.commit()

        async def _cancel() -> None:
            async with database.session_factory() as session:
                service = TaskStateMachineService(session, PermissiveGuard())
                await service.cancel_task(
                    task_id=task_id,
                    expected_version=4,
                    actor=human,
                    reason="Superseded",
                )
                await session.commit()

        # With the task-first lock order one command commits and the other
        # fails with a version conflict; the old authorization-first order
        # deadlocks both and this timeout fires.
        results = await asyncio.wait_for(
            asyncio.gather(_decide(), _cancel(), return_exceptions=True),
            timeout=15,
        )
        outcomes = [isinstance(result, DomainError) for result in results]
        assert outcomes == [True, False] or outcomes == [False, True], results
        winner = results[1] if outcomes[0] else results[0]
        assert winner is None
        loser = results[0] if outcomes[0] else results[1]
        assert isinstance(loser, DomainError)
        assert loser.code == "state_conflict"
    finally:
        await _cleanup(database, enterprise_id)


def test_fail_execution_targets_the_current_cycle_authorization() -> None:
    settings, enterprise_id, owner_id = asyncio.run(_seed_enterprise())
    asyncio.run(_run_two_execution_cycles(settings, enterprise_id, owner_id))


async def _run_two_execution_cycles(settings: Settings, enterprise_id: str, owner_id: str) -> None:
    """After a failed cycle, a second fail_execution must hit the new authorization."""

    database = create_database(settings)
    project_id = await _seed_project(database, enterprise_id)
    worker_agent_id = new_id()
    human = TaskActor(type="user", id=owner_id)
    agent = TaskActor(type="agent", id=worker_agent_id)

    async def _run_cycle(task_id: str) -> TaskExecutionAuthorization:
        """offer -> accept -> approve -> run_started; returns the authorization."""
        async with database.session_factory() as session:
            service = TaskStateMachineService(session, PermissiveGuard())
            task = await service.get_task(task_id)
            version = task.state_version
            await service.offer_task(
                task_id=task_id,
                expected_version=version,
                actor=human,
                assignee_type="agent",
                assignee_id=worker_agent_id,
            )
            await session.commit()
        async with database.session_factory() as session:
            service = TaskStateMachineService(session, PermissiveGuard())
            task = await service.get_task(task_id)
            await service.accept_task(
                task_id=task_id, expected_version=task.state_version, actor=agent
            )
            await session.commit()
            authorization = await service.get_current_authorization(task_id)
            assert authorization is not None
            authorization_id = authorization.id
        async with database.session_factory() as session:
            service = TaskStateMachineService(session, PermissiveGuard())
            task = await service.get_task(task_id)
            await service.decide_authorization(
                authorization_id=authorization_id,
                expected_version=task.state_version,
                actor=human,
                decision="approve",
            )
            await session.commit()
        async with database.session_factory() as session:
            service = TaskStateMachineService(session, PermissiveGuard())
            await service.run_started(
                enterprise_id=enterprise_id,
                project_id=project_id,
                task_id=task_id,
                authorization_id=authorization_id,
                agent_id=worker_agent_id,
                agent_version_id=new_id(),
                run_id=new_id(),
                lease_expires_at=datetime.now(UTC) + timedelta(seconds=60),
            )
            await session.commit()
        async with database.session_factory() as session:
            authorization = await session.scalar(
                select(TaskExecutionAuthorization).where(
                    TaskExecutionAuthorization.id == authorization_id
                )
            )
            assert authorization is not None
            return authorization

    try:
        async with database.session_factory() as session:
            service = TaskStateMachineService(session, PermissiveGuard())
            task = await service.create_task(
                enterprise_id=enterprise_id,
                project_id=project_id,
                title="Two execution cycles",
                human_owner_id=owner_id,
                created_by=human,
            )
            await session.commit()
            task_id = task.id

        first = await _run_cycle(task_id)
        async with database.session_factory() as session:
            service = TaskStateMachineService(session, PermissiveGuard())
            task = await service.fail_execution(task_id=task_id)
            await session.commit()
        assert task.status == "open"

        second = await _run_cycle(task_id)
        async with database.session_factory() as session:
            service = TaskStateMachineService(session, PermissiveGuard())
            task = await service.fail_execution(task_id=task_id)
            await session.commit()
        assert task.status == "open"

        # The second failure must reference the second cycle's authorization,
        # and the old cycle's authorization must stay untouched by it.
        async with database.session_factory() as session:
            events = list(
                await session.scalars(
                    select(OutboxEvent)
                    .where(OutboxEvent.aggregate_id == task_id)
                    .order_by(OutboxEvent.occurred_at)
                )
            )
            failures = [event for event in events if event.type == "task.execution_failed"]
            assert len(failures) == 2
            assert failures[0].payload["authorization_id"] == first.id
            assert failures[1].payload["authorization_id"] == second.id
            row = await session.scalar(
                select(TaskExecutionAuthorization).where(TaskExecutionAuthorization.id == second.id)
            )
            assert row is not None
            assert row.state_version == 3
            # created(1) + approved(2) + consumed(3); a consumed row is not
            # bumped again by the failure, so it stays at 3.
            old = await session.scalar(
                select(TaskExecutionAuthorization).where(TaskExecutionAuthorization.id == first.id)
            )
            assert old is not None
            assert old.state_version == 3  # unchanged by the second failure
    finally:
        await _cleanup(database, enterprise_id)


def test_start_and_submit_reject_agent_actors_even_with_permissive_guard() -> None:
    settings, enterprise_id, owner_id = asyncio.run(_seed_enterprise())
    asyncio.run(_run_agent_actor_boundary(settings, enterprise_id, owner_id))


async def _run_agent_actor_boundary(settings: Settings, enterprise_id: str, owner_id: str) -> None:
    """start/submit are human-only commands regardless of the guard's answer."""

    database = create_database(settings)
    project_id = await _seed_project(database, enterprise_id)
    assignee_id = new_id()
    human = TaskActor(type="user", id=owner_id)
    assignee = TaskActor(type="user", id=assignee_id)
    try:
        async with database.session_factory() as session:
            service = TaskStateMachineService(session, PermissiveGuard())
            task = await service.create_task(
                enterprise_id=enterprise_id,
                project_id=project_id,
                title="Actor boundary task",
                human_owner_id=owner_id,
                created_by=human,
            )
            await session.commit()
            task_id = task.id
        async with database.session_factory() as session:
            service = TaskStateMachineService(session, PermissiveGuard())
            task = await service.offer_task(
                task_id=task_id,
                expected_version=1,
                actor=human,
                assignee_type="user",
                assignee_id=assignee_id,
            )
            await session.commit()
        async with database.session_factory() as session:
            service = TaskStateMachineService(session, PermissiveGuard())
            task = await service.accept_task(task_id=task_id, expected_version=2, actor=assignee)
            await session.commit()

        agent = TaskActor(type="agent", id=new_id())
        async with database.session_factory() as session:
            service = TaskStateMachineService(session, PermissiveGuard())
            with pytest.raises(DomainError) as error:
                await service.start_task(task_id=task_id, expected_version=3, actor=agent)
            await session.rollback()
        assert error.value.code == "forbidden"

        async with database.session_factory() as session:
            service = TaskStateMachineService(session, PermissiveGuard())
            task = await service.start_task(task_id=task_id, expected_version=3, actor=assignee)
            await session.commit()
        async with database.session_factory() as session:
            service = TaskStateMachineService(session, PermissiveGuard())
            with pytest.raises(DomainError) as error:
                await service.submit_task(task_id=task_id, expected_version=4, actor=agent)
            await session.rollback()
        assert error.value.code == "forbidden"
    finally:
        await _cleanup(database, enterprise_id)


async def _cleanup(database, enterprise_id: str) -> None:
    async with database.session_factory() as session:
        await session.execute(delete(OutboxEvent).where(OutboxEvent.enterprise_id == enterprise_id))
        await session.execute(
            delete(TaskExecutionAuthorization).where(
                TaskExecutionAuthorization.enterprise_id == enterprise_id
            )
        )
        await session.execute(
            delete(TaskAcceptance).where(TaskAcceptance.enterprise_id == enterprise_id)
        )
        await session.execute(delete(Task).where(Task.enterprise_id == enterprise_id))
        await session.execute(delete(Project).where(Project.enterprise_id == enterprise_id))
        await session.execute(delete(Enterprise).where(Enterprise.id == enterprise_id))
        await session.commit()
    await database.dispose()
