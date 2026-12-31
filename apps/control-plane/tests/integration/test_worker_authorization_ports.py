"""H-01 worker authorization ports: C1/C2/C3 and C-side BC regression tests."""

from __future__ import annotations

import asyncio
import os
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import patch

import pytest
from sqlalchemy import func, select
from tests.integration.test_project_manager_setup import (
    _assert_schema,
    _cleanup,
    _create_svc_project,
    _fake_with_agents,
    _principal,
    _seed,
    _task_service,
)
from tests.integration.test_work_commands import PermissiveGuard
from tests.worker_port_fakes import FakeUnstartedRunPort

from kyfab.core.database import create_database
from kyfab.core.errors import DomainError
from kyfab.core.ids import new_id
from kyfab.modules.platform.models import OutboxEvent
from kyfab.modules.work.expiry import run_expiry_sweep
from kyfab.modules.work.models import (
    Project,
    Task,
    TaskAcceptance,
    TaskExecutionAuthorization,
)
from kyfab.modules.work.service import TaskActor, TaskStateMachineService
from kyfab.modules.work.worker_ports import (
    AuthorizationSnapshot,
    TaskWorkerAuthorizationPort,
    UnstartedRunPort,
    WorkerAuthorizationPort,
)

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(
        os.getenv("KYFAB_RUN_INTEGRATION") != "1",
        reason="requires the local development services",
    ),
]


def _fail_ctx(data: dict[str, Any], project_id: str, task_id: str, auth_id: str) -> dict[str, Any]:
    return {
        "enterprise_id": data["enterprise_id"],
        "project_id": project_id,
        "task_id": task_id,
        "authorization_id": auth_id,
        "run_id": new_id(),
    }


async def _consume_agent_task(
    db: Any,
    data: dict[str, Any],
    project_id: str,
    admin_actor: TaskActor,
    worker_agent_id: str,
    title: str,
) -> tuple[str, str, str, dict[str, Any], datetime]:
    """Create + approve + logically consume a worker start; returns identifiers."""

    port = TaskWorkerAuthorizationPort(PermissiveGuard())
    task_id, auth_id, acceptance_id = await _create_agent_task(
        db, data, project_id, admin_actor, worker_agent_id, title
    )
    ctx = _ctx(data, project_id, task_id, auth_id, worker_agent_id)
    async with db.session_factory() as session:
        consumed_at = await port.run_started(session, **ctx)
        await session.commit()
    return task_id, auth_id, acceptance_id, ctx, consumed_at


async def _create_agent_task(
    db: Any,
    data: dict[str, Any],
    project_id: str,
    admin_actor: TaskActor,
    worker_agent_id: str,
    title: str,
) -> tuple[str, str, str]:
    """Create -> offer(agent) -> accept -> approve; returns task/auth/acceptance ids."""

    async with db.session_factory() as session:
        svc = TaskStateMachineService(session, PermissiveGuard())
        task = await svc.create_task(
            enterprise_id=data["enterprise_id"],
            project_id=project_id,
            title=title,
            human_owner_id=data["admin1_id"],
            created_by=admin_actor,
        )
        task = await svc.offer_task(
            task_id=task.id,
            expected_version=task.state_version,
            actor=admin_actor,
            assignee_type="agent",
            assignee_id=worker_agent_id,
        )
        task = await svc.accept_task(
            task_id=task.id,
            expected_version=task.state_version,
            actor=TaskActor("agent", worker_agent_id),
        )
        auth = await session.scalar(
            select(TaskExecutionAuthorization).where(TaskExecutionAuthorization.task_id == task.id)
        )
        assert auth is not None
        task = await svc.decide_authorization(
            authorization_id=auth.id,
            expected_version=task.state_version,
            actor=admin_actor,
            decision="approve",
        )
        assert task.status == "authorized" and auth.status == "approved"
        await session.commit()
        return task.id, auth.id, auth.acceptance_id


def _ctx(
    data: dict[str, Any],
    project_id: str,
    task_id: str,
    auth_id: str,
    agent_id: str,
    *,
    agent_version_id: str | None = None,
    lease_expires_at: datetime | None = None,
) -> dict[str, Any]:
    return {
        "enterprise_id": data["enterprise_id"],
        "project_id": project_id,
        "task_id": task_id,
        "authorization_id": auth_id,
        "agent_id": agent_id,
        "agent_version_id": agent_version_id or new_id(),
        "run_id": new_id(),
        "lease_expires_at": (
            lease_expires_at
            if lease_expires_at is not None
            else datetime.now(UTC) + timedelta(seconds=60)
        ),
    }


def _precheck(ctx: dict[str, Any]) -> dict[str, Any]:
    """Drop run-context fields not accepted by pre-start validation."""

    return {k: v for k, v in ctx.items() if k not in ("run_id", "lease_expires_at")}


def _pre(*args: Any, **kwargs: Any) -> dict[str, Any]:
    return _precheck(_ctx(*args, **kwargs))


def test_worker_start_precheck_authorization_returns_snapshot_and_rejects_mismatches() -> None:
    """C-T1: read-only exact precheck, no version/outbox mutation, mismatch matrix."""

    settings, data = _seed()
    fake, agents = _fake_with_agents(data, ("mgr", "admin1"))
    admin1 = _principal(data, "admin1")
    admin_actor = TaskActor("user", data["admin1_id"])
    worker_agent = new_id()
    port = TaskWorkerAuthorizationPort(PermissiveGuard())
    assert isinstance(port, WorkerAuthorizationPort)
    assert isinstance(FakeUnstartedRunPort(), UnstartedRunPort)
    try:
        project_id = asyncio.run(
            _create_svc_project(settings, data, fake, admin1, "H-01 precheck", agents["mgr"])
        )

        async def run() -> None:
            db = create_database(settings)
            try:
                task_id, auth_id, acceptance_id = await _create_agent_task(
                    db, data, project_id, admin_actor, worker_agent, "Precheck task"
                )
                other_task_id, other_auth_id, other_acceptance_id = await _create_agent_task(
                    db, data, project_id, admin_actor, worker_agent, "Other task"
                )
                fixed_version = new_id()

                async with db.session_factory() as session:
                    event_count_before = await session.scalar(
                        select(func.count())
                        .select_from(OutboxEvent)
                        .where(OutboxEvent.aggregate_id == task_id)
                    )
                    task_before = await session.get(Task, task_id)
                    auth_before = await session.get(TaskExecutionAuthorization, auth_id)
                    assert task_before is not None and auth_before is not None
                    task_version, auth_version = (
                        task_before.state_version,
                        auth_before.state_version,
                    )
                    assert auth_before.expires_at is not None

                    snapshot = await port.assert_authorization_startable(
                        session, **_pre(data, project_id, task_id, auth_id, worker_agent)
                    )
                    assert isinstance(snapshot, AuthorizationSnapshot)
                    assert snapshot.authorization_id == auth_id
                    assert snapshot.acceptance_id == acceptance_id
                    assert snapshot.expires_at == auth_before.expires_at
                    assert snapshot.expires_at.tzinfo is not None
                    # Read-only: no added outbox rows and no version changes.
                    event_count_after = await session.scalar(
                        select(func.count())
                        .select_from(OutboxEvent)
                        .where(OutboxEvent.aggregate_id == task_id)
                    )
                    assert event_count_after == event_count_before
                    task_after = await session.get(Task, task_id)
                    auth_after = await session.get(TaskExecutionAuthorization, auth_id)
                    assert (
                        task_after is not None
                        and task_after.status == "authorized"
                        and task_after.state_version == task_version
                    )
                    assert (
                        auth_after is not None
                        and auth_after.status == "approved"
                        and auth_after.state_version == auth_version
                    )
                    await session.rollback()

                # Wrong authorization belonging to a different task.
                async with db.session_factory() as session:
                    with pytest.raises(DomainError) as err:
                        await port.assert_authorization_startable(
                            session, **_pre(data, project_id, task_id, other_auth_id, worker_agent)
                        )
                    assert err.value.code == "state_conflict"
                    await session.rollback()

                # Wrong enterprise/project/task/agent/version/acceptance/status/archive.
                wrong_cases = [
                    {
                        **_pre(data, project_id, task_id, auth_id, worker_agent),
                        "enterprise_id": new_id(),
                    },
                    {
                        **_pre(data, project_id, task_id, auth_id, worker_agent),
                        "project_id": new_id(),
                    },
                    {
                        **_pre(data, project_id, task_id, auth_id, worker_agent),
                        "task_id": other_task_id,
                    },
                    {**_pre(data, project_id, task_id, auth_id, new_id())},
                ]
                for fields in wrong_cases:
                    async with db.session_factory() as session:
                        with pytest.raises(DomainError) as err:
                            await port.assert_authorization_startable(session, **fields)
                        assert err.value.code == "state_conflict"
                        await session.rollback()

                # Acceptance mismatch (authorization points to another acceptance).
                async def mutate_auth(**values: Any) -> None:
                    async with db.session_factory() as session:
                        auth = await session.get(TaskExecutionAuthorization, auth_id)
                        assert auth is not None
                        for key, value in values.items():
                            setattr(auth, key, value)
                        await session.commit()

                await mutate_auth(acceptance_id=other_acceptance_id)
                async with db.session_factory() as session:
                    with pytest.raises(DomainError) as err:
                        await port.assert_authorization_startable(
                            session,
                            **_pre(data, project_id, task_id, auth_id, worker_agent),
                        )
                    assert err.value.code == "state_conflict"
                    await session.rollback()
                await mutate_auth(acceptance_id=acceptance_id)

                # Fixed agent version must match; mismatch rejected, match accepted.
                await mutate_auth(agent_version_id=fixed_version)
                async with db.session_factory() as session:
                    with pytest.raises(DomainError) as err:
                        await port.assert_authorization_startable(
                            session,
                            **_pre(
                                data,
                                project_id,
                                task_id,
                                auth_id,
                                worker_agent,
                                agent_version_id=new_id(),
                            ),
                        )
                    assert err.value.code == "state_conflict"
                    await session.rollback()
                async with db.session_factory() as session:
                    snapshot = await port.assert_authorization_startable(
                        session,
                        **_pre(
                            data,
                            project_id,
                            task_id,
                            auth_id,
                            worker_agent,
                            agent_version_id=fixed_version,
                        ),
                    )
                    assert snapshot.authorization_id == auth_id
                    await session.rollback()
                await mutate_auth(agent_version_id=None)

                # Non-approved authorization.
                await mutate_auth(status="pending")
                async with db.session_factory() as session:
                    with pytest.raises(DomainError) as err:
                        await port.assert_authorization_startable(
                            session,
                            **_pre(data, project_id, task_id, auth_id, worker_agent),
                        )
                    assert err.value.code == "state_conflict"
                    await session.rollback()
                await mutate_auth(status="approved")

                # Archived project.
                async def archive_project() -> None:
                    async with db.session_factory() as session:
                        project = await session.get(Project, project_id)
                        assert project is not None
                        project.status = "archived"
                        await session.commit()

                await archive_project()
                async with db.session_factory() as session:
                    with pytest.raises(DomainError) as err:
                        await port.assert_authorization_startable(
                            session,
                            **_pre(data, project_id, task_id, auth_id, worker_agent),
                        )
                    assert err.value.code == "state_conflict"
                    assert "archived" in err.value.message.lower()
                    await session.rollback()
            finally:
                await db.dispose()

        asyncio.run(run())
    finally:
        _cleanup(settings, data)


def test_worker_start_authorization_deadline_and_lease_boundaries() -> None:
    """C-T2: exact deadline/lease boundaries with controlled UTC clock."""

    settings, data = _seed()
    fake, agents = _fake_with_agents(data, ("mgr", "admin1"))
    admin1 = _principal(data, "admin1")
    admin_actor = TaskActor("user", data["admin1_id"])
    worker_agent = new_id()
    port = TaskWorkerAuthorizationPort(PermissiveGuard())
    fixed_now = datetime(2026, 12, 31, 12, 0, 0, tzinfo=UTC)
    try:
        project_id = asyncio.run(
            _create_svc_project(settings, data, fake, admin1, "H-01 deadline", agents["mgr"])
        )

        async def run() -> None:
            db = create_database(settings)
            try:

                async def set_auth(
                    auth_id: str, *, expires_at: datetime | None, status: str = "approved"
                ) -> None:
                    async with db.session_factory() as session:
                        auth = await session.get(TaskExecutionAuthorization, auth_id)
                        assert auth is not None
                        auth.expires_at = expires_at
                        auth.status = status
                        await session.commit()

                # 1. Before deadline by 1 microsecond: startable via port -> consumed_at exact.
                task_before_id, auth_before_id, _ = await _create_agent_task(
                    db, data, project_id, admin_actor, worker_agent, "Before deadline"
                )
                deadline = fixed_now + timedelta(microseconds=1)
                await set_auth(auth_before_id, expires_at=deadline)
                ctx = _ctx(
                    data,
                    project_id,
                    task_before_id,
                    auth_before_id,
                    worker_agent,
                    lease_expires_at=fixed_now + timedelta(seconds=60),
                )
                with patch("kyfab.modules.work.service._utcnow", return_value=fixed_now):
                    async with db.session_factory() as session:
                        snapshot = await port.assert_authorization_startable(
                            session, **_precheck(ctx)
                        )
                        assert snapshot.expires_at == deadline
                        consumed_at = await port.run_started(session, **ctx)
                        assert consumed_at == fixed_now
                        await session.commit()
                async with db.session_factory() as session:
                    auth = await session.get(TaskExecutionAuthorization, auth_before_id)
                    task = await session.get(Task, task_before_id)
                    assert auth is not None and auth.status == "consumed"
                    assert auth.consumed_at == fixed_now
                    assert task is not None and task.status == "in_progress"

                # 2. Lock wait crossing deadline: precheck before, C2 after -> rejected.
                task_wait_id, auth_wait_id, _ = await _create_agent_task(
                    db, data, project_id, admin_actor, worker_agent, "Lock wait crossing"
                )
                wait_deadline = fixed_now + timedelta(seconds=5)
                await set_auth(auth_wait_id, expires_at=wait_deadline)
                wait_ctx = _ctx(
                    data,
                    project_id,
                    task_wait_id,
                    auth_wait_id,
                    worker_agent,
                    lease_expires_at=fixed_now + timedelta(seconds=60),
                )
                with patch("kyfab.modules.work.service._utcnow", return_value=fixed_now):
                    async with db.session_factory() as session:
                        snapshot = await port.assert_authorization_startable(
                            session, **_precheck(wait_ctx)
                        )
                        assert snapshot.authorization_id == auth_wait_id
                        await session.rollback()
                later_ctx = {
                    **wait_ctx,
                    "lease_expires_at": wait_deadline + timedelta(seconds=60),
                }
                with patch(
                    "kyfab.modules.work.service._utcnow",
                    return_value=wait_deadline,
                ):
                    async with db.session_factory() as session:
                        with pytest.raises(DomainError) as err:
                            await port.run_started(session, **later_ctx)
                        assert err.value.code == "state_conflict"
                        assert "expired" in err.value.message.lower()
                        await session.rollback()
                async with db.session_factory() as session:
                    auth = await session.get(TaskExecutionAuthorization, auth_wait_id)
                    task = await session.get(Task, task_wait_id)
                    assert auth is not None and auth.status == "approved"
                    assert task is not None and task.status == "authorized"

                # 3. Boundary matrix: equal deadline, past deadline, legacy null, expired lease.
                boundary_cases = [
                    ("equal", "2026-12-31T12:00:00+00:00", 60.0, "expired"),
                    ("past", "2026-12-31T11:59:59+00:00", 60.0, "expired"),
                    ("null", None, 60.0, "expired"),
                    ("lease_equal", "2026-12-31T12:05:00+00:00", 0.0, "lease"),
                ]
                for label, expires_iso, lease_offset, expected_fragment in boundary_cases:
                    task_id, auth_id, _ = await _create_agent_task(
                        db, data, project_id, admin_actor, worker_agent, f"Boundary {label}"
                    )
                    expires_at = (
                        datetime.fromisoformat(expires_iso) if expires_iso is not None else None
                    )
                    await set_auth(auth_id, expires_at=expires_at)
                    lease = fixed_now + timedelta(seconds=lease_offset)
                    ctx = _ctx(
                        data,
                        project_id,
                        task_id,
                        auth_id,
                        worker_agent,
                        lease_expires_at=lease,
                    )
                    with patch("kyfab.modules.work.service._utcnow", return_value=fixed_now):
                        if label == "lease_equal":
                            # Pre-start validation has no lease input; authorization is still valid.
                            async with db.session_factory() as session:
                                snapshot = await port.assert_authorization_startable(
                                    session, **_precheck(ctx)
                                )
                                assert snapshot.authorization_id == auth_id
                                await session.rollback()
                        else:
                            async with db.session_factory() as session:
                                with pytest.raises(DomainError) as err:
                                    await port.assert_authorization_startable(
                                        session, **_precheck(ctx)
                                    )
                                assert err.value.code == "state_conflict"
                                assert expected_fragment in err.value.message.lower(), (
                                    err.value.message
                                )
                                await session.rollback()
                        async with db.session_factory() as session:
                            with pytest.raises(DomainError) as err:
                                await port.run_started(session, **ctx)
                            assert err.value.code == "state_conflict"
                            assert expected_fragment in err.value.message.lower(), err.value.message
                            await session.rollback()
                    async with db.session_factory() as session:
                        auth = await session.get(TaskExecutionAuthorization, auth_id)
                        task = await session.get(Task, task_id)
                        assert auth is not None and auth.status == "approved"
                        assert task is not None and task.status == "authorized"
                        started = await session.scalar(
                            select(func.count())
                            .select_from(OutboxEvent)
                            .where(
                                OutboxEvent.aggregate_id == task_id,
                                OutboxEvent.type == "task.started",
                            )
                        )
                        assert started == 0

                # 4. Approval never extends/recomputes expires_at.
                async with db.session_factory() as session:
                    svc = TaskStateMachineService(session, PermissiveGuard())
                    task = await svc.create_task(
                        enterprise_id=data["enterprise_id"],
                        project_id=project_id,
                        title="Approval keeps deadline",
                        human_owner_id=data["admin1_id"],
                        created_by=admin_actor,
                    )
                    task = await svc.offer_task(
                        task_id=task.id,
                        expected_version=task.state_version,
                        actor=admin_actor,
                        assignee_type="agent",
                        assignee_id=worker_agent,
                    )
                    task = await svc.accept_task(
                        task_id=task.id,
                        expected_version=task.state_version,
                        actor=TaskActor("agent", worker_agent),
                    )
                    auth = await session.scalar(
                        select(TaskExecutionAuthorization).where(
                            TaskExecutionAuthorization.task_id == task.id
                        )
                    )
                    assert auth is not None and auth.expires_at is not None
                    expires_before_approval = auth.expires_at
                    task = await svc.decide_authorization(
                        authorization_id=auth.id,
                        expected_version=task.state_version,
                        actor=admin_actor,
                        decision="approve",
                    )
                    assert auth.status == "approved"
                    assert auth.decided_at is not None
                    assert auth.expires_at == expires_before_approval
                    await session.commit()
            finally:
                await db.dispose()

        asyncio.run(run())
    finally:
        _cleanup(settings, data)


def test_worker_start_expire_authorization_cancels_unstarted_runs_and_rescan_is_idempotent() -> (
    None
):
    """C-T3: pending/approved expiry cancels via port; rescan/consumed never rewrites."""

    settings, data = _seed()
    fake, agents = _fake_with_agents(data, ("mgr", "admin1"))
    admin1 = _principal(data, "admin1")
    admin_actor = TaskActor("user", data["admin1_id"])
    worker_agent = new_id()
    port = TaskWorkerAuthorizationPort(PermissiveGuard())
    try:
        project_id = asyncio.run(
            _create_svc_project(settings, data, fake, admin1, "H-01 expire", agents["mgr"])
        )

        async def run() -> None:
            db = create_database(settings)
            try:

                async def expire_task(
                    task_id: str, auth_id: str, run_port: Any
                ) -> DomainError | None:
                    async with db.session_factory() as session:
                        try:
                            await _task_service(session, run_port=run_port).expire_authorization(
                                authorization_id=auth_id
                            )
                            await session.commit()
                            return None
                        except DomainError as exc:
                            await session.rollback()
                            return exc

                # 1. pending expired authorization: cancel called once, task open, one event.
                pending_task_id, pending_auth_id, _ = await _create_agent_task(
                    db, data, project_id, admin_actor, worker_agent, "Pending expires"
                )
                async with db.session_factory() as session:
                    auth = await session.get(TaskExecutionAuthorization, pending_auth_id)
                    assert auth is not None
                    auth.status = "pending"
                    auth.decided_by_user_id = None
                    auth.decided_at = None
                    auth.expires_at = datetime.now(UTC) - timedelta(seconds=1)
                    await session.commit()
                pending_port = FakeUnstartedRunPort(result=1)
                async with db.session_factory() as session:
                    task_before = await session.get(Task, pending_task_id)
                    auth_before = await session.get(TaskExecutionAuthorization, pending_auth_id)
                    assert task_before is not None and auth_before is not None
                    task_version_before = task_before.state_version
                    auth_version_before = auth_before.state_version
                assert await expire_task(pending_task_id, pending_auth_id, pending_port) is None
                assert pending_port.calls == [
                    {
                        "enterprise_id": data["enterprise_id"],
                        "project_id": project_id,
                        "task_id": pending_task_id,
                        "authorization_id": pending_auth_id,
                    }
                ]
                # Repeat scan: conflict, no extra cancel/event.
                repeated = await expire_task(pending_task_id, pending_auth_id, pending_port)
                assert repeated is not None and repeated.code == "state_conflict"
                assert len(pending_port.calls) == 1
                async with db.session_factory() as session:
                    auth = await session.get(TaskExecutionAuthorization, pending_auth_id)
                    task = await session.get(Task, pending_task_id)
                    acceptance = await session.scalar(
                        select(TaskAcceptance).where(TaskAcceptance.task_id == pending_task_id)
                    )
                    assert auth is not None and auth.status == "expired"
                    assert auth.state_version == auth_version_before + 1
                    assert task is not None and task.status == "open"
                    assert task.state_version == task_version_before + 1
                    assert task.assignee_type is None and task.assignee_id is None
                    assert acceptance is not None and acceptance.status == "superseded"
                    events = await session.scalar(
                        select(func.count())
                        .select_from(OutboxEvent)
                        .where(
                            OutboxEvent.aggregate_id == pending_task_id,
                            OutboxEvent.type == "task.execution_authorization_expired",
                        )
                    )
                    assert events == 1

                # 2. approved expired authorization: run_started cannot consume; expiry works.
                approved_task_id, approved_auth_id, _ = await _create_agent_task(
                    db, data, project_id, admin_actor, worker_agent, "Approved expires"
                )
                async with db.session_factory() as session:
                    auth = await session.get(TaskExecutionAuthorization, approved_auth_id)
                    assert auth is not None
                    auth.expires_at = datetime.now(UTC) - timedelta(seconds=1)
                    await session.commit()
                async with db.session_factory() as session:
                    with pytest.raises(DomainError) as err:
                        await port.run_started(
                            session,
                            **_ctx(
                                data, project_id, approved_task_id, approved_auth_id, worker_agent
                            ),
                        )
                    assert err.value.code == "state_conflict"
                    assert "expired" in err.value.message.lower()
                    await session.rollback()
                approved_port = FakeUnstartedRunPort(result=0)
                assert await expire_task(approved_task_id, approved_auth_id, approved_port) is None
                assert len(approved_port.calls) == 1
                # Run start after expiry is rejected; auth stays expired.
                async with db.session_factory() as session:
                    with pytest.raises(DomainError) as err:
                        await port.run_started(
                            session,
                            **_ctx(
                                data, project_id, approved_task_id, approved_auth_id, worker_agent
                            ),
                        )
                    assert err.value.code == "state_conflict"
                    await session.rollback()
                async with db.session_factory() as session:
                    auth = await session.get(TaskExecutionAuthorization, approved_auth_id)
                    assert auth is not None and auth.status == "expired"

                # 3. Port missing/failure/invalid result: rollback, retry succeeds.
                failure_task_id, failure_auth_id, _ = await _create_agent_task(
                    db, data, project_id, admin_actor, worker_agent, "Cancel failure"
                )
                async with db.session_factory() as session:
                    auth = await session.get(TaskExecutionAuthorization, failure_auth_id)
                    assert auth is not None
                    auth.expires_at = datetime.now(UTC) - timedelta(seconds=1)
                    await session.commit()

                # Missing port.
                async with db.session_factory() as session:
                    with pytest.raises(DomainError) as err:
                        await TaskStateMachineService(
                            session, PermissiveGuard(), unstarted_run_port=None
                        ).expire_authorization(authorization_id=failure_auth_id)
                    assert err.value.code == "dependency_unavailable"
                    await session.rollback()
                # Port raises -> dependency_unavailable; rollback leaves task/authorization intact.
                raising_port = FakeUnstartedRunPort(error=RuntimeError("cancel failed"))
                error = await expire_task(failure_task_id, failure_auth_id, raising_port)
                assert error is not None and error.code == "dependency_unavailable"
                async with db.session_factory() as session:
                    auth = await session.get(TaskExecutionAuthorization, failure_auth_id)
                    task = await session.get(Task, failure_task_id)
                    acceptance = await session.scalar(
                        select(TaskAcceptance).where(TaskAcceptance.task_id == failure_task_id)
                    )
                    assert auth is not None and auth.status == "approved"
                    assert task is not None and task.status == "authorized"
                    assert task.assignee_id == worker_agent
                    assert acceptance is not None and acceptance.status == "accepted"
                    expired_events = await session.scalar(
                        select(func.count())
                        .select_from(OutboxEvent)
                        .where(
                            OutboxEvent.aggregate_id == failure_task_id,
                            OutboxEvent.type == "task.execution_authorization_expired",
                        )
                    )
                    assert expired_events == 0
                # Invalid port result (negative) also fails closed.
                invalid_port = FakeUnstartedRunPort(result=-1)
                error = await expire_task(failure_task_id, failure_auth_id, invalid_port)
                assert error is not None and error.code == "dependency_unavailable"
                # Retry with a good port succeeds.
                retry_port = FakeUnstartedRunPort(result=0)
                assert await expire_task(failure_task_id, failure_auth_id, retry_port) is None
                assert len(retry_port.calls) == 1
                assert len(raising_port.calls) == 1 and len(invalid_port.calls) == 1

                # 4. Consumed authorization cannot be re-consumed, expired or cancelled,
                #    even after its deadline passes (already-started run is not killed).
                consumed_task_id, consumed_auth_id, _ = await _create_agent_task(
                    db, data, project_id, admin_actor, worker_agent, "Consumed no expiry"
                )
                consumed_ctx = _ctx(
                    data, project_id, consumed_task_id, consumed_auth_id, worker_agent
                )
                async with db.session_factory() as session:
                    first_consumed_at = await port.run_started(session, **consumed_ctx)
                    await session.commit()
                async with db.session_factory() as session:
                    auth_before = await session.get(TaskExecutionAuthorization, consumed_auth_id)
                    assert auth_before is not None
                    auth_version_before = auth_before.state_version
                    # Replaying the start (duplicate/ACK/confirmation frame) is rejected.
                    with pytest.raises(DomainError) as err:
                        await port.run_started(session, **consumed_ctx)
                    assert err.value.code == "state_conflict"
                    await session.rollback()
                    # Even after the wall-clock deadline, consumed stays untouchable.
                    auth_late = await session.get(TaskExecutionAuthorization, consumed_auth_id)
                    assert auth_late is not None
                    auth_late.expires_at = datetime.now(UTC) - timedelta(seconds=1)
                    await session.commit()
                consumed_port = FakeUnstartedRunPort()
                error = await expire_task(consumed_task_id, consumed_auth_id, consumed_port)
                assert error is not None and error.code == "state_conflict"
                assert consumed_port.calls == []
                async with db.session_factory() as session:
                    auth = await session.get(TaskExecutionAuthorization, consumed_auth_id)
                    task = await session.get(Task, consumed_task_id)
                    assert auth is not None and auth.status == "consumed"
                    assert auth.state_version == auth_version_before
                    assert auth.consumed_at == first_consumed_at
                    assert task is not None and task.status == "in_progress"
                    started = await session.scalar(
                        select(func.count())
                        .select_from(OutboxEvent)
                        .where(
                            OutboxEvent.aggregate_id == consumed_task_id,
                            OutboxEvent.type == "task.started",
                        )
                    )
                    assert started == 1
            finally:
                await db.dispose()

        asyncio.run(run())
    finally:
        _cleanup(settings, data)


def test_worker_start_bc1_expiry_wins_concurrently() -> None:
    """BC-1 (C side): expiry holds locks, cancels via fake port, concurrent start rejects."""

    settings, data = _seed()
    fake, agents = _fake_with_agents(data, ("mgr", "admin1"))
    admin1 = _principal(data, "admin1")
    admin_actor = TaskActor("user", data["admin1_id"])
    worker_agent = new_id()
    try:
        project_id = asyncio.run(
            _create_svc_project(settings, data, fake, admin1, "H-01 BC-1", agents["mgr"])
        )

        async def run() -> None:
            db = create_database(settings)
            try:
                task_id, auth_id, _ = await _create_agent_task(
                    db, data, project_id, admin_actor, worker_agent, "BC1 worker_start"
                )
                async with db.session_factory() as session:
                    auth = await session.get(TaskExecutionAuthorization, auth_id)
                    assert auth is not None
                    auth.expires_at = datetime.now(UTC) - timedelta(seconds=1)
                    await session.commit()

                entered = asyncio.Event()
                release = asyncio.Event()
                run_port = FakeUnstartedRunPort(entered=entered, release=release)
                start_ctx = _ctx(data, project_id, task_id, auth_id, worker_agent)

                async def _expire() -> str:
                    async with db.session_factory() as session:
                        try:
                            await _task_service(session, run_port=run_port).expire_authorization(
                                authorization_id=auth_id
                            )
                            await session.commit()
                            return "expired"
                        except DomainError as exc:
                            await session.rollback()
                            return f"error:{exc.code}"

                async def _start() -> str:
                    async with db.session_factory() as session:
                        try:
                            await TaskStateMachineService(session, PermissiveGuard()).run_started(
                                **start_ctx
                            )
                            await session.commit()
                            return "started"
                        except DomainError as exc:
                            await session.rollback()
                            return f"error:{exc.code}"

                expire_coro = asyncio.create_task(_expire())
                await asyncio.wait_for(entered.wait(), timeout=10)
                start_coro = asyncio.create_task(_start())
                await asyncio.sleep(0)  # let the start coroutine attempt its lock
                release.set()
                results = await asyncio.wait_for(
                    asyncio.gather(expire_coro, start_coro), timeout=15
                )
                assert results == ["expired", "error:state_conflict"], results
                async with db.session_factory() as session:
                    auth = await session.get(TaskExecutionAuthorization, auth_id)
                    task = await session.get(Task, task_id)
                    acceptance = await session.scalar(
                        select(TaskAcceptance).where(TaskAcceptance.task_id == task_id)
                    )
                    assert auth is not None and auth.status == "expired"
                    assert task is not None and task.status == "open"
                    assert task.assignee_type is None and task.assignee_id is None
                    assert acceptance is not None and acceptance.status == "superseded"
                    started = await session.scalar(
                        select(func.count())
                        .select_from(OutboxEvent)
                        .where(
                            OutboxEvent.aggregate_id == task_id,
                            OutboxEvent.type == "task.started",
                        )
                    )
                    expired_events = await session.scalar(
                        select(func.count())
                        .select_from(OutboxEvent)
                        .where(
                            OutboxEvent.aggregate_id == task_id,
                            OutboxEvent.type == "task.execution_authorization_expired",
                        )
                    )
                    assert started == 0 and expired_events == 1
                assert run_port.calls == [
                    {
                        "enterprise_id": data["enterprise_id"],
                        "project_id": project_id,
                        "task_id": task_id,
                        "authorization_id": auth_id,
                    }
                ]
            finally:
                await db.dispose()

        asyncio.run(run())
    finally:
        _cleanup(settings, data)


def test_worker_start_bc2_old_run_cannot_consume_or_cancel_new_authorization() -> None:
    """BC-2 (C side): round-1 authorization cannot consume/cancel round-2 authorization."""

    settings, data = _seed()
    fake, agents = _fake_with_agents(data, ("mgr", "admin1"))
    admin1 = _principal(data, "admin1")
    admin_actor = TaskActor("user", data["admin1_id"])
    worker_agent = new_id()
    port = TaskWorkerAuthorizationPort(PermissiveGuard())
    try:
        project_id = asyncio.run(
            _create_svc_project(settings, data, fake, admin1, "H-01 BC-2", agents["mgr"])
        )

        async def run() -> None:
            db = create_database(settings)
            try:
                old_task_id, old_auth_id, _ = await _create_agent_task(
                    db, data, project_id, admin_actor, worker_agent, "Round one"
                )
                # Expire round-1 authorization, reopening the task.
                async with db.session_factory() as session:
                    auth = await session.get(TaskExecutionAuthorization, old_auth_id)
                    assert auth is not None
                    auth.expires_at = datetime.now(UTC) - timedelta(seconds=1)
                    await session.commit()
                async with db.session_factory() as session:
                    await _task_service(session).expire_authorization(authorization_id=old_auth_id)
                    await session.commit()

                # Round 2: new offer/accept/approval on the same task + same Agent.
                async with db.session_factory() as session:
                    svc = TaskStateMachineService(session, PermissiveGuard())
                    task = await session.get(Task, old_task_id)
                    assert task is not None
                    task = await svc.offer_task(
                        task_id=old_task_id,
                        expected_version=task.state_version,
                        actor=admin_actor,
                        assignee_type="agent",
                        assignee_id=worker_agent,
                    )
                    task = await svc.accept_task(
                        task_id=old_task_id,
                        expected_version=task.state_version,
                        actor=TaskActor("agent", worker_agent),
                    )
                    new_auth = await session.scalar(
                        select(TaskExecutionAuthorization).where(
                            TaskExecutionAuthorization.task_id == old_task_id,
                            TaskExecutionAuthorization.status == "pending",
                        )
                    )
                    assert new_auth is not None
                    task = await svc.decide_authorization(
                        authorization_id=new_auth.id,
                        expected_version=task.state_version,
                        actor=admin_actor,
                        decision="approve",
                    )
                    assert task.status == "authorized"
                    await session.commit()
                    new_auth_id = new_auth.id
                assert new_auth_id != old_auth_id

                old_ctx = _ctx(data, project_id, old_task_id, old_auth_id, worker_agent)
                new_ctx = _ctx(data, project_id, old_task_id, new_auth_id, worker_agent)

                # Old authorization cannot be asserted/consumed against round 2.
                async with db.session_factory() as session:
                    with pytest.raises(DomainError) as err:
                        await port.assert_authorization_startable(session, **_precheck(old_ctx))
                    assert err.value.code == "state_conflict"
                    await session.rollback()
                async with db.session_factory() as session:
                    with pytest.raises(DomainError) as err:
                        await port.run_started(session, **old_ctx)
                    assert err.value.code == "state_conflict"
                    await session.rollback()
                async with db.session_factory() as session:
                    with pytest.raises(DomainError) as err:
                        await port.fail_started_run(
                            session,
                            **_fail_ctx(data, project_id, old_task_id, old_auth_id),
                        )
                    assert err.value.code == "state_conflict"
                    await session.rollback()

                # Old authorization expiry sweep cannot cancel round-2 or clear round-2 assignee.
                old_port = FakeUnstartedRunPort()
                async with db.session_factory() as session:
                    with pytest.raises(DomainError) as err:
                        await _task_service(session, run_port=old_port).expire_authorization(
                            authorization_id=old_auth_id
                        )
                    assert err.value.code == "state_conflict"
                    await session.rollback()
                assert old_port.calls == []

                async with db.session_factory() as session:
                    task = await session.get(Task, old_task_id)
                    new_auth = await session.get(TaskExecutionAuthorization, new_auth_id)
                    acceptance = await session.scalar(
                        select(TaskAcceptance).where(
                            TaskAcceptance.task_id == old_task_id,
                            TaskAcceptance.status == "accepted",
                        )
                    )
                    assert task is not None and task.status == "authorized"
                    assert task.assignee_id == worker_agent
                    assert acceptance is not None
                    assert new_auth is not None and new_auth.status == "approved"
                    started = await session.scalar(
                        select(func.count())
                        .select_from(OutboxEvent)
                        .where(
                            OutboxEvent.aggregate_id == old_task_id,
                            OutboxEvent.type == "task.started",
                        )
                    )
                    assert started == 0

                # Round-2 exact context still starts normally once.
                async with db.session_factory() as session:
                    await port.run_started(session, **new_ctx)
                    await session.commit()
                async with db.session_factory() as session:
                    auth = await session.get(TaskExecutionAuthorization, new_auth_id)
                    assert auth is not None and auth.status == "consumed"
            finally:
                await db.dispose()

        asyncio.run(run())
    finally:
        _cleanup(settings, data)


def test_worker_start_bc3_expire_and_consume_rollback() -> None:
    """BC-3 (C side): cancel failure/consume rollback leave DB and outbox unchanged."""

    settings, data = _seed()
    fake, agents = _fake_with_agents(data, ("mgr", "admin1"))
    admin1 = _principal(data, "admin1")
    admin_actor = TaskActor("user", data["admin1_id"])
    worker_agent = new_id()
    port = TaskWorkerAuthorizationPort(PermissiveGuard())
    try:
        project_id = asyncio.run(
            _create_svc_project(settings, data, fake, admin1, "H-01 BC-3", agents["mgr"])
        )

        async def run() -> None:
            db = create_database(settings)
            try:
                # 1. expired auth: port raises after cancel call -> rollback everything.
                task_id, auth_id, _ = await _create_agent_task(
                    db, data, project_id, admin_actor, worker_agent, "BC3 rollback"
                )
                async with db.session_factory() as session:
                    auth = await session.get(TaskExecutionAuthorization, auth_id)
                    assert auth is not None
                    auth.expires_at = datetime.now(UTC) - timedelta(seconds=1)
                    await session.commit()

                failing_port = FakeUnstartedRunPort(error=RuntimeError("cancel write failed"))
                async with db.session_factory() as session:
                    with pytest.raises(DomainError) as err:
                        await _task_service(session, run_port=failing_port).expire_authorization(
                            authorization_id=auth_id
                        )
                    assert err.value.code == "dependency_unavailable"
                    await session.rollback()
                async with db.session_factory() as session:
                    task = await session.get(Task, task_id)
                    auth = await session.get(TaskExecutionAuthorization, auth_id)
                    acceptance = await session.scalar(
                        select(TaskAcceptance).where(TaskAcceptance.task_id == task_id)
                    )
                    assert task is not None and task.status == "authorized"
                    assert task.assignee_id == worker_agent
                    assert auth is not None and auth.status == "approved"
                    assert acceptance is not None and acceptance.status == "accepted"
                    expired_events = await session.scalar(
                        select(func.count())
                        .select_from(OutboxEvent)
                        .where(
                            OutboxEvent.aggregate_id == task_id,
                            OutboxEvent.type == "task.execution_authorization_expired",
                        )
                    )
                    assert expired_events == 0

                # 2. consume then explicit rollback -> approval/task/outbox unchanged;
                #    retry consumes once.
                valid_task_id, valid_auth_id, _ = await _create_agent_task(
                    db, data, project_id, admin_actor, worker_agent, "BC3 consume rollback"
                )
                ctx = _ctx(data, project_id, valid_task_id, valid_auth_id, worker_agent)
                async with db.session_factory() as session:
                    await port.run_started(session, **ctx)
                    await session.rollback()
                async with db.session_factory() as session:
                    task = await session.get(Task, valid_task_id)
                    auth = await session.get(TaskExecutionAuthorization, valid_auth_id)
                    assert task is not None and task.status == "authorized"
                    assert auth is not None and auth.status == "approved"
                    assert auth.consumed_at is None
                    started = await session.scalar(
                        select(func.count())
                        .select_from(OutboxEvent)
                        .where(
                            OutboxEvent.aggregate_id == valid_task_id,
                            OutboxEvent.type == "task.started",
                        )
                    )
                    assert started == 0
                async with db.session_factory() as session:
                    await port.run_started(session, **ctx)
                    await session.commit()
                async with db.session_factory() as session:
                    auth = await session.get(TaskExecutionAuthorization, valid_auth_id)
                    task = await session.get(Task, valid_task_id)
                    assert auth is not None and auth.status == "consumed"
                    assert task is not None and task.status == "in_progress"
            finally:
                await db.dispose()

        asyncio.run(run())
    finally:
        _cleanup(settings, data)


def test_worker_start_fail_started_run_exact_and_rejects_invalid_rounds() -> None:
    """C-T3 (rev 2): fail_started_run converges only the exact consumed current round."""

    settings, data = _seed()
    fake, agents = _fake_with_agents(data, ("mgr", "admin1"))
    admin1 = _principal(data, "admin1")
    admin_actor = TaskActor("user", data["admin1_id"])
    worker_agent = new_id()
    port = TaskWorkerAuthorizationPort(PermissiveGuard())
    try:
        project_id = asyncio.run(
            _create_svc_project(settings, data, fake, admin1, "H-01 fail port", agents["mgr"])
        )

        async def run() -> None:
            db = create_database(settings)
            try:
                task_id, auth_id, acceptance_id, start_ctx, consumed_at = await _consume_agent_task(
                    db, data, project_id, admin_actor, worker_agent, "Fail normal"
                )
                async with db.session_factory() as session:
                    task_before = await session.get(Task, task_id)
                    auth_before = await session.get(TaskExecutionAuthorization, auth_id)
                    assert task_before is not None and auth_before is not None
                    task_version_before = task_before.state_version
                    auth_version_before = auth_before.state_version
                # Normal convergence: authorization stays consumed and immutable.
                async with db.session_factory() as fail_session:
                    result = await port.fail_started_run(
                        fail_session,
                        **_fail_ctx(data, project_id, task_id, auth_id),
                    )
                    assert result is None
                    await fail_session.commit()
                async with db.session_factory() as session:
                    task = await session.get(Task, task_id)
                    auth = await session.get(TaskExecutionAuthorization, auth_id)
                    assert task is not None and task.status == "open"
                    assert task.state_version == task_version_before + 1
                    assert task.assignee_type is None and task.assignee_id is None
                    assert auth is not None and auth.status == "consumed"
                    assert auth.state_version == auth_version_before
                    assert auth.consumed_at == consumed_at

                async with db.session_factory() as session:
                    acceptance = await session.scalar(
                        select(TaskAcceptance).where(TaskAcceptance.id == acceptance_id)
                    )
                    assert acceptance is not None and acceptance.status == "superseded"
                    events = list(
                        await session.scalars(
                            select(OutboxEvent).where(
                                OutboxEvent.aggregate_id == task_id,
                                OutboxEvent.type == "task.execution_failed",
                            )
                        )
                    )
                    assert len(events) == 1
                    payload = events[0].payload
                    _assert_schema("TaskEventData", payload)
                    assert payload["authorization_id"] == auth_id
                    assert payload["acceptance_id"] == acceptance_id
                    assert "run_id" not in payload
                    assert events[0].actor_type == "system"

                # Repeated failure delivery is rejected with no new event/mutation.
                async with db.session_factory() as session:
                    with pytest.raises(DomainError) as err:
                        await port.fail_started_run(
                            session,
                            **_fail_ctx(data, project_id, task_id, auth_id),
                        )
                    assert err.value.code == "state_conflict"
                    await session.rollback()
                async with db.session_factory() as session:
                    count = await session.scalar(
                        select(func.count())
                        .select_from(OutboxEvent)
                        .where(
                            OutboxEvent.aggregate_id == task_id,
                            OutboxEvent.type == "task.execution_failed",
                        )
                    )
                    assert count == 1

                # Delayed failure from an old round cannot touch a new round.
                async with db.session_factory() as session:
                    svc = TaskStateMachineService(session, PermissiveGuard())
                    task = await session.get(Task, task_id)
                    assert task is not None
                    task = await svc.offer_task(
                        task_id=task_id,
                        expected_version=task.state_version,
                        actor=admin_actor,
                        assignee_type="agent",
                        assignee_id=worker_agent,
                    )
                    task = await svc.accept_task(
                        task_id=task_id,
                        expected_version=task.state_version,
                        actor=TaskActor("agent", worker_agent),
                    )
                    new_auth = await session.scalar(
                        select(TaskExecutionAuthorization).where(
                            TaskExecutionAuthorization.task_id == task_id,
                            TaskExecutionAuthorization.status == "pending",
                        )
                    )
                    assert new_auth is not None
                    task = await svc.decide_authorization(
                        authorization_id=new_auth.id,
                        expected_version=task.state_version,
                        actor=admin_actor,
                        decision="approve",
                    )
                    assert task.status == "authorized"
                    await session.commit()
                    new_auth_id = new_auth.id
                async with db.session_factory() as session:
                    with pytest.raises(DomainError) as err:
                        await port.fail_started_run(
                            session,
                            **_fail_ctx(data, project_id, task_id, auth_id),
                        )
                    assert err.value.code == "state_conflict"
                    await session.rollback()
                async with db.session_factory() as session:
                    task = await session.get(Task, task_id)
                    new_auth = await session.get(TaskExecutionAuthorization, new_auth_id)
                    assert task is not None and task.status == "authorized"
                    assert task.assignee_id == worker_agent
                    assert new_auth is not None and new_auth.status == "approved"
                    failure_events = await session.scalar(
                        select(func.count())
                        .select_from(OutboxEvent)
                        .where(
                            OutboxEvent.aggregate_id == task_id,
                            OutboxEvent.type == "task.execution_failed",
                        )
                    )
                    assert failure_events == 1

                # Unconsumed approval / wrong context / wrong task / wrong acceptance /
                # Agent mismatch / non-in_progress are all rejected without mutation.
                unconsumed_task, unconsumed_auth, _ = await _create_agent_task(
                    db, data, project_id, admin_actor, worker_agent, "Fail unconsumed"
                )
                async with db.session_factory() as session:
                    with pytest.raises(DomainError) as err:
                        await port.fail_started_run(
                            session,
                            **_fail_ctx(data, project_id, unconsumed_task, unconsumed_auth),
                        )
                    assert err.value.code == "state_conflict"
                    await session.rollback()

                (
                    bad_task,
                    bad_auth,
                    bad_acceptance,
                    _bad_start_ctx,
                    _bad_consumed,
                ) = await _consume_agent_task(
                    db, data, project_id, admin_actor, worker_agent, "Fail bad contexts"
                )
                bad_ctx = _fail_ctx(data, project_id, bad_task, bad_auth)
                for invalid in (
                    {**bad_ctx, "enterprise_id": new_id()},
                    {**bad_ctx, "project_id": new_id()},
                    {**bad_ctx, "task_id": task_id},
                    {**bad_ctx, "authorization_id": auth_id},
                    {**bad_ctx, "run_id": ""},
                ):
                    async with db.session_factory() as session:
                        with pytest.raises(DomainError) as err:
                            await port.fail_started_run(session, **invalid)
                        assert err.value.code in ("state_conflict", "validation_failed")
                        await session.rollback()

                # Acceptance mismatch.
                async def mutate_auth(**values: Any) -> None:
                    async with db.session_factory() as session:
                        auth = await session.get(TaskExecutionAuthorization, bad_auth)
                        assert auth is not None
                        for key, value in values.items():
                            setattr(auth, key, value)
                        await session.commit()

                await mutate_auth(acceptance_id=acceptance_id)
                async with db.session_factory() as session:
                    with pytest.raises(DomainError) as err:
                        await port.fail_started_run(session, **bad_ctx)
                    assert err.value.code == "state_conflict"
                    await session.rollback()
                await mutate_auth(acceptance_id=bad_acceptance)

                # Agent mismatch (task assignee differs from accepted agent/auth worker).
                async def mutate_task(**values: Any) -> None:
                    async with db.session_factory() as session:
                        task = await session.get(Task, bad_task)
                        assert task is not None
                        for key, value in values.items():
                            setattr(task, key, value)
                        await session.commit()

                await mutate_task(assignee_id=new_id())
                async with db.session_factory() as session:
                    with pytest.raises(DomainError) as err:
                        await port.fail_started_run(session, **bad_ctx)
                    assert err.value.code == "state_conflict"
                    await session.rollback()
                await mutate_task(assignee_id=worker_agent, status="cancelled")
                async with db.session_factory() as session:
                    with pytest.raises(DomainError) as err:
                        await port.fail_started_run(session, **bad_ctx)
                    assert err.value.code == "state_conflict"
                    await session.rollback()
                async with db.session_factory() as session:
                    task = await session.get(Task, bad_task)
                    auth = await session.get(TaskExecutionAuthorization, bad_auth)
                    assert task is not None and task.status == "cancelled"
                    assert auth is not None and auth.status == "consumed"
                    events = await session.scalar(
                        select(func.count())
                        .select_from(OutboxEvent)
                        .where(
                            OutboxEvent.aggregate_id == bad_task,
                            OutboxEvent.type == "task.execution_failed",
                        )
                    )
                    assert events == 0
            finally:
                await db.dispose()

        asyncio.run(run())
    finally:
        _cleanup(settings, data)


def test_worker_start_fail_started_run_event_write_failure_rolls_back() -> None:
    """C-T4: outbox write failure while failing a consumed round leaves no partial state."""

    settings, data = _seed()
    fake, agents = _fake_with_agents(data, ("mgr", "admin1"))
    admin1 = _principal(data, "admin1")
    admin_actor = TaskActor("user", data["admin1_id"])
    worker_agent = new_id()
    port = TaskWorkerAuthorizationPort(PermissiveGuard())
    try:
        project_id = asyncio.run(
            _create_svc_project(settings, data, fake, admin1, "H-01 fail rollback", agents["mgr"])
        )

        async def run() -> None:
            db = create_database(settings)
            try:
                (
                    task_id,
                    auth_id,
                    acceptance_id,
                    _ctx_start,
                    consumed_at,
                ) = await _consume_agent_task(
                    db, data, project_id, admin_actor, worker_agent, "Fail write failure"
                )
                async with db.session_factory() as session:
                    task_before = await session.get(Task, task_id)
                    auth_before = await session.get(TaskExecutionAuthorization, auth_id)
                    assert task_before is not None and auth_before is not None
                    task_version = task_before.state_version
                    auth_version = auth_before.state_version

                fail_ctx = _fail_ctx(data, project_id, task_id, auth_id)
                with patch(
                    "kyfab.modules.work.service.append_task_outbox_event",
                    side_effect=RuntimeError("outbox write failed"),
                ):
                    async with db.session_factory() as session:
                        with pytest.raises(RuntimeError, match="outbox write failed"):
                            await port.fail_started_run(session, **fail_ctx)
                        await session.rollback()

                async with db.session_factory() as session:
                    task = await session.get(Task, task_id)
                    auth = await session.get(TaskExecutionAuthorization, auth_id)
                    acceptance = await session.scalar(
                        select(TaskAcceptance).where(TaskAcceptance.id == acceptance_id)
                    )
                    assert task is not None and task.status == "in_progress"
                    assert task.state_version == task_version
                    assert task.assignee_id == worker_agent
                    assert auth is not None and auth.status == "consumed"
                    assert auth.state_version == auth_version
                    assert auth.consumed_at == consumed_at
                    assert acceptance is not None and acceptance.status == "accepted"
                    failed_events = await session.scalar(
                        select(func.count())
                        .select_from(OutboxEvent)
                        .where(
                            OutboxEvent.aggregate_id == task_id,
                            OutboxEvent.type == "task.execution_failed",
                        )
                    )
                    assert failed_events == 0

                # Retry succeeds once after the transient outbox failure.
                async with db.session_factory() as session:
                    await port.fail_started_run(session, **fail_ctx)
                    await session.commit()
                async with db.session_factory() as session:
                    task = await session.get(Task, task_id)
                    auth = await session.get(TaskExecutionAuthorization, auth_id)
                    assert task is not None and task.status == "open"
                    assert auth is not None and auth.status == "consumed"
                    assert auth.consumed_at == consumed_at
                    failed_events = await session.scalar(
                        select(func.count())
                        .select_from(OutboxEvent)
                        .where(
                            OutboxEvent.aggregate_id == task_id,
                            OutboxEvent.type == "task.execution_failed",
                        )
                    )
                    assert failed_events == 1
            finally:
                await db.dispose()

        asyncio.run(run())
    finally:
        _cleanup(settings, data)


def test_worker_start_bc5_confirm_first_lost_first_and_deadline_after_start() -> None:
    """BC-5 (C side): confirmation-wins rollback, lost-first, post-start deadline."""

    settings, data = _seed()
    fake, agents = _fake_with_agents(data, ("mgr", "admin1"))
    admin1 = _principal(data, "admin1")
    admin_actor = TaskActor("user", data["admin1_id"])
    worker_agent = new_id()
    port = TaskWorkerAuthorizationPort(PermissiveGuard())
    try:
        project_id = asyncio.run(
            _create_svc_project(settings, data, fake, admin1, "H-01 BC-5", agents["mgr"])
        )

        async def run() -> None:
            db = create_database(settings)
            try:
                # 1. Confirmation wins: rollback C's staged failure leaves task in_progress.
                task1, auth1, acceptance1, _ctx1, consumed1 = await _consume_agent_task(
                    db, data, project_id, admin_actor, worker_agent, "BC5 confirm wins"
                )
                async with db.session_factory() as session:
                    await port.fail_started_run(
                        session, **_fail_ctx(data, project_id, task1, auth1)
                    )
                    await session.rollback()
                async with db.session_factory() as session:
                    task = await session.get(Task, task1)
                    auth = await session.get(TaskExecutionAuthorization, auth1)
                    acceptance = await session.get(TaskAcceptance, acceptance1)
                    assert task is not None and task.status == "in_progress"
                    assert task.assignee_id == worker_agent
                    assert auth is not None and auth.status == "consumed"
                    assert auth.consumed_at == consumed1
                    assert acceptance is not None and acceptance.status == "accepted"
                    failed = await session.scalar(
                        select(func.count())
                        .select_from(OutboxEvent)
                        .where(
                            OutboxEvent.aggregate_id == task1,
                            OutboxEvent.type == "task.execution_failed",
                        )
                    )
                    assert failed == 0

                # 2. Lost-first wins: failure commits; late confirmation/start/failure
                #    cannot revive or alter the task.
                task2, auth2, acceptance2, ctx2, consumed2 = await _consume_agent_task(
                    db, data, project_id, admin_actor, worker_agent, "BC5 lost wins"
                )
                async with db.session_factory() as session:
                    await port.fail_started_run(
                        session, **_fail_ctx(data, project_id, task2, auth2)
                    )
                    await session.commit()
                async with db.session_factory() as session:
                    with pytest.raises(DomainError) as err:
                        await port.run_started(session, **ctx2)
                    assert err.value.code == "state_conflict"
                    await session.rollback()
                async with db.session_factory() as session:
                    with pytest.raises(DomainError) as err:
                        await port.fail_started_run(
                            session, **_fail_ctx(data, project_id, task2, auth2)
                        )
                    assert err.value.code == "state_conflict"
                    await session.rollback()
                async with db.session_factory() as session:
                    task = await session.get(Task, task2)
                    auth = await session.get(TaskExecutionAuthorization, auth2)
                    acceptance = await session.get(TaskAcceptance, acceptance2)
                    assert task is not None and task.status == "open"
                    assert task.assignee_id is None
                    assert auth is not None and auth.status == "consumed"
                    assert auth.consumed_at == consumed2
                    assert acceptance is not None and acceptance.status == "superseded"
                    started = await session.scalar(
                        select(func.count())
                        .select_from(OutboxEvent)
                        .where(
                            OutboxEvent.aggregate_id == task2,
                            OutboxEvent.type == "task.started",
                        )
                    )
                    failed = await session.scalar(
                        select(func.count())
                        .select_from(OutboxEvent)
                        .where(
                            OutboxEvent.aggregate_id == task2,
                            OutboxEvent.type == "task.execution_failed",
                        )
                    )
                    assert started == 1 and failed == 1

                # 3. An already-started run is not expired when the deadline later passes.
                task3, auth3, _acceptance3, _ctx3, consumed3 = await _consume_agent_task(
                    db, data, project_id, admin_actor, worker_agent, "BC5 post-start deadline"
                )
                async with db.session_factory() as session:
                    auth = await session.get(TaskExecutionAuthorization, auth3)
                    assert auth is not None
                    auth.expires_at = datetime.now(UTC) - timedelta(seconds=1)
                    await session.commit()
                expiry_port = FakeUnstartedRunPort()
                error: DomainError | None = None
                async with db.session_factory() as session:
                    try:
                        await _task_service(session, run_port=expiry_port).expire_authorization(
                            authorization_id=auth3
                        )
                        await session.commit()
                    except DomainError as exc:
                        await session.rollback()
                        error = exc
                assert error is not None and error.code == "state_conflict"
                assert expiry_port.calls == []
                async with db.session_factory() as session:
                    task = await session.get(Task, task3)
                    auth = await session.get(TaskExecutionAuthorization, auth3)
                    assert task is not None and task.status == "in_progress"
                    assert auth is not None and auth.status == "consumed"
                    assert auth.consumed_at == consumed3
                    expired_events = await session.scalar(
                        select(func.count())
                        .select_from(OutboxEvent)
                        .where(
                            OutboxEvent.aggregate_id == task3,
                            OutboxEvent.type == "task.execution_authorization_expired",
                        )
                    )
                    assert expired_events == 0
            finally:
                await db.dispose()

        asyncio.run(run())
    finally:
        _cleanup(settings, data)


def test_worker_start_expire_after_cancel_write_failure_retries() -> None:
    """BC-3 / C-T4: cancel port succeeds then C write fails -> rollback and retry works."""

    settings, data = _seed()
    fake, agents = _fake_with_agents(data, ("mgr", "admin1"))
    admin1 = _principal(data, "admin1")
    admin_actor = TaskActor("user", data["admin1_id"])
    worker_agent = new_id()
    try:
        project_id = asyncio.run(
            _create_svc_project(
                settings, data, fake, admin1, "H-01 cancel write fail", agents["mgr"]
            )
        )

        async def run() -> None:
            db = create_database(settings)
            try:
                task_id, auth_id, _ = await _create_agent_task(
                    db, data, project_id, admin_actor, worker_agent, "Cancel write failure"
                )
                async with db.session_factory() as session:
                    auth = await session.get(TaskExecutionAuthorization, auth_id)
                    assert auth is not None
                    auth.expires_at = datetime.now(UTC) - timedelta(seconds=1)
                    await session.commit()

                cancel_port = FakeUnstartedRunPort(result=0)
                with patch(
                    "kyfab.modules.work.service.supersede_acceptance",
                    side_effect=RuntimeError("acceptance write failed"),
                ):
                    async with db.session_factory() as session:
                        with pytest.raises(RuntimeError, match="acceptance write failed"):
                            await _task_service(session, run_port=cancel_port).expire_authorization(
                                authorization_id=auth_id
                            )
                        await session.rollback()
                assert len(cancel_port.calls) == 1
                async with db.session_factory() as session:
                    task = await session.get(Task, task_id)
                    auth = await session.get(TaskExecutionAuthorization, auth_id)
                    acceptance = await session.scalar(
                        select(TaskAcceptance).where(TaskAcceptance.task_id == task_id)
                    )
                    assert task is not None and task.status == "authorized"
                    assert task.assignee_id == worker_agent
                    assert auth is not None and auth.status == "approved"
                    assert acceptance is not None and acceptance.status == "accepted"
                    expired_events = await session.scalar(
                        select(func.count())
                        .select_from(OutboxEvent)
                        .where(
                            OutboxEvent.aggregate_id == task_id,
                            OutboxEvent.type == "task.execution_authorization_expired",
                        )
                    )
                    assert expired_events == 0

                retry_port = FakeUnstartedRunPort(result=0)
                async with db.session_factory() as session:
                    await _task_service(session, run_port=retry_port).expire_authorization(
                        authorization_id=auth_id
                    )
                    await session.commit()
                assert len(retry_port.calls) == 1
                async with db.session_factory() as session:
                    auth = await session.get(TaskExecutionAuthorization, auth_id)
                    task = await session.get(Task, task_id)
                    assert auth is not None and auth.status == "expired"
                    assert task is not None and task.status == "open"
                    expired_events = await session.scalar(
                        select(func.count())
                        .select_from(OutboxEvent)
                        .where(
                            OutboxEvent.aggregate_id == task_id,
                            OutboxEvent.type == "task.execution_authorization_expired",
                        )
                    )
                    assert expired_events == 1
            finally:
                await db.dispose()

        asyncio.run(run())
    finally:
        _cleanup(settings, data)


def test_worker_start_expiry_sweep_trigger_retries_after_failure() -> None:
    """C-T4: runnable sweep entry selects candidates, retries dependency failure."""

    settings, data = _seed()
    fake, agents = _fake_with_agents(data, ("mgr", "admin1"))
    admin1 = _principal(data, "admin1")
    admin_actor = TaskActor("user", data["admin1_id"])
    worker_agent = new_id()
    try:
        project_id = asyncio.run(
            _create_svc_project(settings, data, fake, admin1, "H-01 sweep", agents["mgr"])
        )

        async def run() -> None:
            db = create_database(settings)
            try:
                task_id, auth_id, _ = await _create_agent_task(
                    db, data, project_id, admin_actor, worker_agent, "Sweep retry"
                )
                async with db.session_factory() as session:
                    auth = await session.get(TaskExecutionAuthorization, auth_id)
                    assert auth is not None
                    auth.expires_at = datetime.now(UTC) - timedelta(seconds=1)
                    await session.commit()

                # First sweep: dependency failure is retried per candidate, returned for next tick.
                failing_port = FakeUnstartedRunPort(error=RuntimeError("cancel down"))
                first = await run_expiry_sweep(
                    db.session_factory,
                    unstarted_run_port=failing_port,
                    max_attempts=2,
                )
                assert first.expired == 0
                assert first.skipped == 0
                assert [(f.authorization_id, f.error_code) for f in first.failures] == [
                    (auth_id, "dependency_unavailable")
                ]
                assert len(failing_port.calls) == 2
                async with db.session_factory() as session:
                    auth = await session.get(TaskExecutionAuthorization, auth_id)
                    task = await session.get(Task, task_id)
                    acceptance = await session.scalar(
                        select(TaskAcceptance).where(TaskAcceptance.task_id == task_id)
                    )
                    assert auth is not None and auth.status == "approved"
                    assert task is not None and task.status == "authorized"
                    assert task.assignee_id == worker_agent
                    assert acceptance is not None and acceptance.status == "accepted"
                    expired_events = await session.scalar(
                        select(func.count())
                        .select_from(OutboxEvent)
                        .where(
                            OutboxEvent.aggregate_id == task_id,
                            OutboxEvent.type == "task.execution_authorization_expired",
                        )
                    )
                    assert expired_events == 0

                # Next sweep: retry succeeds; a further sweep has no due candidates.
                good_port = FakeUnstartedRunPort(result=0)
                second = await run_expiry_sweep(
                    db.session_factory,
                    unstarted_run_port=good_port,
                    max_attempts=2,
                )
                assert second.expired == 1
                assert second.failures == []
                assert len(good_port.calls) == 1
                third = await run_expiry_sweep(
                    db.session_factory,
                    unstarted_run_port=good_port,
                    max_attempts=2,
                )
                assert third.expired == 0 and third.skipped == 0 and third.failures == []
                assert len(good_port.calls) == 1
                async with db.session_factory() as session:
                    auth = await session.get(TaskExecutionAuthorization, auth_id)
                    task = await session.get(Task, task_id)
                    assert auth is not None and auth.status == "expired"
                    assert task is not None and task.status == "open"
                    acceptance = await session.scalar(
                        select(TaskAcceptance).where(TaskAcceptance.task_id == task_id)
                    )
                    assert acceptance is not None and acceptance.status == "superseded"
                    expired_events = await session.scalar(
                        select(func.count())
                        .select_from(OutboxEvent)
                        .where(
                            OutboxEvent.aggregate_id == task_id,
                            OutboxEvent.type == "task.execution_authorization_expired",
                        )
                    )
                    assert expired_events == 1
            finally:
                await db.dispose()

        asyncio.run(run())
    finally:
        _cleanup(settings, data)
