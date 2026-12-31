"""H-01 rev 2 worker two-phase start: coordinator, delivery and recovery.

Logical worker start happens ONLY when the transaction handling
``run.start_requested`` commits: Run ``leased -> running`` with
``Run.started_at == consumed_at``, C's ``authorized -> in_progress`` and
``approved -> consumed`` with its Task Outbox event, and the single
``agent.run_start_permits`` grant row plus its stable
``run.start_granted`` command. The frame is sent only after commit, and
only after a delivery attempt is persisted.

The WebSocket ``run.started`` frame from the node is the *actual*
confirmation of the driver start; it only records ``confirmed_at`` on
the permit.

The reconciler converges committed-but-unconfirmed grants that can no
longer execute (never attempted => failed; explicitly rejected =>
failed; past the confirmation grace => lost). It calls C's
``fail_started_run`` first (Task -> Authorization locks), then locks the
Run and re-verifies; if a confirmation or cancellation won, the whole
transaction (including C's writes) rolls back.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from kyfab.api.errors import AppError
from kyfab.core.errors import DomainError
from kyfab.core.ids import new_id
from kyfab.modules.agent.gateway import (
    DEFAULT_HEARTBEAT_SECONDS,
    GatewayError,
    _aware_utc,
    _run_locator,
    _translate_port_error,
)
from kyfab.modules.agent.models import (
    PERMIT_STATUS_DENIED,
    PERMIT_STATUS_FAILED,
    PERMIT_STATUS_GRANTED,
    PERMIT_STATUS_LOST,
    RUN_STATUS_FAILED,
    RUN_STATUS_LOST,
    RUN_STATUS_RUNNING,
    GatewayCommand,
    Run,
    RunStartPermit,
)
from kyfab.modules.agent.ports import AuthorizationSnapshot, WorkerAuthorizationPort

logger = logging.getLogger(__name__)

PROTOCOL_VERSION = 1

# Denial reason enum from the A/X-01 handshake contract (revision 2).
DENY_AUTHORIZATION_INVALID = "authorization_invalid"
DENY_LEASE_INVALID = "lease_invalid"
DENY_RUN_NOT_STARTABLE = "run_not_startable"
DENY_DEPENDENCY_UNAVAILABLE = "dependency_unavailable"
DENY_REQUEST_CONFLICT = "request_conflict"
DENY_REASONS = frozenset(
    {
        DENY_AUTHORIZATION_INVALID,
        DENY_LEASE_INVALID,
        DENY_RUN_NOT_STARTABLE,
        DENY_DEPENDENCY_UNAVAILABLE,
        DENY_REQUEST_CONFLICT,
    }
)

# Recovery failure codes recorded on Run.failure_code / permit.failure_code.
FAIL_GRANT_REJECTED = "start_grant_rejected"
FAIL_GRANT_UNDELIVERED = "start_grant_undelivered"
FAIL_UNCONFIRMED = "start_unconfirmed"

MAX_GRANT_ATTEMPTS = 4  # initial send + at most 3 resends
GRANT_RESEND_MIN_INTERVAL = timedelta(seconds=1)

SessionFactory = Callable[[], Any]
Sender = Callable[[str, dict[str, Any]], Awaitable[None]]
Now = Callable[[], datetime]


def _now() -> datetime:
    return datetime.now(UTC)


def _frame(
    frame_type: str,
    payload: dict[str, Any],
    *,
    message_id: str | None = None,
    command_id: str | None = None,
    correlation_id: str | None = None,
) -> dict[str, Any]:
    return {
        "protocol_version": PROTOCOL_VERSION,
        "message_id": message_id or f"cp-{new_id()}",
        "type": frame_type,
        "command_id": command_id,
        "correlation_id": correlation_id,
        "payload": payload,
    }


@dataclass(frozen=True, slots=True)
class PermitView:
    """Detached copy of a persisted decision (safe after session close)."""

    run_id: str
    lease_id: str
    status: str
    runtime_id: str | None
    request_message_id: str | None
    deny_reason: str | None
    grant_command_id: str | None
    grant_expires_at: datetime | None
    confirmed_at: datetime | None

    @classmethod
    def of(cls, permit: RunStartPermit) -> PermitView:
        return cls(
            run_id=str(permit.run_id),
            lease_id=str(permit.lease_id),
            status=str(permit.status),
            runtime_id=str(permit.runtime_id) if permit.runtime_id is not None else None,
            request_message_id=permit.request_message_id,
            deny_reason=permit.deny_reason,
            grant_command_id=permit.grant_command_id,
            grant_expires_at=permit.grant_expires_at,
            confirmed_at=permit.confirmed_at,
        )


class _Refusal(Exception):
    """Internal: a first decision attempt refused with a deny reason."""

    def __init__(self, reason_code: str) -> None:
        super().__init__(reason_code)
        self.reason_code = reason_code


class WorkerStartCoordinator:
    """Processes ``run.start_requested`` and sends grant/denial after commit."""

    def __init__(
        self,
        session_factory: SessionFactory,
        authorizations: WorkerAuthorizationPort | None,
        sender: Sender,
        *,
        now: Now = _now,
    ) -> None:
        self._session_factory = session_factory
        self._authorizations = authorizations
        self._sender = sender
        self._now = now

    # ------------------------------------------------------------------
    # entry point
    # ------------------------------------------------------------------

    async def handle_request(
        self,
        runtime_id: str,
        *,
        worker_start_v1: bool,
        frame: dict[str, Any],
    ) -> None:
        parsed = self._parse_frame(frame)
        if not worker_start_v1:
            raise GatewayError(
                "invalid_frame",
                "worker_start_v1 was not negotiated on this connection",
            )
        run_id, lease_id, request_message_id, lease_command_id = parsed

        pre = await self._pre_read(runtime_id, frame, run_id, lease_id, lease_command_id)
        if pre.existing is not None:
            await self._respond_existing(
                runtime_id, frame, pre.existing, run_id=run_id, lease_id=lease_id
            )
            return

        try:
            outcome = await self._first_decision(
                runtime_id,
                frame,
                run_id=run_id,
                lease_id=lease_id,
                request_message_id=request_message_id,
                lease_command_id=lease_command_id,
            )
        except _Refusal as refusal:
            await self._persist_denial_and_respond(
                runtime_id,
                frame,
                run_id=run_id,
                lease_id=lease_id,
                lease_command_id=lease_command_id,
                reason_code=refusal.reason_code,
            )
            return

        if outcome.kind == "existing":
            assert outcome.permit is not None
            await self._respond_existing(
                runtime_id, frame, outcome.permit, run_id=run_id, lease_id=lease_id
            )
            return
        # Committed grant: send from the persisted record (attempt first).
        await self._attempt_grant_send(runtime_id, run_id, lease_id)

    # ------------------------------------------------------------------
    # frame validation / pre-read
    # ------------------------------------------------------------------

    def _parse_frame(self, frame: dict[str, Any]) -> tuple[str, str, str, str]:
        if frame.get("type") != "run.start_requested":
            raise GatewayError("invalid_frame", "expected run.start_requested")
        if frame.get("command_id") is not None:
            raise GatewayError("invalid_frame", "run.start_requested carries no command_id")
        payload = frame.get("payload")
        if not isinstance(payload, dict) or set(payload.keys()) != {"run_id", "lease_id"}:
            raise GatewayError(
                "invalid_frame", "run.start_requested payload must be exactly run_id and lease_id"
            )
        run_id = payload.get("run_id")
        lease_id = payload.get("lease_id")
        if not isinstance(run_id, str) or not run_id:
            raise GatewayError("invalid_frame", "run.start_requested requires run_id")
        if not isinstance(lease_id, str) or not lease_id or len(lease_id) > 128:
            raise GatewayError("invalid_frame", "run.start_requested requires lease_id")
        message_id = frame.get("message_id")
        if not isinstance(message_id, str) or not message_id or len(message_id) > 128:
            raise GatewayError("invalid_frame", "run.start_requested requires message_id")
        correlation_id = frame.get("correlation_id")
        if not isinstance(correlation_id, str) or not correlation_id:
            raise GatewayError(
                "invalid_frame", "run.start_requested requires correlation_id (lease command)"
            )
        return run_id, lease_id, message_id, correlation_id

    async def _pre_read(
        self,
        runtime_id: str,
        _frame: dict[str, Any],
        run_id: str,
        lease_id: str,
        lease_command_id: str,
    ) -> _PreRead:
        async with self._session_factory() as session:
            run = await session.get(Run, run_id)
            if run is None:
                raise GatewayError("unknown_run", "no such run")
            if run.kind != "worker":
                raise GatewayError("invalid_frame", "run is not a worker run")
            if run.runtime_id is None or str(run.runtime_id) != runtime_id:
                raise GatewayError("wrong_runtime", "run belongs to another runtime")
            if str(run.lease_id) != lease_id:
                raise GatewayError(
                    "invalid_frame", "start request does not match the current lease"
                )
            if run.lease_command_id != lease_command_id:
                raise GatewayError(
                    "invalid_frame", "correlation_id does not match the lease command"
                )
            permit = await session.get(RunStartPermit, (run_id, lease_id))
            return _PreRead(existing=PermitView.of(permit) if permit is not None else None)

    # ------------------------------------------------------------------
    # first decision transaction
    # ------------------------------------------------------------------

    async def _first_decision(
        self,
        runtime_id: str,
        frame: dict[str, Any],
        *,
        run_id: str,
        lease_id: str,
        request_message_id: str,
        lease_command_id: str,
    ) -> _DecisionOutcome:
        async with self._session_factory() as session:
            run = await session.get(Run, run_id)
            if run is None:
                raise GatewayError("unknown_run", "no such run")
            locator = _run_locator(run)
            lease_before = (str(run.lease_id), run.lease_command_id, run.lease_expires_at)

            # 1) C pre-check: locks Task -> Authorization (C-owned), no write.
            snapshot = await self._assert_startable(session, run)

            # 2) Lock the Run FOR UPDATE and re-verify every association.
            locked = await session.get(
                Run,
                run_id,
                with_for_update=True,
                populate_existing=True,
            )
            if locked is None:
                raise GatewayError("unknown_run", "no such run")
            if (
                _run_locator(locked) != locator
                or (
                    str(locked.lease_id),
                    locked.lease_command_id,
                    locked.lease_expires_at,
                )
                != lease_before
            ):
                raise _Refusal(DENY_LEASE_INVALID)
            if str(locked.lease_id) != lease_id or locked.lease_command_id != lease_command_id:
                raise _Refusal(DENY_LEASE_INVALID)
            if locked.runtime_id is None or str(locked.runtime_id) != runtime_id:
                raise _Refusal(DENY_LEASE_INVALID)

            # 3) A concurrent request may have committed a decision while we
            # waited for the locks: re-read it instead of mis-classifying a
            # retry as a consumed-authorization refusal.
            existing = await session.get(
                RunStartPermit,
                (run_id, lease_id),
                with_for_update=True,
                populate_existing=True,
            )
            if existing is not None:
                view = PermitView.of(existing)
                await session.rollback()
                return _DecisionOutcome(kind="existing", permit=view)

            now = self._now()
            lease_expires_at = _aware_utc(locked.lease_expires_at)
            expires_at = _aware_utc(snapshot.expires_at)
            if expires_at is None or now >= expires_at:
                raise _Refusal(DENY_AUTHORIZATION_INVALID)
            if lease_expires_at is None or now >= lease_expires_at:
                raise _Refusal(DENY_LEASE_INVALID)
            if locked.status != "leased" or not locked.task_id or not locked.authorization_id:
                raise _Refusal(DENY_RUN_NOT_STARTABLE)
            if snapshot.authorization_id != str(locked.authorization_id):
                raise _Refusal(DENY_AUTHORIZATION_INVALID)

            # 4) Consume: C checks both deadlines at one UTC instant and
            # returns the persisted consumed_at. Same transaction writes Run
            # leased->running, started_at, the unique permit and its command.
            consumed_at = await self._port_run_started(session, locked)
            grant_command_id = f"cmd-{new_id()}"
            grant_expires_at = locked.lease_expires_at
            permit = RunStartPermit(
                run_id=locked.id,
                lease_id=lease_id,
                status=PERMIT_STATUS_GRANTED,
                runtime_id=locked.runtime_id,
                lease_command_id=lease_command_id,
                request_message_id=request_message_id,
                grant_command_id=grant_command_id,
                grant_expires_at=grant_expires_at,
                grant_attempts=0,
                created_at=now,
                updated_at=now,
            )
            grant_payload = {
                "run_id": str(locked.id),
                "lease_id": lease_id,
                "runtime_id": runtime_id,
                "grant_expires_at": grant_expires_at.isoformat(),
            }
            session.add(permit)
            session.add(
                GatewayCommand(
                    command_id=grant_command_id,
                    command_type="run.start_granted",
                    run_id=locked.id,
                    runtime_id=runtime_id,
                    payload=grant_payload,
                    ack_status=None,
                    sent_at=now,
                    attempts=0,
                )
            )
            locked.status = RUN_STATUS_RUNNING
            locked.started_at = consumed_at
            try:
                await session.flush()
                await session.commit()
            except IntegrityError:
                # A concurrent decision won the unique (run_id, lease_id):
                # roll back and let the caller answer from the committed one.
                await session.rollback()
                return await self._reload_existing(run_id, lease_id)
            except Exception:
                # Commit outcome unknown: never blindly deny or re-consume;
                # read the unique decision back in a new session.
                logger.warning(
                    "worker start commit outcome unknown run_id=%s lease_id=%s",
                    run_id,
                    lease_id,
                    exc_info=True,
                )
                return await self._reload_existing(run_id, lease_id)
            return _DecisionOutcome(kind="granted")

    async def _reload_existing(self, run_id: str, lease_id: str) -> _DecisionOutcome:
        async with self._session_factory() as session:
            permit = await session.get(RunStartPermit, (run_id, lease_id))
            if permit is not None:
                return _DecisionOutcome(kind="existing", permit=PermitView.of(permit))
        return _DecisionOutcome(kind="unknown")

    async def _assert_startable(self, session: AsyncSession, run: Run) -> AuthorizationSnapshot:
        port = self._authorizations
        if port is None:
            raise _Refusal(DENY_DEPENDENCY_UNAVAILABLE)
        if not run.task_id or not run.authorization_id:
            raise _Refusal(DENY_RUN_NOT_STARTABLE)
        try:
            snapshot = await port.assert_authorization_startable(
                session,
                enterprise_id=str(run.enterprise_id),
                project_id=str(run.project_id),
                task_id=str(run.task_id),
                authorization_id=str(run.authorization_id),
                agent_id=str(run.agent_id),
                agent_version_id=str(run.agent_version_id),
            )
        except Exception as exc:  # noqa: BLE001 — port boundary
            translated = _translate_port_error(exc)
            if translated.code == "dependency_unavailable":
                raise _Refusal(DENY_DEPENDENCY_UNAVAILABLE) from exc
            raise _Refusal(DENY_AUTHORIZATION_INVALID) from exc
        if (
            not isinstance(snapshot, AuthorizationSnapshot)
            or snapshot.authorization_id != str(run.authorization_id)
            or not snapshot.acceptance_id
            or _aware_utc(snapshot.expires_at) is None
        ):
            raise _Refusal(DENY_DEPENDENCY_UNAVAILABLE)
        return snapshot

    async def _port_run_started(self, session: AsyncSession, run: Run) -> datetime:
        port = self._authorizations
        if port is None:
            raise _Refusal(DENY_DEPENDENCY_UNAVAILABLE)
        if not run.task_id or not run.authorization_id:
            raise _Refusal(DENY_RUN_NOT_STARTABLE)
        try:
            consumed_at = await port.run_started(
                session,
                enterprise_id=str(run.enterprise_id),
                project_id=str(run.project_id),
                task_id=str(run.task_id),
                authorization_id=str(run.authorization_id),
                agent_id=str(run.agent_id),
                agent_version_id=str(run.agent_version_id),
                run_id=str(run.id),
                lease_expires_at=run.lease_expires_at,
            )
        except Exception as exc:  # noqa: BLE001 — port boundary
            translated = _translate_port_error(exc)
            if translated.code == "dependency_unavailable":
                raise _Refusal(DENY_DEPENDENCY_UNAVAILABLE) from exc
            raise _Refusal(DENY_AUTHORIZATION_INVALID) from exc
        normalized = _aware_utc(consumed_at)
        if normalized is None:
            raise _Refusal(DENY_DEPENDENCY_UNAVAILABLE)
        return normalized

    # ------------------------------------------------------------------
    # responses (denial / existing decision / grant delivery)
    # ------------------------------------------------------------------

    async def _persist_denial_and_respond(
        self,
        runtime_id: str,
        frame: dict[str, Any],
        *,
        run_id: str,
        lease_id: str,
        lease_command_id: str,
        reason_code: str,
    ) -> None:
        request_message_id = str(frame.get("message_id"))
        existing: PermitView | None = None
        async with self._session_factory() as session:
            permit = await session.get(RunStartPermit, (run_id, lease_id))
            if permit is not None:
                existing = PermitView.of(permit)
            else:
                now = self._now()
                session.add(
                    RunStartPermit(
                        run_id=run_id,
                        lease_id=lease_id,
                        status=PERMIT_STATUS_DENIED,
                        runtime_id=runtime_id,
                        lease_command_id=lease_command_id,
                        request_message_id=request_message_id,
                        deny_reason=reason_code,
                        created_at=now,
                        updated_at=now,
                    )
                )
                try:
                    await session.flush()
                    await session.commit()
                except IntegrityError:
                    await session.rollback()
                    existing = await self._reload_permit(run_id, lease_id)
        if existing is not None:
            await self._respond_existing(
                runtime_id, frame, existing, run_id=run_id, lease_id=lease_id
            )
            return
        await self._send_denied(runtime_id, frame, run_id, lease_id, reason_code)

    async def _reload_permit(self, run_id: str, lease_id: str) -> PermitView | None:
        async with self._session_factory() as session:
            permit = await session.get(RunStartPermit, (run_id, lease_id))
            return PermitView.of(permit) if permit is not None else None

    async def _respond_existing(
        self,
        runtime_id: str,
        frame: dict[str, Any],
        permit: PermitView,
        *,
        run_id: str,
        lease_id: str,
    ) -> None:
        if permit.runtime_id is not None and permit.runtime_id != runtime_id:
            raise GatewayError("wrong_runtime", "start decision belongs to another runtime")
        request_message_id = str(frame.get("message_id"))
        if permit.status == PERMIT_STATUS_GRANTED:
            if permit.request_message_id != request_message_id:
                # A different request id for an already-granted lease cannot
                # replace the granted decision; refuse this one.
                await self._send_denied(runtime_id, frame, run_id, lease_id, DENY_REQUEST_CONFLICT)
                return
            if permit.confirmed_at is not None:
                return  # already actually started; nothing to resend
            await self._attempt_grant_send(runtime_id, run_id, lease_id)
            return
        if permit.status == PERMIT_STATUS_DENIED:
            await self._send_denied(
                runtime_id,
                frame,
                run_id,
                lease_id,
                permit.deny_reason or DENY_RUN_NOT_STARTABLE,
            )
            return
        # failed / lost are terminal decisions for this lease.
        await self._send_denied(runtime_id, frame, run_id, lease_id, DENY_RUN_NOT_STARTABLE)

    async def _send_denied(
        self,
        runtime_id: str,
        request_frame: dict[str, Any],
        run_id: str,
        lease_id: str,
        reason_code: str,
    ) -> None:
        response = _frame(
            "run.start_denied",
            {"run_id": run_id, "lease_id": lease_id, "reason_code": reason_code},
            correlation_id=str(request_frame.get("message_id")),
        )
        await self._sender(runtime_id, response)

    async def _attempt_grant_send(self, runtime_id: str, run_id: str, lease_id: str) -> bool:
        """Persist a grant delivery attempt, then send the same permit."""

        frame: dict[str, Any] | None = None
        async with self._session_factory() as session:
            permit = await session.get(
                RunStartPermit,
                (run_id, lease_id),
                with_for_update=True,
                populate_existing=True,
            )
            if (
                permit is None
                or permit.status != PERMIT_STATUS_GRANTED
                or permit.confirmed_at is not None
                or permit.grant_command_id is None
                or permit.grant_expires_at is None
            ):
                return False
            now = self._now()
            if permit.grant_expires_at <= now:
                return False
            if permit.grant_ack_status == "rejected":
                return False
            if permit.grant_attempts >= MAX_GRANT_ATTEMPTS:
                return False
            if (
                permit.grant_last_attempt_at is not None
                and now - permit.grant_last_attempt_at < GRANT_RESEND_MIN_INTERVAL
            ):
                return False
            permit.grant_attempts += 1
            if permit.grant_first_attempt_at is None:
                permit.grant_first_attempt_at = now
            permit.grant_last_attempt_at = now
            # The attempt is durable BEFORE any network send.
            await session.commit()
            frame = _frame(
                "run.start_granted",
                {
                    "run_id": run_id,
                    "lease_id": lease_id,
                    "runtime_id": runtime_id,
                    "grant_expires_at": permit.grant_expires_at.isoformat(),
                },
                command_id=permit.grant_command_id,
                correlation_id=permit.request_message_id,
            )
        await self._sender(runtime_id, frame)
        return True


@dataclass(slots=True)
class _PreRead:
    existing: PermitView | None


@dataclass(slots=True)
class _DecisionOutcome:
    kind: str  # "granted" | "existing" | "unknown"
    permit: PermitView | None = None


# ----------------------------------------------------------------------
# command delivery (run.lease / run.cancel): attempt persisted before send
# ----------------------------------------------------------------------


async def persist_attempt_and_send(
    session_factory: SessionFactory,
    sender: Sender,
    *,
    command_id: str,
    runtime_id: str,
    frame: dict[str, Any],
) -> bool:
    """Persist a delivery attempt for a gateway command, then send the frame.

    If persisting the attempt fails, nothing is sent. A crash after the
    attempt row but before/without an ACK leaves "attempted, unknown"
    evidence — never "not delivered".
    """

    async with session_factory() as session:
        command = await session.get(
            GatewayCommand, command_id, with_for_update=True, populate_existing=True
        )
        if command is None:
            return False
        command.attempts = int(command.attempts or 0) + 1
        command.last_attempt_at = _now()
        await session.commit()
    try:
        await sender(runtime_id, frame)
    except Exception:  # noqa: BLE001 — post-commit delivery is best effort
        logger.warning(
            "gateway command delivery failed command_id=%s runtime_id=%s",
            command_id,
            runtime_id,
            exc_info=True,
        )
        return False
    return True


# ----------------------------------------------------------------------
# recovery reconciler (committed grant, no actual confirmation)
# ----------------------------------------------------------------------


@dataclass(slots=True)
class ReconcileReport:
    scanned: int = 0
    failed: int = 0
    lost: int = 0
    skipped: int = 0
    errors: int = 0

    def as_dict(self) -> dict[str, int]:
        return {
            "scanned": self.scanned,
            "failed": self.failed,
            "lost": self.lost,
            "skipped": self.skipped,
            "errors": self.errors,
        }


class WorkerStartReconciler:
    """Converges committed grants that can no longer execute."""

    def __init__(
        self,
        session_factory: SessionFactory,
        authorizations: WorkerAuthorizationPort | None,
        *,
        now: Now = _now,
        heartbeat_seconds: int = DEFAULT_HEARTBEAT_SECONDS,
    ) -> None:
        self._session_factory = session_factory
        self._authorizations = authorizations
        self._now = now
        self._grace = timedelta(seconds=2 * heartbeat_seconds)

    async def reconcile_once(
        self,
        *,
        limit: int = 100,
        run_ids: Sequence[str] | None = None,
    ) -> ReconcileReport:
        """One sweep; ``run_ids`` optionally narrows it to given Runs."""

        report = ReconcileReport()
        now = self._now()
        async with self._session_factory() as session:
            stmt = select(RunStartPermit.run_id, RunStartPermit.lease_id).where(
                RunStartPermit.status == PERMIT_STATUS_GRANTED,
                RunStartPermit.confirmed_at.is_(None),
                or_(
                    RunStartPermit.grant_ack_status == "rejected",
                    RunStartPermit.grant_expires_at <= now,
                ),
            )
            if run_ids is not None:
                stmt = stmt.where(RunStartPermit.run_id.in_(list(run_ids)))
            result = await session.execute(stmt.order_by(RunStartPermit.run_id).limit(limit))
            rows = result.all()
        for run_id, lease_id in rows:
            report.scanned += 1
            outcome = await self._converge(str(run_id), str(lease_id))
            if outcome == "failed":
                report.failed += 1
            elif outcome == "lost":
                report.lost += 1
            elif outcome == "error":
                report.errors += 1
            else:
                report.skipped += 1
        return report

    def _classify(self, permit: RunStartPermit, now: datetime) -> tuple[str, str] | None:
        # Explicit rejection by the node is proof the driver never ran.
        if permit.grant_ack_status == "rejected":
            return ("failed", FAIL_GRANT_REJECTED)
        if permit.grant_expires_at is None or permit.grant_expires_at > now:
            return None
        # Proof of never attempted delivery: the persisted attempt counter
        # stayed 0 past the deadline.
        if int(permit.grant_attempts or 0) == 0:
            return ("failed", FAIL_GRANT_UNDELIVERED)
        # Attempted but unconfirmed until the grace after the deadline:
        # the side-effect state is unknown -> lost.
        if now >= permit.grant_expires_at + self._grace:
            return ("lost", FAIL_UNCONFIRMED)
        return None

    async def _converge(self, run_id: str, lease_id: str) -> str:
        if self._authorizations is None:
            return "error"
        async with self._session_factory() as session:
            permit = await session.get(RunStartPermit, (run_id, lease_id))
            run = await session.get(Run, run_id)
            if permit is None or run is None:
                return "skipped"
            now = self._now()
            if permit.status != PERMIT_STATUS_GRANTED or permit.confirmed_at is not None:
                return "skipped"
            classified = self._classify(permit, now)
            if classified is None:
                return "skipped"
            outcome, code = classified
            if (
                run.kind != "worker"
                or run.status != RUN_STATUS_RUNNING
                or not run.task_id
                or not run.authorization_id
            ):
                return "skipped"
            locator = _run_locator(run)

            # C converges first: locks Task -> Authorization and stages the
            # task failure + outbox. On any conflict we roll back.
            try:
                await self._authorizations.fail_started_run(
                    session,
                    enterprise_id=str(run.enterprise_id),
                    project_id=str(run.project_id),
                    task_id=str(run.task_id),
                    authorization_id=str(run.authorization_id),
                    agent_id=str(run.agent_id),
                    agent_version_id=str(run.agent_version_id),
                    run_id=str(run.id),
                )
            except (AppError, DomainError):
                await session.rollback()
                return "skipped"
            except Exception:  # noqa: BLE001 — fail closed, retry next sweep
                await session.rollback()
                logger.warning(
                    "worker start recovery: C convergence failed run_id=%s lease_id=%s",
                    run_id,
                    lease_id,
                    exc_info=True,
                )
                return "error"

            # B locks the Run and the permit, re-verifies, then commits both
            # sides together. A confirmation or cancellation that won rolls
            # back everything, including C's writes and Outbox.
            locked = await session.get(Run, run_id, with_for_update=True, populate_existing=True)
            locked_permit = await session.get(
                RunStartPermit,
                (run_id, lease_id),
                with_for_update=True,
                populate_existing=True,
            )
            if (
                locked is None
                or locked_permit is None
                or locked.status != RUN_STATUS_RUNNING
                or _run_locator(locked) != locator
                or locked_permit.status != PERMIT_STATUS_GRANTED
                or locked_permit.confirmed_at is not None
            ):
                await session.rollback()
                return "skipped"
            reclassified = self._classify(locked_permit, self._now())
            if reclassified is None or reclassified[0] != outcome:
                await session.rollback()
                return "skipped"
            locked.status = RUN_STATUS_FAILED if outcome == "failed" else RUN_STATUS_LOST
            locked.failure_code = code
            locked.terminal_at = now
            locked_permit.status = (
                PERMIT_STATUS_FAILED if outcome == "failed" else PERMIT_STATUS_LOST
            )
            locked_permit.failure_code = code
            locked_permit.converged_at = now
            try:
                await session.flush()
                await session.commit()
            except Exception:  # noqa: BLE001 — retry next sweep
                await session.rollback()
                logger.warning(
                    "worker start recovery commit failed run_id=%s lease_id=%s",
                    run_id,
                    lease_id,
                    exc_info=True,
                )
                return "error"
            logger.info(
                "worker start recovery run_id=%s lease_id=%s outcome=%s code=%s",
                run_id,
                lease_id,
                outcome,
                code,
            )
            return outcome
