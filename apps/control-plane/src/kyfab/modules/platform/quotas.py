"""A-07 quota policy defaults and effective-limit primitives."""

from collections.abc import Collection
from dataclasses import dataclass
from datetime import datetime
from typing import Literal, cast

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from kyfab.core.errors import DomainError
from kyfab.core.ids import new_id
from kyfab.modules.platform.models import QuotaPolicy

QuotaScopeType = Literal["enterprise", "team", "user"]

# Values from Phase 1 plan 9.5.  The final two are the A-07 implementation
# defaults for the run-concurrency and message-rate controls whose numeric
# defaults were not fixed by the plan; product can change them through policy.
QUOTA_DEFAULTS: dict[str, int] = {
    "user.active_agents": 10,
    "project.worker_agents": 20,
    "project.member_worker_agents": 3,
    "project.active_managers": 1,
    "agent.active_projects": 10,
    "agent.concurrent_runs": 2,
    "project.concurrent_runs": 20,
    "project.message_rate_per_minute": 120,
}
KNOWN_QUOTA_KEYS = frozenset(QUOTA_DEFAULTS)


@dataclass(frozen=True, slots=True)
class EffectiveQuota:
    """The effective limit plus the explicit policy that produced it."""

    key: str
    limit: int
    default_limit: int
    source: QuotaPolicy | None


def validate_quota_key(key: str) -> None:
    """Reject a key outside the published quota catalog."""

    if key not in QUOTA_DEFAULTS:
        raise DomainError("validation_failed", "Unknown quota policy key")


async def resolve_effective_quota(
    session: AsyncSession,
    *,
    enterprise_id: str,
    key: str,
    team_ids: Collection[str] = (),
    user_id: str | None = None,
) -> EffectiveQuota:
    """Return the minimum applicable explicit policy, or the default.

    The caller supplies the team ids and user id that apply to the operation's
    current context.  A missing explicit policy falls back to the documented
    default; when policies exist, the narrowest applicable value cannot raise
    a broader one because the minimum is selected.
    """

    validate_quota_key(key)
    rows = list(
        await session.scalars(
            select(QuotaPolicy).where(
                QuotaPolicy.enterprise_id == enterprise_id,
                QuotaPolicy.key == key,
            )
        )
    )
    applicable = [
        policy
        for policy in rows
        if (policy.scope_type == "enterprise" and policy.scope_id == enterprise_id)
        or (policy.scope_type == "team" and policy.scope_id in team_ids)
        or (policy.scope_type == "user" and user_id is not None and policy.scope_id == user_id)
    ]
    default_limit = QUOTA_DEFAULTS[key]
    if not applicable:
        return EffectiveQuota(
            key=key,
            limit=default_limit,
            default_limit=default_limit,
            source=None,
        )
    source = min(applicable, key=lambda policy: (policy.value, policy.id))
    return EffectiveQuota(
        key=key,
        limit=source.value,
        default_limit=default_limit,
        source=source,
    )


def quota_exceeded_error(
    *,
    key: str,
    limit: int,
    current: int,
    scope_type: QuotaScopeType | None = None,
    scope_id: str | None = None,
) -> DomainError:
    """Build the standard ``quota_exceeded`` error for a quota hook."""

    details: dict[str, object] = {"key": key, "limit": limit, "current": current}
    if scope_type is not None:
        details["scope_type"] = scope_type
    if scope_id is not None:
        details["scope_id"] = scope_id
    return DomainError(
        "quota_exceeded",
        "Quota exceeded",
        details=details,
    )


def enforce_quota(effective: EffectiveQuota, *, current: int) -> None:
    """Raise ``quota_exceeded`` when the candidate would exceed the limit.

    B/C must call this inside the same transaction as the write and after
    locking/serializing the count it represents.  A current value at or above
    the limit means the next allocation is denied.
    """

    if current >= effective.limit:
        source = effective.source
        raise quota_exceeded_error(
            key=effective.key,
            limit=effective.limit,
            current=current,
            scope_type=cast(QuotaScopeType | None, source.scope_type if source else None),
            scope_id=source.scope_id if source else None,
        )


@dataclass(frozen=True, slots=True)
class QuotaPolicyUpsertResult:
    policy: QuotaPolicy
    previous_value: int | None


async def upsert_quota_policy(
    session: AsyncSession,
    *,
    enterprise_id: str,
    scope_type: QuotaScopeType,
    scope_id: str,
    key: str,
    value: int,
    updated_by_user_id: str,
    now: datetime,
) -> QuotaPolicyUpsertResult:
    """Atomically create or replace one policy at a stable scope/key."""

    previous_value = await session.scalar(
        select(QuotaPolicy.value).where(
            QuotaPolicy.enterprise_id == enterprise_id,
            QuotaPolicy.scope_type == scope_type,
            QuotaPolicy.scope_id == scope_id,
            QuotaPolicy.key == key,
        )
    )
    policy_id = await session.scalar(
        pg_insert(QuotaPolicy)
        .values(
            id=new_id(),
            enterprise_id=enterprise_id,
            scope_type=scope_type,
            scope_id=scope_id,
            key=key,
            value=value,
            updated_by_user_id=updated_by_user_id,
            updated_at=now,
        )
        .on_conflict_do_update(
            index_elements=["enterprise_id", "scope_type", "scope_id", "key"],
            set_={
                "value": value,
                "updated_by_user_id": updated_by_user_id,
                "updated_at": now,
            },
        )
        .returning(QuotaPolicy.id)
    )
    policy = await session.scalar(
        select(QuotaPolicy)
        .where(QuotaPolicy.id == policy_id)
        .execution_options(populate_existing=True)
    )
    if policy is None:
        raise RuntimeError("quota policy upsert did not return a row")
    return QuotaPolicyUpsertResult(policy=policy, previous_value=previous_value)
