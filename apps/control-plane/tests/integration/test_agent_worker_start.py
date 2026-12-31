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
from kyfab.modules.agent.models import GatewayCommand, Run, RunStartPermit, Runtime
from kyfab.modules.agent.ports import AuthorizationSnapshot
from kyfab.modules.agent.run_port import AUTHORIZATION_WITHDRAWN_REASON, UnstartedRunAdapter
from kyfab.modules.agent.worker_start import (
    FAIL_GRANT_UNDELIVERED,
    FAIL_UNCONFIRMED,
    WorkerStartCoordinator,
    WorkerStartReconciler,
)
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

    def __init__(
        self,
        *,
        on_start_locked: Any = None,
        on_after_failure_staged: Any = None,
    ) -> None:
        self._guard = _Guard()
        # Test hooks for barrier-controlled races (awaited inside the
        # caller's transaction, while its locks are still held).
        self.on_start_locked = on_start_locked
        self.on_after_failure_staged = on_after_failure_staged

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
        if self.on_start_locked is not None:
            await self.on_start_locked()
        return consumed.consumed_at

    async def fail_started_run(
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
    ) -> None:
        """Test-local reference for C's fail_started_run (consumed cycle only)."""

        task, authorization = await self._lock_task_and_authorization(
            session,
            enterprise_id=enterprise_id,
            project_id=project_id,
            task_id=task_id,
            authorization_id=authorization_id,
        )
        if task.status != "in_progress":
            raise DomainError("state_conflict", "task is not in_progress")
        if (
            authorization.status != "consumed"
            or authorization.consumed_at is None
            or str(authorization.worker_agent_id) != str(agent_id)
            or str(authorization.agent_version_id) != str(agent_version_id)
        ):
            raise DomainError("state_conflict", "authorization is not this consumed cycle")
        accepted = await session.get(
            TaskAcceptance, authorization.acceptance_id, populate_existing=True
        )
        if accepted is None or accepted.status != "accepted":
            raise DomainError("state_conflict", "current acceptance is not accepted")
        # C's real failure transition: authorization stays consumed with
        # unchanged version/consumed_at; task -> open; acceptance superseded;
        # assignee cleared; one task.execution_failed outbox event.
        await TaskStateMachineService(session, self._guard).fail_execution(task_id=str(task.id))
        await session.flush()
        if self.on_after_failure_staged is not None:
            await self.on_after_failure_staged()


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
        worker_start_v1=True,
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
    ids["lease_command_id"] = f"cmd-lease-{new_id()}"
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
                lease_command_id=ids["lease_command_id"],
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
            permits = (
                await session.scalars(
                    select(RunStartPermit).where(RunStartPermit.run_id == ids["run_id"])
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
                "run_failure_code": run.failure_code,
                "task_status": task.status,
                "task_assignee_id": task.assignee_id,
                "task_state_version": task.state_version,
                "auth_status": auth.status,
                "auth_consumed_at": auth.consumed_at,
                "auth_state_version": auth.state_version,
                "acceptance_status": acceptance.status,
                "outbox_types": list(events),
                "command_types": [c.command_type for c in commands],
                "command_attempts": [c.attempts for c in commands],
                "permits": [
                    {
                        "status": p.status,
                        "failure_code": p.failure_code,
                        "confirmed_at": p.confirmed_at,
                        "grant_attempts": p.grant_attempts,
                        "grant_ack_status": p.grant_ack_status,
                        "grant_command_id": p.grant_command_id,
                        "deny_reason": p.deny_reason,
                    }
                    for p in permits
                ],
            }
    finally:
        await database.dispose()


# ----------------------------------------------------------------------
# BC-1 / BC-3 / BC-4: two-phase start on real PostgreSQL
# ----------------------------------------------------------------------


def _request_frame(ids: dict[str, str], *, message_id: str = "req-1") -> dict[str, Any]:
    return {
        "protocol_version": 1,
        "message_id": message_id,
        "type": "run.start_requested",
        "command_id": None,
        "correlation_id": ids["lease_command_id"],
        "payload": {"run_id": ids["run_id"], "lease_id": ids["lease_id"]},
    }


def _confirm_frame(ids: dict[str, str], grant_command_id: str) -> dict[str, Any]:
    return {
        "protocol_version": 1,
        "message_id": "m-confirm",
        "type": "run.started",
        "command_id": None,
        "correlation_id": grant_command_id,
        "payload": {"run_id": ids["run_id"], "lease_id": ids["lease_id"]},
    }


def _recording_sender(
    sent: list[tuple[str, dict[str, Any]]],
) -> Any:
    async def sender(runtime_id: str, frame: dict[str, Any]) -> None:
        sent.append((runtime_id, frame))

    return sender


async def test_bc1_worker_start_wins_over_expiry_and_leaves_expiry_nothing() -> None:
    settings, ids = await _seed_flow()
    database = create_database(settings)
    start_holds_locks = asyncio.Event()
    release_start = asyncio.Event()

    async def on_start_locked() -> None:
        # Called inside the start transaction after C consumed, before commit.
        start_holds_locks.set()
        await release_start.wait()

    port = ReferenceWorkAuthorizationPort(on_start_locked=on_start_locked)
    sent: list[tuple[str, dict[str, Any]]] = []
    visible_at_send: dict[str, Any] = {}

    async def sender(runtime_id: str, frame: dict[str, Any]) -> None:
        sent.append((runtime_id, frame))
        if frame["type"] == "run.start_granted":
            # Another independent Session must already see all three states
            # at send time (commit happened strictly before the frame).
            async with database.session_factory() as check:
                run = await check.get(Run, ids["run_id"])
                task = await check.get(Task, ids["task_id"])
                auth = await check.get(TaskExecutionAuthorization, ids["auth_id"])
                assert run is not None and task is not None and auth is not None
                visible_at_send.update(run=run.status, task=task.status, auth=auth.status)

    coordinator = WorkerStartCoordinator(database.session_factory, port, sender)
    outcome: dict[str, Any] = {}

    async def start_flow() -> None:
        try:
            await coordinator.handle_request(
                ids["runtime_id"],
                worker_start_v1=True,
                frame=_request_frame(ids),
            )
            outcome["start"] = "done"
        except Exception as exc:  # pragma: no cover - diagnostic surface
            outcome["start_error"] = repr(exc)

    async def expiry_flow() -> None:
        await start_holds_locks.wait()
        async with database.session_factory() as session:
            try:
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
    await asyncio.sleep(0.2)
    assert not expiry_task.done(), "expiry must block on the Task lock held by start"
    release_start.set()
    await asyncio.gather(start_task, expiry_task)
    await database.dispose()

    assert outcome == {"start": "done", "expiry_refusal": "state_conflict"}
    assert visible_at_send == {"run": "running", "task": "in_progress", "auth": "consumed"}
    assert [f["type"] for _, f in sent] == ["run.start_granted"]
    snap = await _snapshot(settings, ids)
    assert snap["run_status"] == "running"
    assert snap["run_started_at"] == snap["auth_consumed_at"]
    assert snap["task_status"] == "in_progress"
    assert snap["auth_status"] == "consumed"
    assert snap["acceptance_status"] == "accepted"
    assert snap["task_assignee_id"] == ids["agent_id"]
    assert snap["outbox_types"].count("task.started") == 1
    assert snap["outbox_types"].count("task.execution_failed") == 0
    assert [p["status"] for p in snap["permits"]] == ["granted"]
    assert snap["permits"][0]["grant_attempts"] == 1
    assert snap["permits"][0]["confirmed_at"] is None
    assert snap["command_types"].count("run.start_granted") == 1


async def test_bc3_failure_after_c_consume_rolls_back_and_denies_without_grant() -> None:
    settings, ids = await _seed_flow()
    database = create_database(settings)
    sent: list[tuple[str, dict[str, Any]]] = []
    before = await _snapshot(settings, ids)
    coordinator = WorkerStartCoordinator(
        database.session_factory,
        FailAfterConsumePort(),
        _recording_sender(sent),
    )

    await coordinator.handle_request(
        ids["runtime_id"],
        worker_start_v1=True,
        frame=_request_frame(ids),
    )
    await database.dispose()

    after = await _snapshot(settings, ids)
    # C's consume, task transition and outbox all rolled back with B's write.
    assert after["run_status"] == "leased"
    assert after["run_started_at"] is None
    assert after["task_status"] == before["task_status"] == "authorized"
    assert after["task_state_version"] == before["task_state_version"]
    assert after["auth_status"] == "approved"
    assert after["auth_consumed_at"] is None
    assert after["auth_state_version"] == before["auth_state_version"]
    assert after["outbox_types"] == []
    # Only a denial is sent; no grant/permit decision was committed.
    assert [f["type"] for _, f in sent] == ["run.start_denied"]
    assert sent[0][1]["payload"]["reason_code"] == "dependency_unavailable"
    assert sent[0][1]["correlation_id"] == "req-1"
    assert after["permits"] == [
        {
            "status": "denied",
            "failure_code": None,
            "confirmed_at": None,
            "grant_attempts": 0,
            "grant_ack_status": None,
            "grant_command_id": None,
            "deny_reason": "dependency_unavailable",
        }
    ]
    assert after["command_types"].count("run.start_granted") == 0


async def test_bc3_confirmation_is_recorded_once_without_overwriting_started_at() -> None:
    settings, ids = await _seed_flow()
    database = create_database(settings)
    sent: list[tuple[str, dict[str, Any]]] = []
    coordinator = WorkerStartCoordinator(
        database.session_factory,
        ReferenceWorkAuthorizationPort(),
        _recording_sender(sent),
    )
    await coordinator.handle_request(
        ids["runtime_id"], worker_start_v1=True, frame=_request_frame(ids)
    )
    grant = sent[0][1]
    assert grant["type"] == "run.start_granted"
    grant_command_id = grant["command_id"]
    before = await _snapshot(settings, ids)
    assert before["run_status"] == "running"
    assert before["run_started_at"] == before["auth_consumed_at"]

    connection = _connection(ids["runtime_id"], [])
    async with database.session_factory() as session:
        service = GatewayService(session, cast(Any, None), authorizations=None)
        assert (
            await service.handle_run_frame(connection, _confirm_frame(ids, grant_command_id))
            is True
        )
        await session.commit()
    async with database.session_factory() as session:
        service = GatewayService(session, cast(Any, None), authorizations=None)
        # Duplicate confirmation records nothing again and never re-runs C.
        assert (
            await service.handle_run_frame(connection, _confirm_frame(ids, grant_command_id))
            is False
        )
        await session.commit()
    await database.dispose()

    after = await _snapshot(settings, ids)
    assert after["run_status"] == "running"
    assert after["run_started_at"] == before["run_started_at"]
    assert after["auth_consumed_at"] == before["auth_consumed_at"]
    assert after["auth_state_version"] == before["auth_state_version"]
    assert after["task_state_version"] == before["task_state_version"]
    assert after["outbox_types"] == before["outbox_types"]
    assert after["permits"][0]["confirmed_at"] is not None
    assert after["permits"][0]["grant_attempts"] == 1


async def test_bc4_grant_never_attempted_converges_to_failed() -> None:
    settings, ids = await _seed_flow()
    database = create_database(settings)
    sent: list[tuple[str, dict[str, Any]]] = []
    coordinator = WorkerStartCoordinator(
        database.session_factory,
        ReferenceWorkAuthorizationPort(),
        _recording_sender(sent),
    )
    await coordinator.handle_request(
        ids["runtime_id"], worker_start_v1=True, frame=_request_frame(ids)
    )
    started = await _snapshot(settings, ids)
    assert started["run_status"] == "running"

    # Simulate a crash after commit but before any delivery attempt: the
    # persisted attempt counter is 0 and the deadline has passed.
    past = datetime.now(UTC) - timedelta(seconds=5)
    async with database.session_factory() as session:
        permit = await session.get(RunStartPermit, (ids["run_id"], ids["lease_id"]))
        assert permit is not None
        permit.grant_attempts = 0
        permit.grant_first_attempt_at = None
        permit.grant_last_attempt_at = None
        permit.grant_expires_at = past
        await session.commit()

    reconciler = WorkerStartReconciler(database.session_factory, ReferenceWorkAuthorizationPort())
    report = await reconciler.reconcile_once(run_ids=[ids["run_id"]])
    assert report.scanned == 1
    assert report.failed == 1
    assert report.lost == 0
    # A fresh reconciler instance (restart) finds nothing more to do.
    again = await WorkerStartReconciler(
        database.session_factory, ReferenceWorkAuthorizationPort()
    ).reconcile_once(run_ids=[ids["run_id"]])
    assert (again.scanned, again.failed, again.lost) == (0, 0, 0)
    await database.dispose()

    snap = await _snapshot(settings, ids)
    assert snap["run_status"] == "failed"
    assert snap["run_failure_code"] == FAIL_GRANT_UNDELIVERED
    assert snap["task_status"] == "open"
    assert snap["task_assignee_id"] is None
    assert snap["acceptance_status"] == "superseded"
    # Consumed authorization is untouched by the failure convergence.
    assert snap["auth_status"] == "consumed"
    assert snap["auth_consumed_at"] == started["auth_consumed_at"]
    assert snap["auth_state_version"] == started["auth_state_version"]
    assert snap["outbox_types"].count("task.started") == 1
    assert snap["outbox_types"].count("task.execution_failed") == 1
    assert snap["permits"][0]["status"] == "failed"
    assert snap["permits"][0]["failure_code"] == FAIL_GRANT_UNDELIVERED
    # No new permit or grant command was created by recovery.
    assert len(snap["permits"]) == 1
    assert snap["command_types"].count("run.start_granted") == 1


async def test_bc4_attempted_unconfirmed_waits_for_grace_then_converges_lost() -> None:
    settings, ids = await _seed_flow()
    database = create_database(settings)
    sent: list[tuple[str, dict[str, Any]]] = []
    coordinator = WorkerStartCoordinator(
        database.session_factory,
        ReferenceWorkAuthorizationPort(),
        _recording_sender(sent),
    )
    await coordinator.handle_request(
        ids["runtime_id"], worker_start_v1=True, frame=_request_frame(ids)
    )
    started = await _snapshot(settings, ids)
    now = datetime.now(UTC)
    async with database.session_factory() as session:
        permit = await session.get(RunStartPermit, (ids["run_id"], ids["lease_id"]))
        assert permit is not None
        permit.grant_attempts = 1  # attempted, no ACK / no confirmation
        permit.grant_expires_at = now - timedelta(seconds=10)
        await session.commit()

    # Still inside grant_expires_at + 2 * heartbeat (60s): nothing happens.
    inside = await WorkerStartReconciler(
        database.session_factory, ReferenceWorkAuthorizationPort()
    ).reconcile_once(run_ids=[ids["run_id"]])
    assert (inside.scanned, inside.failed, inside.lost, inside.skipped) == (
        1,
        0,
        0,
        1,
    )
    snap = await _snapshot(settings, ids)
    assert snap["run_status"] == "running"
    assert snap["task_status"] == "in_progress"
    assert snap["outbox_types"].count("task.execution_failed") == 0

    # Past the grace window: the side-effect state is unknown -> lost.
    beyond = await WorkerStartReconciler(
        database.session_factory,
        ReferenceWorkAuthorizationPort(),
        now=lambda: now + timedelta(seconds=61),
    ).reconcile_once(run_ids=[ids["run_id"]])
    assert (beyond.scanned, beyond.failed, beyond.lost) == (1, 0, 1)
    await database.dispose()

    final = await _snapshot(settings, ids)
    assert final["run_status"] == "lost"
    assert final["run_failure_code"] == FAIL_UNCONFIRMED
    assert final["task_status"] == "open"
    assert final["acceptance_status"] == "superseded"
    assert final["task_assignee_id"] is None
    assert final["auth_status"] == "consumed"
    assert final["auth_consumed_at"] == started["auth_consumed_at"]
    assert final["auth_state_version"] == started["auth_state_version"]
    assert final["outbox_types"].count("task.started") == 1
    assert final["outbox_types"].count("task.execution_failed") == 1
    assert final["permits"][0]["status"] == "lost"
    assert final["permits"][0]["failure_code"] == FAIL_UNCONFIRMED
    assert len(final["permits"]) == 1
    assert final["command_types"].count("run.start_granted") == 1


async def test_bc4_confirmation_winning_rolls_back_staged_c_failure() -> None:
    settings, ids = await _seed_flow()
    database = create_database(settings)
    sent: list[tuple[str, dict[str, Any]]] = []
    coordinator = WorkerStartCoordinator(
        database.session_factory,
        ReferenceWorkAuthorizationPort(),
        _recording_sender(sent),
    )
    await coordinator.handle_request(
        ids["runtime_id"], worker_start_v1=True, frame=_request_frame(ids)
    )
    grant_command_id = sent[0][1]["command_id"]
    now = datetime.now(UTC)
    async with database.session_factory() as session:
        permit = await session.get(RunStartPermit, (ids["run_id"], ids["lease_id"]))
        assert permit is not None
        permit.grant_attempts = 1
        permit.grant_expires_at = now - timedelta(seconds=61)
        await session.commit()

    staged = asyncio.Event()
    release = asyncio.Event()

    async def after_failure_staged() -> None:
        staged.set()
        await release.wait()

    port = ReferenceWorkAuthorizationPort(on_after_failure_staged=after_failure_staged)
    reconciler = WorkerStartReconciler(database.session_factory, port)
    report_holder: dict[str, Any] = {}

    async def reconcile() -> None:
        report_holder["report"] = await reconciler.reconcile_once(run_ids=[ids["run_id"]])

    reconcile_task = asyncio.create_task(reconcile())
    await staged.wait()

    # The actual-start confirmation wins while recovery holds Task/Auth locks
    # and has only staged C's failure (not yet locked the Run).
    connection = _connection(ids["runtime_id"], [])
    async with database.session_factory() as session:
        service = GatewayService(session, cast(Any, None), authorizations=None)
        assert (
            await service.handle_run_frame(connection, _confirm_frame(ids, grant_command_id))
            is True
        )
        await session.commit()
    release.set()
    await reconcile_task
    await database.dispose()

    report = report_holder["report"]
    assert (report.scanned, report.failed, report.lost, report.skipped) == (
        1,
        0,
        0,
        1,
    )
    snap = await _snapshot(settings, ids)
    assert snap["run_status"] == "running"
    assert snap["task_status"] == "in_progress"
    assert snap["acceptance_status"] == "accepted"
    assert snap["task_assignee_id"] == ids["agent_id"]
    assert snap["auth_status"] == "consumed"
    # C's staged failure and Outbox rolled back with the losing sweep.
    assert snap["outbox_types"].count("task.execution_failed") == 0
    assert snap["outbox_types"].count("task.started") == 1
    assert snap["permits"][0]["status"] == "granted"
    assert snap["permits"][0]["confirmed_at"] is not None


class FailDuringFailurePort(ReferenceWorkAuthorizationPort):
    """C write failure during failure convergence: everything rolls back."""

    async def fail_started_run(self, session: AsyncSession, **kwargs: Any) -> None:
        await super().fail_started_run(session, **kwargs)
        raise RuntimeError("simulated C write failure after staging")


async def test_bc4_failure_convergence_rolls_back_when_either_side_write_fails() -> None:
    settings, ids = await _seed_flow()
    database = create_database(settings)
    sent: list[tuple[str, dict[str, Any]]] = []
    coordinator = WorkerStartCoordinator(
        database.session_factory,
        ReferenceWorkAuthorizationPort(),
        _recording_sender(sent),
    )
    await coordinator.handle_request(
        ids["runtime_id"], worker_start_v1=True, frame=_request_frame(ids)
    )
    now = datetime.now(UTC)
    async with database.session_factory() as session:
        permit = await session.get(RunStartPermit, (ids["run_id"], ids["lease_id"]))
        assert permit is not None
        permit.grant_attempts = 0
        permit.grant_expires_at = now - timedelta(seconds=1)
        await session.commit()

    report = await WorkerStartReconciler(
        database.session_factory, FailDuringFailurePort()
    ).reconcile_once(run_ids=[ids["run_id"]])
    await database.dispose()
    assert report.scanned == 1
    assert report.errors == 1

    snap = await _snapshot(settings, ids)
    assert snap["run_status"] == "running"
    assert snap["task_status"] == "in_progress"
    assert snap["acceptance_status"] == "accepted"
    assert snap["task_assignee_id"] == ids["agent_id"]
    assert snap["auth_status"] == "consumed"
    assert snap["outbox_types"].count("task.execution_failed") == 0
    assert snap["outbox_types"].count("task.started") == 1
    assert snap["permits"][0]["status"] == "granted"
    assert snap["permits"][0]["failure_code"] is None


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


async def test_b_t2_grant_ack_is_recorded_on_the_permit_for_current_runtime_only() -> None:
    settings, ids = await _seed_flow()
    database = create_database(settings)
    sent: list[tuple[str, dict[str, Any]]] = []
    coordinator = WorkerStartCoordinator(
        database.session_factory,
        ReferenceWorkAuthorizationPort(),
        _recording_sender(sent),
    )
    await coordinator.handle_request(
        ids["runtime_id"], worker_start_v1=True, frame=_request_frame(ids)
    )
    grant = sent[0][1]
    assert grant["type"] == "run.start_granted"
    grant_command_id = grant["command_id"]

    # An ACK from another runtime/connection must not be credited.
    other = _connection("another-runtime", [])
    async with database.session_factory() as session:
        service = GatewayService(session, cast(Any, None), authorizations=None)
        await service.handle_command_ack(
            {"command_id": grant_command_id, "status": "ok"}, connection=other
        )
        await session.commit()
    before = await _snapshot(settings, ids)
    assert before["permits"][0]["grant_ack_status"] is None

    connection = _connection(ids["runtime_id"], [])
    async with database.session_factory() as session:
        service = GatewayService(session, cast(Any, None), authorizations=None)
        await service.handle_command_ack(
            {"command_id": grant_command_id, "status": "ok"}, connection=connection
        )
        await session.commit()
    await database.dispose()

    after = await _snapshot(settings, ids)
    assert after["permits"][0]["grant_ack_status"] == "ok"
    # The ACK is not an actual start: nothing beyond the ack changes.
    assert after["permits"][0]["confirmed_at"] is None
    assert after["run_status"] == "running"
    assert after["outbox_types"].count("task.started") == 1
