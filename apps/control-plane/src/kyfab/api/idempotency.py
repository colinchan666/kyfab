"""HTTP orchestration for stored idempotent write results."""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from fastapi import Response, status
from fastapi.responses import JSONResponse
from sqlalchemy.ext.asyncio import AsyncSession

from kyfab.api.errors import AppError
from kyfab.modules.platform.idempotency import (
    IdempotencyClaim,
    claim_idempotency,
    store_idempotency_result,
)

IdempotencyReplay = Callable[[IdempotencyClaim], Awaitable[Response]]


@dataclass(frozen=True, slots=True)
class IdempotentWrite:
    """A new idempotency claim and the session that must commit its result."""

    session: AsyncSession
    claim: IdempotencyClaim


async def begin_idempotent_write(
    session: AsyncSession,
    *,
    enterprise_id: str,
    actor_id: str,
    scope: str,
    key: str,
    request_hash: str,
    replay: IdempotencyReplay | None = None,
) -> IdempotentWrite | Response:
    """Claim a write, or return its stored replay response.

    Normal endpoints use the default stored-response replay.  Endpoints with a
    secret that must not be persisted pass a custom replay callback which can
    reconstruct the same response from metadata without storing the secret.
    """

    claim = await claim_idempotency(
        session,
        enterprise_id=enterprise_id,
        actor_id=actor_id,
        scope=scope,
        key=key,
        request_hash=request_hash,
    )
    if claim.is_new:
        return IdempotentWrite(session=session, claim=claim)
    if replay is not None:
        return await replay(claim)
    return replay_idempotent_response(claim)


async def complete_idempotent_write(
    write: IdempotentWrite,
    *,
    status_code: int,
    body: dict[str, Any] | None,
    response_body: dict[str, Any] | None = None,
) -> Response:
    """Store the result, commit caller changes, and return the HTTP response."""

    await store_idempotency_result(write.session, write.claim, status_code=status_code, body=body)
    await write.session.commit()
    content = response_body if response_body is not None else body
    if content is None:
        return Response(status_code=status_code)
    return JSONResponse(status_code=status_code, content=content)


def replay_idempotent_response(claim: IdempotencyClaim) -> Response:
    """Convert a stored idempotent result back into the original response."""

    if claim.record.response_status is None:
        raise AppError(
            "idempotency_conflict",
            "Idempotency request is still in progress",
            status_code=409,
        )
    if claim.record.response_status == status.HTTP_204_NO_CONTENT:
        return Response(status_code=status.HTTP_204_NO_CONTENT)
    if claim.record.response_body is None:
        raise AppError(
            "idempotency_conflict",
            "Idempotency response is unavailable",
            status_code=409,
        )
    return JSONResponse(
        status_code=claim.record.response_status,
        content=claim.record.response_body,
    )
