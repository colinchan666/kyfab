"""IAM-owned port for checking project-domain blocks before disabling a user.

The IAM module owns ``iam.users.status`` and the user-disable API, while active
projects, memberships, and manager bindings belong to the work/agent domains.
The IAM route therefore consumes this read-mostly transactional port; the
project-domain adapter owns the project queries and must not be replaced by
direct IAM access to work/agent tables.

Effective-user definition: a user is effective for project governance only
when ``iam.users.status == "active"``. Inactive users never count as project
administrators, even if their membership row still exists.

Adapter contract (implemented by C for project data, using B's binding port):

- Call only on an ``active -> disabled`` transition and use the caller's
  ``AsyncSession`` without committing or rolling back.
- IAM already holds the target user lock. Lock relevant project rows in ID
  order and recheck duties. Before assigning new duties (including project
  creation), call ``lock_active_project_users`` before any team/project lock.
- Return a blocker for every active project where the target user is the last
  remaining effective (``User.status == "active"``) owner/admin, and for every
  active project where the target is still the owner of the active manager
  binding. Archived projects do not block.
- Read user status fresh under the project lock (do not rely on a stale
  identity-map copy from before waiting on the lock).
- If project or manager-binding data cannot be checked because a required
  dependency/port is unavailable, raise ``DomainError("dependency_unavailable",
  ...)`` instead of returning no blockers (fail closed).
"""

from __future__ import annotations

from collections.abc import Collection, Sequence
from dataclasses import dataclass
from typing import Literal, Protocol, runtime_checkable

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from kyfab.core.errors import DomainError
from kyfab.modules.iam.models import User

OffboardingBlockerReason = Literal["last_active_project_admin", "active_manager_owner"]


@dataclass(frozen=True, slots=True)
class OffboardingBlocker:
    """One active project that prevents an IAM user from being disabled."""

    project_id: str
    reason: OffboardingBlockerReason


@runtime_checkable
class UserOffboardingGuard(Protocol):
    """Transactional project-domain guard consumed by the IAM disable route."""

    async def find_disable_blockers(
        self,
        session: AsyncSession,
        *,
        enterprise_id: str,
        user_id: str,
    ) -> Sequence[OffboardingBlocker]:
        """Return active projects that would lose required admin coverage."""
        ...


async def lock_active_project_users(
    session: AsyncSession, *, enterprise_id: str, user_ids: Collection[str]
) -> None:
    """Lock prospective duty holders before any team/project locks, until commit."""
    requested = set(user_ids)
    active = await session.scalars(
        select(User.id)
        .where(User.enterprise_id == enterprise_id, User.id.in_(requested), User.status == "active")
        .order_by(User.id)
        .with_for_update(read=True)
    )
    if set(active) != requested:
        raise DomainError("not_found", "Active enterprise user not found")


async def ensure_user_can_be_disabled(
    *,
    session: AsyncSession,
    guard: UserOffboardingGuard | None,
    enterprise_id: str,
    user_id: str,
    current_status: str,
    new_status: str,
) -> None:
    """Reject disabling an active user with remaining project duties."""

    if current_status != "active" or new_status != "disabled":
        return
    if guard is None:
        raise DomainError(
            "dependency_unavailable",
            "User offboarding guard is not configured",
        )
    blockers = list(
        await guard.find_disable_blockers(
            session,
            enterprise_id=enterprise_id,
            user_id=user_id,
        )
    )
    if blockers:
        raise DomainError(
            "state_conflict",
            "User cannot be disabled while they are the last active project admin "
            "or an active project manager owner; transfer project administration "
            "or replace the project manager first",
            details={
                "blockers": [
                    {"project_id": blocker.project_id, "reason": blocker.reason}
                    for blocker in blockers
                ]
            },
        )
