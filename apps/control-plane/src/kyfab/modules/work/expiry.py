"""Runnable system expiry sweep entry for worker execution authorizations (h-01 rev 2).

The sweep only selects candidate authorization IDs without locking them; each
candidate is processed in its own transaction through
``TaskStateMachineService.expire_authorization`` (Task -> Authorization locks,
re-validation, ``UnstartedRunPort.cancel_unstarted_runs``, expiry mutation).
A transient ``dependency_unavailable`` failure is retried up to
``max_attempts`` per candidate and otherwise returned to the caller/scheduler
so it can retry on the next tick. ``state_conflict`` means the candidate was
resolved concurrently (started/consumed/already expired) and is skipped.

A deployment scheduler calls ``run_expiry_sweep(session_factory,
unstarted_run_port=<B real adapter>)``; the real B adapter and deployment
wiring land with B/X-02 (not bundled here).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from kyfab.core.errors import DomainError
from kyfab.modules.work.models import TaskExecutionAuthorization
from kyfab.modules.work.service import TaskActor, TaskGuard, TaskStateMachineService
from kyfab.modules.work.state_machine import AUTHORIZATION_APPROVED, AUTHORIZATION_PENDING
from kyfab.modules.work.worker_ports import UnstartedRunPort


async def list_due_authorization_ids(
    session: AsyncSession,
    *,
    now: datetime | None = None,
    limit: int = 200,
) -> list[str]:
    """Select candidate pending/approved authorization IDs without locking them."""

    due_now = now.astimezone(UTC) if now is not None else datetime.now(UTC)
    rows = await session.scalars(
        select(TaskExecutionAuthorization.id)
        .where(
            TaskExecutionAuthorization.status.in_((AUTHORIZATION_PENDING, AUTHORIZATION_APPROVED)),
            or_(
                TaskExecutionAuthorization.expires_at.is_(None),
                TaskExecutionAuthorization.expires_at <= due_now,
            ),
        )
        .order_by(
            TaskExecutionAuthorization.expires_at.asc().nullsfirst(),
            TaskExecutionAuthorization.created_at.asc(),
        )
        .limit(limit)
    )
    return list(rows)


@dataclass(frozen=True, slots=True)
class ExpiryFailure:
    authorization_id: str
    error_code: str
    message: str


@dataclass(slots=True)
class ExpirySweepResult:
    expired: int = 0
    skipped: int = 0
    failures: list[ExpiryFailure] = field(default_factory=list)


class _SystemExpiryGuard:
    """Guard placeholder for the system-only sweep (human commands stay denied)."""

    async def may_offer(self, *, task: Any, actor: TaskActor) -> bool:
        return False

    async def assignee_is_eligible(
        self, *, project_id: str, assignee_type: str, assignee_id: str
    ) -> bool:
        return False

    async def may_accept(self, *, task: Any, actor: TaskActor) -> bool:
        return False

    async def may_start(self, *, task: Any, actor: TaskActor) -> bool:
        return False

    async def may_submit(self, *, task: Any, actor: TaskActor) -> bool:
        return False

    async def may_review(self, *, task: Any, actor: TaskActor) -> bool:
        return False

    async def may_cancel(self, *, task: Any, actor: TaskActor) -> bool:
        return False

    async def may_decide(self, *, task: Any, actor: TaskActor) -> bool:
        return False


async def run_expiry_sweep(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    unstarted_run_port: UnstartedRunPort,
    guard: TaskGuard | None = None,
    now: datetime | None = None,
    limit: int = 200,
    max_attempts: int = 2,
) -> ExpirySweepResult:
    """Process due authorizations one by one in independent transactions."""

    if max_attempts < 1:
        raise ValueError("max_attempts must be >= 1")
    effective_guard: TaskGuard = guard if guard is not None else _SystemExpiryGuard()
    result = ExpirySweepResult()
    async with session_factory() as scan_session:
        candidate_ids = await list_due_authorization_ids(scan_session, now=now, limit=limit)
    for authorization_id in candidate_ids:
        for attempt in range(1, max_attempts + 1):
            async with session_factory() as session:
                service = TaskStateMachineService(
                    session,
                    effective_guard,
                    unstarted_run_port=unstarted_run_port,
                )
                try:
                    await service.expire_authorization(authorization_id=authorization_id)
                    await session.commit()
                    result.expired += 1
                    break
                except DomainError as exc:
                    await session.rollback()
                    if exc.code == "state_conflict":
                        result.skipped += 1
                        break
                    if exc.code == "dependency_unavailable" and attempt < max_attempts:
                        continue
                    result.failures.append(
                        ExpiryFailure(
                            authorization_id=authorization_id,
                            error_code=exc.code,
                            message=exc.message,
                        )
                    )
                    break
    return result
