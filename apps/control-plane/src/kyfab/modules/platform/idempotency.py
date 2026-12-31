"""Database-backed idempotency for A-owned write endpoints."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, cast

from pydantic import BaseModel
from sqlalchemy import delete, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from kyfab.core.config import get_settings
from kyfab.core.errors import DomainError
from kyfab.core.ids import new_id
from kyfab.modules.platform.models import IdempotencyKey

_ACTOR_TYPE = "user"


@dataclass(frozen=True, slots=True)
class IdempotencyClaim:
    """An idempotency row claimed by this request, or an existing replay."""

    record: IdempotencyKey
    is_new: bool


def request_fingerprint(payload: BaseModel | None = None) -> str:
    """Hash the canonical JSON representation of a request payload.

    Fields omitted from the request are excluded, while explicit ``null``
    values remain in the canonical payload so they cannot collide with an
    omitted field during idempotent replay checks.
    """

    if payload is None:
        return hashlib.sha256(b"null").hexdigest()
    value = payload.model_dump(mode="json", exclude_unset=True)
    # Legacy hashes included defaults and cannot prove which fields were sent.
    encoded = "v2:" + json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def _utcnow() -> datetime:
    return datetime.now(UTC)


async def claim_idempotency(
    session: AsyncSession,
    *,
    enterprise_id: str,
    actor_id: str,
    scope: str,
    key: str,
    request_hash: str,
    actor_type: str = _ACTOR_TYPE,
    ttl_seconds: int | None = None,
) -> IdempotencyClaim:
    """Claim a key inside the current transaction, or return its stored result."""

    now = _utcnow()
    if ttl_seconds is None:
        ttl_seconds = get_settings().idempotency_ttl_seconds
    inserted = await session.scalar(
        pg_insert(IdempotencyKey)
        .values(
            id=new_id(),
            enterprise_id=enterprise_id,
            actor_type=actor_type,
            actor_id=actor_id,
            scope=scope,
            key=key,
            request_hash=request_hash,
            response_status=None,
            response_body=None,
            created_at=now,
            expires_at=now + timedelta(seconds=ttl_seconds),
        )
        .on_conflict_do_nothing(
            index_elements=["enterprise_id", "actor_type", "actor_id", "scope", "key"]
        )
        .returning(IdempotencyKey)
    )
    if inserted is not None:
        return IdempotencyClaim(record=cast(IdempotencyKey, inserted), is_new=True)

    existing = await session.scalar(
        select(IdempotencyKey).where(
            IdempotencyKey.enterprise_id == enterprise_id,
            IdempotencyKey.actor_type == actor_type,
            IdempotencyKey.actor_id == actor_id,
            IdempotencyKey.scope == scope,
            IdempotencyKey.key == key,
        )
    )
    if existing is None:
        raise DomainError(
            "idempotency_conflict",
            "Idempotency-Key is already in use",
        )
    if existing.request_hash != request_hash:
        raise DomainError(
            "idempotency_conflict",
            "Idempotency-Key was reused with a different request",
        )
    if existing.response_status is None:
        raise DomainError(
            "idempotency_conflict",
            "Idempotency request is still in progress",
        )
    return IdempotencyClaim(record=existing, is_new=False)


async def store_idempotency_result(
    session: AsyncSession,
    claim: IdempotencyClaim,
    *,
    status_code: int,
    body: dict[str, Any] | None,
) -> None:
    """Attach the response to a newly claimed idempotency record."""

    if not claim.is_new:
        return
    await session.execute(
        update(IdempotencyKey)
        .where(IdempotencyKey.id == claim.record.id)
        .values(response_status=status_code, response_body=body)
    )


async def purge_expired_idempotency_keys(
    session: AsyncSession,
    *,
    now: datetime | None = None,
) -> int:
    """Delete expired stored results; callers own the maintenance transaction."""

    cutoff = now or _utcnow()
    result = await session.execute(
        delete(IdempotencyKey).where(IdempotencyKey.expires_at <= cutoff)
    )
    return int(getattr(result, "rowcount", 0) or 0)
