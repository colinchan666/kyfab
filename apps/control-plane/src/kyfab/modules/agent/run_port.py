"""B-owned ``UnstartedRunPort`` adapter for H-01 / B3.

C calls :meth:`UnstartedRunAdapter.cancel_unstarted_runs` from inside its
own expiry/revoke transaction (after locking Task -> Authorization). The
adapter:

- locks the matching ``agent.runs`` rows in a deterministic order
  (``ORDER BY id FOR UPDATE``) and re-reads them;
- first checks the invariant: a *started* worker Run for an authorization
  C still treats as unconsumed is a contradiction -> ``state_conflict``
  (the caller's transaction rolls back; nothing is quietly returned to
  ``open``);
- cancels only ``kind=worker`` rows with all four locators matching and
  ``status IN (queued, leased)``; terminal/started runs and other
  authorizations/non-worker runs are never touched;
- for a ``leased`` run also records the ``run.cancel`` withdrawal command
  in the same transaction, and queues the node notification to be sent
  only **after** commit (a rollback drops it);
- never calls C back and never commits the caller's session.

Repeated calls are idempotent: already-cancelled rows no longer match and
the return value is the number cancelled by *this* call (0 when none).
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import event, select
from sqlalchemy.ext.asyncio import AsyncSession

from kyfab.core.errors import DomainError
from kyfab.core.ids import new_id
from kyfab.modules.agent.models import (
    RUN_STATUS_CANCELLED,
    RUN_STATUS_LEASED,
    RUN_STATUS_QUEUED,
    RUN_STATUS_RUNNING,
    RUN_STATUS_WAITING_APPROVAL,
    GatewayCommand,
    Run,
)
from kyfab.modules.work.worker_ports import UnstartedRunPort  # noqa: F401 — protocol conformance

logger = logging.getLogger(__name__)

AUTHORIZATION_WITHDRAWN_REASON = "authorization_withdrawn"
_WITHDRAWAL_DETAIL = "execution authorization is no longer valid before worker start"

_PENDING_KEY = "kyfab.agent.unstarted_run_notifications"
_NOTIFY_KEY = "kyfab.agent.unstarted_run_notify"
_LISTENER_KEY = "kyfab.agent.unstarted_run_listener"

#: Async callback ``(runtime_id, frame) -> None`` used after commit.
Notify = Callable[[str, dict[str, Any]], Awaitable[None]]


async def _noop_notify(runtime_id: str, frame: dict[str, Any]) -> None:
    return None


class UnstartedRunAdapter:
    """Real adapter B provides for C's ``UnstartedRunPort``."""

    def __init__(self, notify: Notify | None = None) -> None:
        self._notify = notify

    async def cancel_unstarted_runs(
        self,
        session: AsyncSession,
        *,
        enterprise_id: str,
        project_id: str,
        task_id: str,
        authorization_id: str,
    ) -> int:
        rows = list(
            await session.scalars(
                select(Run)
                .where(
                    Run.enterprise_id == enterprise_id,
                    Run.project_id == project_id,
                    Run.task_id == task_id,
                    Run.authorization_id == authorization_id,
                    Run.kind == "worker",
                )
                .order_by(Run.id)
                .with_for_update()
            )
        )

        # Invariant first, before any mutation: a started worker Run for an
        # authorization C still considers unconsumed means state is
        # contradictory. Report and let the caller roll back.
        for row in rows:
            if row.started_at is not None or row.status in (
                RUN_STATUS_RUNNING,
                RUN_STATUS_WAITING_APPROVAL,
            ):
                raise DomainError(
                    "state_conflict",
                    "Invariant conflict: a started worker Run exists for an unconsumed "
                    "execution authorization",
                )

        now = datetime.now(UTC)
        cancelled = 0
        for row in rows:
            # Re-verify every locator under the lock; anything that does not
            # match exactly is left untouched.
            if (
                str(row.enterprise_id) != str(enterprise_id)
                or str(row.project_id) != str(project_id)
                or str(row.task_id) != str(task_id)
                or str(row.authorization_id) != str(authorization_id)
                or row.kind != "worker"
            ):
                continue
            if row.status not in (RUN_STATUS_QUEUED, RUN_STATUS_LEASED):
                continue
            previous_status = row.status
            row.status = RUN_STATUS_CANCELLED
            row.terminal_at = now
            row.cancel_reason_code = AUTHORIZATION_WITHDRAWN_REASON
            row.cancel_reason_detail = _WITHDRAWAL_DETAIL
            cancelled += 1
            if previous_status == RUN_STATUS_LEASED and row.runtime_id is not None:
                self._record_withdrawal(session, row, now)
        await session.flush()
        return cancelled

    def _record_withdrawal(self, session: AsyncSession, run: Run, now: datetime) -> None:
        """Record the run.cancel command and queue its post-commit notice."""

        command_id = f"cmd-{new_id()}"
        payload: dict[str, Any] = {
            "run_id": str(run.id),
            "reason_code": AUTHORIZATION_WITHDRAWN_REASON,
            "detail": _WITHDRAWAL_DETAIL,
        }
        session.add(
            GatewayCommand(
                command_id=command_id,
                command_type="run.cancel",
                run_id=run.id,
                runtime_id=run.runtime_id,
                payload=payload,
                ack_status=None,
                sent_at=now,
            )
        )
        frame: dict[str, Any] = {
            "protocol_version": 1,
            "message_id": f"cp-{new_id()}",
            "type": "run.cancel",
            "command_id": command_id,
            "correlation_id": None,
            "payload": payload,
        }
        _queue_notification(session, self._notify, str(run.runtime_id), frame)


def _queue_notification(
    session: AsyncSession,
    notify: Notify | None,
    runtime_id: str,
    frame: dict[str, Any],
) -> None:
    sync_session = session.sync_session
    pending: list[tuple[str, dict[str, Any]]] = sync_session.info.setdefault(_PENDING_KEY, [])
    pending.append((runtime_id, frame))
    if not sync_session.info.get(_LISTENER_KEY):
        sync_session.info[_LISTENER_KEY] = True
        sync_session.info[_NOTIFY_KEY] = notify or _noop_notify
        event.listen(sync_session, "after_commit", _fire_notifications)
        event.listen(sync_session, "after_rollback", _drop_notifications)


def _fire_notifications(sync_session: Any) -> None:
    pending = sync_session.info.pop(_PENDING_KEY, [])
    if not pending:
        return
    notify = sync_session.info.get(_NOTIFY_KEY) or _noop_notify
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        logger.warning("agent gateway: committed withdrawal notifications dropped (no loop)")
        return
    loop.create_task(_send_notifications(notify, pending))


def _drop_notifications(sync_session: Any) -> None:
    sync_session.info.pop(_PENDING_KEY, None)


async def _send_notifications(
    notify: Notify,
    pending: list[tuple[str, dict[str, Any]]],
) -> None:
    for runtime_id, frame in pending:
        try:
            await notify(runtime_id, frame)
        except Exception:  # noqa: BLE001 — best effort after commit; lease/command recovery
            logger.warning(
                "agent gateway: withdrawal notice failed for runtime %s",
                runtime_id,
                exc_info=True,
            )
