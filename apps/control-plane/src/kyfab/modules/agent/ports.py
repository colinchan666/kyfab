"""Process-local ports between the B-owned gateway and C-owned work (H-01).

These are in-process Python protocols, not HTTP APIs. B never reads or
writes the ``work`` tables directly: C supplies a ``WorkerAuthorizationPort``
implementation, wired at app assembly, and B supplies the
``UnstartedRunPort`` implementation (``UnstartedRunAdapter``) that C calls
from its expiry/revoke transaction.

Error contract (shared by both directions):

- a business refusal is ``DomainError("state_conflict", ...)`` or
  ``AppError("state_conflict", ..., status_code=409)``;
- a missing dependency is ``AppError("dependency_unavailable", ...,
  status_code=503)`` and must never default to allow.

Timestamps crossing the port are timezone-aware UTC ``datetime`` values.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Protocol

from sqlalchemy.ext.asyncio import AsyncSession


@dataclass(frozen=True, slots=True)
class AuthorizationSnapshot:
    """Read-only authorization facts returned by the startability check.

    A snapshot is not a cross-transaction pass: ``run_started`` re-verifies
    and consumes inside the caller's start transaction.
    """

    authorization_id: str
    acceptance_id: str
    expires_at: datetime


class WorkerAuthorizationPort(Protocol):
    """C-owned authorization checks consumed by the B gateway."""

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
        """Lock Task -> Authorization, re-read, and verify startability.

        Verifies the current acceptance, task, authorization, enterprise,
        project and the pinned agent version. Locking only: must not
        consume. Raises ``state_conflict`` when not startable.
        """
        ...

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
        """Re-verify and consume the authorization at worker run start.

        The caller already holds the Task and Authorization locks. C checks
        both the authorization deadline and ``lease_expires_at`` against one
        control-plane UTC instant, writes Task/Authorization/Task Outbox,
        and returns the ``consumed_at`` it persisted. Raises
        ``state_conflict`` on refusal without mutating anything.
        """
        ...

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
        """H-01 rev 2 / C3: converge a *consumed* run that never started.

        C locks Task -> Authorization, verifies the current cycle is
        ``in_progress`` with the authorization ``consumed``, stages the task
        failure (open / acceptance superseded / assignee cleared / one
        ``task.execution_failed`` outbox event; authorization stays
        consumed). B then locks the Run and re-verifies before committing
        both sides together; on any mismatch the caller rolls everything
        back. Raises ``state_conflict`` when the cycle moved on.
        """
        ...


class UnstartedRunPort(Protocol):
    """B-owned cancellation adapter called by C inside its transaction."""

    async def cancel_unstarted_runs(
        self,
        session: AsyncSession,
        *,
        enterprise_id: str,
        project_id: str,
        task_id: str,
        authorization_id: str,
    ) -> int:
        """Cancel matching unstarted worker Runs (queued/leased) and return
        how many were cancelled this call (0 when none match)."""
        ...
