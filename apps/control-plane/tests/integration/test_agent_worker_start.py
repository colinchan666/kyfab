"""H-01 integration tests for B: worker start transaction and run cancellation.

Runs against local PostgreSQL when KYFAB_RUN_INTEGRATION=1. C's production
``WorkerAuthorizationPort`` has not landed on this branch yet, so these tests
use a **test-local DB-backed reference adapter** implementing the shared port
semantics against the real ``work`` tables and C's state-machine service. It
exercises real row locks, transactions and rollbacks; it is not a substitute
for C's adapter and must be replaced when C lands the real one.

B owns here: BC-1 start-wins, BC-3 start rollback, and the B3
UnstartedRunPort adapter behaviour.
"""

from __future__ import annotations

import asyncio
import os
import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any, cast

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from kyfab.core.config import Settings
from kyfab.core.database import create_database
from kyfab.core.errors import DomainError
from kyfab.core.ids import new_id
from kyfab.modules.agent.gateway import GatewayService, NodeConnection
from kyfab.modules.agent.models import GatewayCommand, Run, Runtime
from kyfab.modules.agent.ports import AuthorizationSnapshot
from kyfab.modules.agent.run_port import AUTHORIZATION_WITHDRAWN_REASON, UnstartedRunAdapter
from kyfab.modules.iam.models import Enterprise, Team, User
from kyfab.modules.platform.models import OutboxEvent
from kyfab.modules.work.models import Project, Task, TaskAcceptance, TaskExecutionAuthorization
from kyfab.modules.work.service import TaskStateMachineService

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(
        os.getenv("KYFAB_RUN_INTEGRATION") != "1",
        reason="requires the local development services",
    ),
]


class _Guard:
    """Permissive guard: run_started never consults the task guard."""

    async def may_offer(self, **kwargs: Any) -> bool:
        return True

    async def assignee_is_eligible(self, **kwargs: Any) -> bool:
        return True

    async def may_accept(self, **kwargs: Any) -> bool:
        return True

    async def may_start(self, **kwargs: Any) -> bool:
        return True

    async def may_submit(self, **kwargs: Any) -> bool:
        return True

    async def may_review(self, **kwargs: Any) -> bool:
        return True

    async def may_cancel(self, **kwargs: Any) -> bool:
        return True

    async def may_decide(self, **kwargs: Any) -> bool:
        return True


class ReferenceWorkAuthorizationPort:
    """Test-local DB-backed reference implementation of C's port contract.

    Lock order: Task FOR UPDATE, then Authorization FOR UPDATE. Never
    consumes in assert; consumes in run_started via C's real service so the
    task transition and task outbox event are the production C code path.
    """

    def __init__(self) -> None:
        self._guard = _Guard()

    async def _lock_task_and_authorization(
        self,
        session: AsyncSession,
        *,
        enterprise_id: str,
        project_id: str,
        task_id: str,
        authorization_id: str,
    ) -> tuple[Task, TaskExecutionAuthorization]:
        task = await session.scalar(
            select(Task)
            .where(Task.id == task_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if (
            task is None
            or str(task.enterprise_id) != str(enterprise_id)
            or str(task.project_id) != str(project_id)
        ):
            raise DomainError("state_conflict", "task does not match")
        authorization = await session.scalar(
            select(TaskExecutionAuthorization)
            .where(TaskExecutionAuthorization.id == authorization_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if (
            authorization is None
            or str(authorization.enterprise_id) != str(enterprise_id)
            or str(authorization.project_id) != str(project_id)
            or str(authorization.task_id) != str(task_id)
        ):
            raise DomainError("state_conflict", "authorization does not match")
        return task, authorization

    async def _verify(
        self,
        session: AsyncSession,
        *,
        task: Task,
        authorization: TaskExecutionAuthorization,
        agent_id: str,
        agent_version_id: str,
    ) -> None:
        if str(authorization.worker_agent_id) != str(agent_id) or str(
            authorization.agent_version_id
        ) != str(agent_version_id):
            raise DomainError("state_conflict", "authorization belongs to another agent")
        if authorization.status != "approved" or authorization.consumed_at is not None:
            raise DomainError("state_conflict", "authorization is not approved/unconsumed")
        if authorization.revoked_at is not None:
            raise DomainError("state_conflict", "authorization is revoked")
        now = datetime.now(UTC)
        if authorization.expires_at is None or authorization.expires_at <= now:
            raise DomainError("state_conflict", "authorization has expired")
        if task.status != "authorized":
            raise DomainError("state_conflict", "task is not awaiting a run start")
        acceptance = await session.get(
            TaskAcceptance, authorization.acceptance_id, populate_existing=True
        )
        if (
            acceptance is None
            or acceptance.status != "accepted"
            or str(acceptance.task_id) != str(task.id)
            or str(acceptance.actor_id) != str(agent_id)
        ):
            raise DomainError("state_conflict", "acceptance is not the current accepted one")

    async def assert_authorization_startable(
        self,
        session: AsyncSession,
        *,
        enterprise_id: str,
        project_id: str,
        task_id: str,
        authorization_id: str,
        agent_id: str,
        agent_version_id: str,
    ) -> AuthorizationSnapshot:
        task, authorization = await self._lock_task_and_authorization(
            session,
            enterprise_id=enterprise_id,
            project_id=project_id,
            task_id=task_id,
            authorization_id=authorization_id,
        )
        await self._verify(
            session,
            task=task,
            authorization=authorization,
            agent_id=agent_id,
            agent_version_id=agent_version_id,
        )
        assert authorization.expires_at is not None
        return AuthorizationSnapshot(
            authorization_id=str(authorization.id),
            acceptance_id=str(authorization.acceptance_id),
            expires_at=authorization.expires_at,
        )

    async def run_started(
        self,
        session: AsyncSession,
        *,
        enterprise_id: str,
        project_id: str,
        task_id: str,
        authorization_id: str,
        agent_id: str,
        agent_version_id: str,
        run_id: str,
        lease_expires_at: datetime,
    ) -> datetime:
        task, authorization = await self._lock_task_and_authorization(
            session,
            enterprise_id=enterprise_id,
            project_id=project_id,
            task_id=task_id,
            authorization_id=authorization_id,
        )
        await self._verify(
            session,
            task=task,
            authorization=authorization,
            agent_id=agent_id,
            agent_version_id=agent_version_id,
        )
        # Both deadlines are checked against one control-plane UTC instant.
        now = datetime.now(UTC)
        lease_deadline = (
            lease_expires_at
            if lease_expires_at.tzinfo is not None
            else lease_expires_at.replace(tzinfo=UTC)
        )
        if lease_deadline <= now:
            raise DomainError("state_conflict", "lease has expired")
        if authorization.expires_at is None or authorization.expires_at <= now:
            raise DomainError("state_conflict", "authorization has expired")
        # C's production start transition (task -> in_progress, authorization
        # -> consumed, Task Outbox event) inside this same transaction.
        await TaskStateMachineService(session, self._guard).run_started(task_id=str(task.id))
        await session.flush()
        consumed = await session.scalar(
            select(TaskExecutionAuthorization)
            .where(TaskExecutionAuthorization.id == authorization_id)
            .execution_options(populate_existing=True)
        )
        assert consumed is not None and consumed.consumed_at is not None
        return consumed.consumed_at


class FailAfterConsumePort(ReferenceWorkAuthorizationPort):
    """BC-3: C consumes, then B's write of Run.started_at fails."""

    async def run_started(self, session: AsyncSession, **kwargs: Any) -> datetime:
        await super().run_started(session, **kwargs)
        raise RuntimeError("simulated B write failure after C consume")


def _connection(runtime_id: str, sent: list[dict[str, Any]]) -> NodeConnection:
    async def send_json(frame: dict[str, Any]) -> None:
        sent.append(frame)

    return NodeConnection(
        runtime=cast(Any, SimpleNamespace(id=runtime_id)),
        credential_service=cast(Any, None),
        send_json=send_json,
    )


def _started_frame(run_id: str, lease_id: str) -> dict[str, Any]:
    return {
        "protocol_version": 1,
        "message_id": f"m-{new_id()}",
        "type": "run.started",
        "command_id": None,
        "correlation_id": None,
        "payload": {"run_id": run_id, "lease_id": lease_id},
    }


async def _seed_flow(
    *,
    run_status: str = "leased",
    auth_expires_in: timedelta = timedelta(minutes=5),
    lease_expires_in: timedelta = timedelta(minutes=5),
    started_at: datetime | None = None,
) -> tuple[Settings, dict[str, str]]:
    settings = Settings(environment="test", _env_file=None)
    database = create_database(settings)
    suffix = uuid.uuid4().hex[:10]
    now = datetime.now(UTC)
    ids = {
        key: new_id()
        for key in (
            "enterprise_id",
            "team_id",
            "user_id",
            "project_id",
            "task_id",
            "acceptance_id",
            "auth_id",
            "agent_id",
            "agent_version_id",
            "binding_id",
            "runtime_id",
            "run_id",
        )
    }
    ids["lease_id"] = f"lease-{new_id()}"
    async with database.session_factory() as session:
        session.add(
            Enterprise(
                id=ids["enterprise_id"],
                name=f"Acme {suffix}",
                slug=f"acme-{suffix}",
                status="active",
                settings={},
            )
        )
        session.add(
            Team(
                id=ids["team_id"],
                enterprise_id=ids["enterprise_id"],
                name="H-01 team",
                slug=f"h01-{suffix}",
                status="active",
            )
        )
        session.add(
            User(
                id=ids["user_id"],
                enterprise_id=ids["enterprise_id"],
                oidc_issuer="https://idp.example.test",
                oidc_subject=f"h01-{suffix}",
                email=f"h01-{suffix}@acme.example",
                display_name="H-01 Owner",
                enterprise_role="member",
                status="active",
            )
        )
        await session.flush()
        session.add(
            Project(
                id=ids["project_id"],
                enterprise_id=ids["enterprise_id"],
                team_id=ids["team_id"],
                name="H-01 project",
                status="active",
                settings={},
                created_by_user_id=ids["user_id"],
                manager_agent_id=new_id(),
                manager_agent_version_id=new_id(),
                manager_binding_id=new_id(),
            )
        )
        await session.flush()
        session.add(
            Task(
                id=ids["task_id"],
                enterprise_id=ids["enterprise_id"],
                project_id=ids["project_id"],
                human_owner_id=ids["user_id"],
                created_by_type="user",
                created_by_id=ids["user_id"],
                assignee_type="agent",
                assignee_id=ids["agent_id"],
                title="H-01 worker task",
                description=None,
                status="authorized",
                state_version=3,
            )
        )
        session.add(
            TaskAcceptance(
                id=ids["acceptance_id"],
                enterprise_id=ids["enterprise_id"],
                project_id=ids["project_id"],
                task_id=ids["task_id"],
                actor_type="agent",
                actor_id=ids["agent_id"],
                mode="manual",
                status="accepted",
                offered_at=now,
                expires_at=now + timedelta(days=1),
                accepted_at=now,
            )
        )
        await session.flush()
        session.add(
            TaskExecutionAuthorization(
                id=ids["auth_id"],
                enterprise_id=ids["enterprise_id"],
                project_id=ids["project_id"],
                task_id=ids["task_id"],
                acceptance_id=ids["acceptance_id"],
                worker_agent_id=ids["agent_id"],
                agent_version_id=ids["agent_version_id"],
                status="approved",
                state_version=1,
                scope={},
                budget={},
                expires_at=now + auth_expires_in,
                decided_by_user_id=ids["user_id"],
                decided_at=now,
            )
        )
        session.add(
            Runtime(
                id=ids["runtime_id"],
                enterprise_id=ids["enterprise_id"],
                name="H-01 node",
                owner_type="user",
                owner_id=ids["user_id"],
                status="online",
                last_seen_at=now,
            )
        )
        await session.flush()
        session.add(
            Run(
                id=ids["run_id"],
                enterprise_id=ids["enterprise_id"],
                project_id=ids["project_id"],
                task_id=ids["task_id"],
                agent_id=ids["agent_id"],
                agent_version_id=ids["agent_version_id"],
                project_agent_binding_id=ids["binding_id"],
                runtime_id=None if run_status == "queued" else ids["runtime_id"],
                kind="worker",
                status=run_status,
                authorization_id=ids["auth_id"],
                lease_id=ids["lease_id"],
                lease_expires_at=now + lease_expires_in,
                started_at=started_at,
            )
        )
        await session.commit()
    await database.dispose()
    return settings, ids


async def _add_extra_flow(
    session: AsyncSession,
    base: dict[str, str],
    *,
    kind: str = "worker",
    status: str = "leased",
    with_authorization: bool = True,
    started_at: datetime | None = None,
) -> dict[str, str]:
    """Add one more task/acceptance/authorization/run to the same project."""

    now = datetime.now(UTC)
    ids = {key: new_id() for key in ("task_id", "acceptance_id", "auth_id", "run_id", "agent_id")}
    ids["lease_id"] = f"lease-{new_id()}"
    ids["agent_id"] = base["agent_id"]
    if with_authorization:
        session.add(
            Task(
                id=ids["task_id"],
                enterprise_id=base["enterprise_id"],
                project_id=base["project_id"],
                human_owner_id=base["user_id"],
                created_by_type="user",
                created_by_id=base["user_id"],
                assignee_type="agent",
                assignee_id=base["agent_id"],
                title="Extra H-01 task",
                description=None,
                status="authorized",
                state_version=3,
            )
        )
        session.add(
            TaskAcceptance(
                id=ids["acceptance_id"],
                enterprise_id=base["enterprise_id"],
                project_id=base["project_id"],
                task_id=ids["task_id"],
                actor_type="agent",
                actor_id=base["agent_id"],
                mode="manual",
                status="accepted",
                offered_at=now,
                expires_at=now + timedelta(days=1),
                accepted_at=now,
            )
        )
        await session.flush()
        session.add(
            TaskExecutionAuthorization(
                id=ids["auth_id"],
                enterprise_id=base["enterprise_id"],
                project_id=base["project_id"],
                task_id=ids["task_id"],
                acceptance_id=ids["acceptance_id"],
                worker_agent_id=base["agent_id"],
                agent_version_id=base["agent_version_id"],
                status="approved",
                state_version=1,
                scope={},
                budget={},
                expires_at=now + timedelta(minutes=5),
                decided_by_user_id=base["user_id"],
                decided_at=now,
            )
        )
        await session.flush()
    session.add(
        Run(
            id=ids["run_id"],
            enterprise_id=base["enterprise_id"],
            project_id=base["project_id"],
            task_id=ids["task_id"] if with_authorization else base["task_id"],
            agent_id=base["agent_id"],
            agent_version_id=base["agent_version_id"],
            project_agent_binding_id=base["binding_id"],
            runtime_id=base["runtime_id"] if status != "queued" else None,
            kind=kind,
            status=status,
            authorization_id=(
                ids["auth_id"] if with_authorization and kind == "worker" else base["auth_id"]
            ),
            lease_id=ids["lease_id"],
            lease_expires_at=now + timedelta(minutes=5),
            started_at=started_at,
        )
    )
    return ids


async def _snapshot(settings: Settings, ids: dict[str, str]) -> dict[str, Any]:
    database = create_database(settings)
    try:
        async with database.session_factory() as session:
            run = await session.get(Run, ids["run_id"])
            task = await session.get(Task, ids["task_id"])
            auth = await session.get(TaskExecutionAuthorization, ids["auth_id"])
            acceptance = await session.get(TaskAcceptance, ids["acceptance_id"])
            events = (
                await session.scalars(
                    select(OutboxEvent.type).where(OutboxEvent.aggregate_id == ids["task_id"])
                )
            ).all()
            commands = (
                await session.scalars(
                    select(GatewayCommand).where(GatewayCommand.run_id == ids["run_id"])
                )
            ).all()
            assert run is not None and task is not None and auth is not None
            assert acceptance is not None
            return {
                "run_status": run.status,
                "run_started_at": run.started_at,
                "run_lease_id": run.lease_id,
                "run_cancel_reason": run.cancel_reason_code,
                "run_terminal_at": run.terminal_at,
                "task_status": task.status,
                "task_assignee_id": task.assignee_id,
                "task_state_version": task.state_version,
                "auth_status": auth.status,
                "auth_consumed_at": auth.consumed_at,
                "acceptance_status": acceptance.status,
                "outbox_types": list(events),
                "command_types": [c.command_type for c in commands],
            }
    finally:
        await database.dispose()


# ----------------------------------------------------------------------
# BC-1: start wins (B owns the start-wins direction)
# ----------------------------------------------------------------------


async def test_bc1_worker_start_wins_over_expiry_and_leaves_expiry_nothing() -> None:
    settings, ids = await _seed_flow()
    database = create_database(settings)
    port = ReferenceWorkAuthorizationPort()
    sent: list[dict[str, Any]] = []
    connection = _connection(ids["runtime_id"], sent)
    start_holds_locks = asyncio.Event()
    release_start = asyncio.Event()
    outcome: dict[str, Any] = {}

    async def start_flow() -> None:
        async with database.session_factory() as session:
            service = GatewayService(session, cast(Any, None), authorizations=port)
            ok = await service.handle_run_frame(
                connection, _started_frame(ids["run_id"], ids["lease_id"])
            )
            outcome["start"] = ok
            start_holds_locks.set()
            await release_start.wait()
            await session.commit()

    async def expiry_flow() -> None:
        await start_holds_locks.wait()
        async with database.session_factory() as session:
            try:
                # C's expiry transaction: task lock first, then authorization.
                task = await session.scalar(
                    select(Task)
                    .where(Task.id == ids["task_id"])
                    .with_for_update()
                    .execution_options(populate_existing=True)
                )
                auth = await session.scalar(
                    select(TaskExecutionAuthorization)
                    .where(TaskExecutionAuthorization.id == ids["auth_id"])
                    .with_for_update()
                    .execution_options(populate_existing=True)
                )
                assert task is not None and auth is not None
                if auth.status != "approved" or auth.consumed_at is not None:
                    raise DomainError("state_conflict", "authorization already consumed")
                cancelled = await UnstartedRunAdapter().cancel_unstarted_runs(
                    session,
                    enterprise_id=ids["enterprise_id"],
                    project_id=ids["project_id"],
                    task_id=ids["task_id"],
                    authorization_id=ids["auth_id"],
                )
                outcome["expiry_cancelled"] = cancelled
                await session.commit()
            except DomainError as exc:
                outcome["expiry_refusal"] = exc.code
                await session.rollback()

    start_task = asyncio.create_task(start_flow())
    await start_holds_locks.wait()
    expiry_task = asyncio.create_task(expiry_flow())
    # The expiry transaction must block on the Task lock held by start.
    await asyncio.sleep(0.2)
    assert not expiry_task.done()
    release_start.set()
    await asyncio.gather(start_task, expiry_task)
    await database.dispose()

    assert outcome == {"start": True, "expiry_refusal": "state_conflict"}
    snap = await _snapshot(settings, ids)
    assert snap["run_status"] == "running"
    assert snap["run_started_at"] == snap["auth_consumed_at"]
    assert snap["task_status"] == "in_progress"
    assert snap["auth_status"] == "consumed"
    assert snap["acceptance_status"] == "accepted"
    assert snap["task_assignee_id"] == ids["agent_id"]
    assert snap["outbox_types"].count("task.started") == 1
    assert snap["command_types"] == []
    assert sent == []


# ----------------------------------------------------------------------
# BC-3: start rollback (C consumed, then B fails / commit never happens)
# ----------------------------------------------------------------------


async def test_bc3_b_failure_after_c_consume_rolls_back_everything() -> None:
    settings, ids = await _seed_flow()
    database = create_database(settings)
    sent: list[dict[str, Any]] = []
    connection = _connection(ids["runtime_id"], sent)
    before = await _snapshot(settings, ids)

    async with database.session_factory() as session:
        service = GatewayService(session, cast(Any, None), authorizations=FailAfterConsumePort())
        with pytest.raises(Exception) as excinfo:
            await service.handle_run_frame(
                connection, _started_frame(ids["run_id"], ids["lease_id"])
            )
        code = getattr(excinfo.value, "code", None)
        assert code == "dependency_unavailable"
        # context manager exit rolls back the uncommitted transaction
    await database.dispose()

    after = await _snapshot(settings, ids)
    assert after["run_status"] == "leased"
    assert after["run_started_at"] is None
    assert after["task_status"] == before["task_status"] == "authorized"
    assert after["task_state_version"] == before["task_state_version"]
    assert after["auth_status"] == "approved"
    assert after["auth_consumed_at"] is None
    assert after["acceptance_status"] == "accepted"
    assert after["outbox_types"] == before["outbox_types"] == []
    assert sent == []


async def test_bc3_commit_failure_rolls_back_run_task_authorization_and_outbox() -> None:
    settings, ids = await _seed_flow()
    database = create_database(settings)
    sent: list[dict[str, Any]] = []
    connection = _connection(ids["runtime_id"], sent)
    before = await _snapshot(settings, ids)

    async with database.session_factory() as session:
        service = GatewayService(
            session, cast(Any, None), authorizations=ReferenceWorkAuthorizationPort()
        )
        assert (
            await service.handle_run_frame(
                connection, _started_frame(ids["run_id"], ids["lease_id"])
            )
            is True
        )
        # Simulated commit failure: the transaction never commits.
        await session.rollback()
    await database.dispose()

    after = await _snapshot(settings, ids)
    assert after["run_status"] == "leased"
    assert after["run_started_at"] is None
    assert after["task_status"] == "authorized"
    assert after["task_state_version"] == before["task_state_version"]
    assert after["auth_status"] == "approved"
    assert after["auth_consumed_at"] is None
    assert after["outbox_types"] == []
    assert sent == []


async def test_bc3_successful_commit_persists_run_state_with_consumed_at() -> None:
    settings, ids = await _seed_flow()
    database = create_database(settings)
    sent: list[dict[str, Any]] = []
    connection = _connection(ids["runtime_id"], sent)

    async with database.session_factory() as session:
        service = GatewayService(
            session, cast(Any, None), authorizations=ReferenceWorkAuthorizationPort()
        )
        assert (
            await service.handle_run_frame(
                connection, _started_frame(ids["run_id"], ids["lease_id"])
            )
            is True
        )
        await session.commit()
    await database.dispose()

    snap = await _snapshot(settings, ids)
    assert snap["run_status"] == "running"
    assert snap["run_started_at"] == snap["auth_consumed_at"]
    assert snap["task_status"] == "in_progress"
    assert snap["auth_status"] == "consumed"
    assert snap["outbox_types"].count("task.started") == 1


# ----------------------------------------------------------------------
# B3: UnstartedRunPort adapter against real PostgreSQL
# ----------------------------------------------------------------------


async def test_b3_adapter_cancels_only_matching_unstarted_worker_runs() -> None:
    settings, ids = await _seed_flow(run_status="leased")
    database = create_database(settings)
    notified: list[tuple[str, dict[str, Any]]] = []

    async def notify(runtime_id: str, frame: dict[str, Any]) -> None:
        notified.append((runtime_id, frame))

    # Extra flows that must be left untouched:
    # - a second task+authorization (different authorization_id)
    # - a scheduler run (non-worker) that references the same authorization
    # - an already-terminal worker run for the same task/authorization
    async with database.session_factory() as session:
        other_auth = await _add_extra_flow(session, ids, status="leased")
        scheduler = await _add_extra_flow(
            session, ids, kind="scheduler", status="leased", with_authorization=False
        )
        terminal = await _add_extra_flow(session, ids, status="cancelled", with_authorization=False)
        await session.commit()
    # Fix the terminal flow's locators: it shares the seeded task/auth ids.
    async with database.session_factory() as session:
        run = await session.get(Run, terminal["run_id"])
        assert run is not None
        run.task_id = ids["task_id"]
        run.authorization_id = ids["auth_id"]
        run.kind = "worker"
        await session.commit()

    adapter = UnstartedRunAdapter(notify=notify)
    async with database.session_factory() as session:
        count = await adapter.cancel_unstarted_runs(
            session,
            enterprise_id=ids["enterprise_id"],
            project_id=ids["project_id"],
            task_id=ids["task_id"],
            authorization_id=ids["auth_id"],
        )
        assert count == 1
        assert notified == []  # nothing is notified before commit
        await session.commit()

    await asyncio.sleep(0.05)
    assert len(notified) == 1
    runtime_id, frame = notified[0]
    assert runtime_id == ids["runtime_id"]
    assert frame["type"] == "run.cancel"
    assert frame["payload"]["run_id"] == ids["run_id"]
    assert frame["payload"]["reason_code"] == AUTHORIZATION_WITHDRAWN_REASON
    assert frame["command_id"]

    snap = await _snapshot(settings, ids)
    assert snap["run_status"] == "cancelled"
    assert snap["run_terminal_at"] is not None
    assert snap["run_cancel_reason"] == AUTHORIZATION_WITHDRAWN_REASON
    assert snap["command_types"] == ["run.cancel"]
    assert snap["task_status"] == "authorized"  # adapter never touches C state

    async with database.session_factory() as session:
        other_run = await session.get(Run, other_auth["run_id"])
        sched_run = await session.get(Run, scheduler["run_id"])
        term_run = await session.get(Run, terminal["run_id"])
        assert other_run is not None and other_run.status == "leased"
        # The scheduler flow was created with task_id of the seeded task but
        # kind=scheduler -> never matched by the worker-only adapter.
        assert sched_run is not None and sched_run.status == "leased"
        assert term_run is not None and term_run.status == "cancelled"
        # Repeated call is idempotent: 0 cancelled, no new command, no event.
        again = await adapter.cancel_unstarted_runs(
            session,
            enterprise_id=ids["enterprise_id"],
            project_id=ids["project_id"],
            task_id=ids["task_id"],
            authorization_id=ids["auth_id"],
        )
        assert again == 0
        await session.commit()
        await session.refresh(other_run)
        assert other_run.status == "leased"
        commands = await session.scalar(
            select(func.count())
            .select_from(GatewayCommand)
            .where(GatewayCommand.run_id == ids["run_id"])
        )
        assert commands == 1
    await asyncio.sleep(0.05)
    assert len(notified) == 1  # no duplicate notification
    await database.dispose()


async def test_b3_adapter_queued_run_cancels_without_node_command() -> None:
    settings, ids = await _seed_flow(run_status="queued")
    database = create_database(settings)
    notified: list[tuple[str, dict[str, Any]]] = []

    async def notify(runtime_id: str, frame: dict[str, Any]) -> None:
        notified.append((runtime_id, frame))

    adapter = UnstartedRunAdapter(notify=notify)
    async with database.session_factory() as session:
        count = await adapter.cancel_unstarted_runs(
            session,
            enterprise_id=ids["enterprise_id"],
            project_id=ids["project_id"],
            task_id=ids["task_id"],
            authorization_id=ids["auth_id"],
        )
        assert count == 1
        await session.commit()
    await asyncio.sleep(0.05)
    await database.dispose()
    assert notified == []
    snap = await _snapshot(settings, ids)
    assert snap["run_status"] == "cancelled"
    assert snap["command_types"] == []


async def test_b3_adapter_rollback_drops_cancellation_and_notification() -> None:
    settings, ids = await _seed_flow(run_status="leased")
    database = create_database(settings)
    notified: list[tuple[str, dict[str, Any]]] = []

    async def notify(runtime_id: str, frame: dict[str, Any]) -> None:
        notified.append((runtime_id, frame))

    async with database.session_factory() as session:
        count = await UnstartedRunAdapter(notify=notify).cancel_unstarted_runs(
            session,
            enterprise_id=ids["enterprise_id"],
            project_id=ids["project_id"],
            task_id=ids["task_id"],
            authorization_id=ids["auth_id"],
        )
        assert count == 1
        await session.rollback()
    await asyncio.sleep(0.05)
    await database.dispose()
    assert notified == []  # rollback drops the queued post-commit notice
    snap = await _snapshot(settings, ids)
    assert snap["run_status"] == "leased"
    assert snap["run_cancel_reason"] is None
    assert snap["command_types"] == []


async def test_b3_adapter_reports_invariant_conflict_for_started_run() -> None:
    started_at = datetime.now(UTC) - timedelta(seconds=1)
    settings, ids = await _seed_flow(run_status="running", started_at=started_at)
    database = create_database(settings)
    notified: list[tuple[str, dict[str, Any]]] = []

    async def notify(runtime_id: str, frame: dict[str, Any]) -> None:
        notified.append((runtime_id, frame))

    async with database.session_factory() as session:
        with pytest.raises(DomainError) as excinfo:
            await UnstartedRunAdapter(notify=notify).cancel_unstarted_runs(
                session,
                enterprise_id=ids["enterprise_id"],
                project_id=ids["project_id"],
                task_id=ids["task_id"],
                authorization_id=ids["auth_id"],
            )
        assert excinfo.value.code == "state_conflict"
        assert "Invariant conflict" in excinfo.value.message
        await session.rollback()
    await asyncio.sleep(0.05)
    await database.dispose()
    assert notified == []
    snap = await _snapshot(settings, ids)
    assert snap["run_status"] == "running"
    assert snap["run_started_at"] is not None


async def test_b3_adapter_unknown_locators_return_zero() -> None:
    settings, ids = await _seed_flow(run_status="leased")
    database = create_database(settings)
    async with database.session_factory() as session:
        count = await UnstartedRunAdapter().cancel_unstarted_runs(
            session,
            enterprise_id=ids["enterprise_id"],
            project_id=ids["project_id"],
            task_id=ids["task_id"],
            authorization_id=new_id(),  # no run for this authorization
        )
        assert count == 0
        await session.commit()
    await database.dispose()
    snap = await _snapshot(settings, ids)
    assert snap["run_status"] == "leased"
