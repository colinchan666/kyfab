"""A-06 runtime registration token endpoints."""

from datetime import UTC, datetime, timedelta
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, Header, Response
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from kyfab.api.dependencies import get_app_settings, get_current_principal, get_db_session
from kyfab.api.errors import AppError
from kyfab.api.idempotency import begin_idempotent_write, complete_idempotent_write
from kyfab.core.config import Settings
from kyfab.core.ids import new_id
from kyfab.modules.iam.authorization import AuthorizationService
from kyfab.modules.iam.models import RuntimeRegistrationToken
from kyfab.modules.iam.service import AuthPrincipal
from kyfab.modules.iam.service_credentials import (
    RuntimeOwnerType,
    derive_runtime_registration_token,
    registration_token_hash,
)
from kyfab.modules.iam.tokens import hash_token
from kyfab.modules.platform.idempotency import IdempotencyClaim, request_fingerprint

router = APIRouter(tags=["credentials"])

IdempotencyHeader = Annotated[str, Header(alias="Idempotency-Key", min_length=1, max_length=255)]


class RuntimeRegistrationTokenCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    owner_type: RuntimeOwnerType
    owner_id: UUID


class RuntimeRegistrationTokenResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str
    token: str
    token_type: Literal["Bearer"] = "Bearer"
    owner_type: RuntimeOwnerType
    owner_id: str
    created_at: datetime
    expires_at: datetime


def _not_found() -> AppError:
    return AppError("not_found", "Resource not found", status_code=404)


def _forbidden() -> AppError:
    return AppError("forbidden", "Permission denied", status_code=403)


def _token_response(
    record: RuntimeRegistrationToken,
    token: str,
) -> RuntimeRegistrationTokenResponse:
    return RuntimeRegistrationTokenResponse(
        id=record.id,
        token=token,
        token_type="Bearer",
        owner_type=record.owner_type,  # type: ignore[arg-type]
        owner_id=record.owner_id,
        created_at=record.created_at,
        expires_at=record.expires_at,
    )


async def _replay_registration_token(
    session: AsyncSession,
    *,
    claim: IdempotencyClaim,
    principal: AuthPrincipal,
    enterprise_id: UUID,
    idempotency_key: str,
    settings: Settings,
) -> Response:
    body = claim.record.response_body
    token_id = body.get("id") if body else None
    if not isinstance(token_id, str):
        raise AppError(
            "idempotency_conflict",
            "Idempotency response is unavailable",
            status_code=409,
        )
    record = await session.get(RuntimeRegistrationToken, token_id)
    if record is None:
        raise AppError("not_found", "Resource not found", status_code=404)
    token = derive_runtime_registration_token(
        settings,
        enterprise_id=str(enterprise_id),
        actor_id=principal.user_id,
        idempotency_key=idempotency_key,
    )
    if record.token_hash != registration_token_hash(token):
        raise AppError(
            "idempotency_conflict",
            "Idempotency response is unavailable",
            status_code=409,
        )
    return JSONResponse(
        status_code=201,
        content=_token_response(record, token).model_dump(mode="json"),
    )


@router.post(
    "/enterprises/{enterprise_id}/runtime-registration-tokens",
    operation_id="createRuntimeRegistrationToken",
    status_code=201,
    response_model=RuntimeRegistrationTokenResponse,
)
async def create_runtime_registration_token(
    enterprise_id: UUID,
    payload: RuntimeRegistrationTokenCreateRequest,
    idempotency_key: IdempotencyHeader,
    principal: Annotated[AuthPrincipal, Depends(get_current_principal)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
    settings: Annotated[Settings, Depends(get_app_settings)],
) -> Response:
    """Issue a short-lived single-use token for an Agent Node registration."""

    if str(enterprise_id) != principal.enterprise_id:
        raise _not_found()
    await AuthorizationService(session).require_runtime_registration_owner(
        principal,
        owner_type=payload.owner_type,
        owner_id=str(payload.owner_id),
    )

    claim = await begin_idempotent_write(
        session,
        enterprise_id=principal.enterprise_id,
        actor_id=principal.user_id,
        scope=f"enterprise.runtime-registration-tokens.create:{enterprise_id}",
        key=idempotency_key,
        request_hash=request_fingerprint(payload),
        replay=lambda replay_claim: _replay_registration_token(
            session,
            claim=replay_claim,
            principal=principal,
            enterprise_id=enterprise_id,
            idempotency_key=idempotency_key,
            settings=settings,
        ),
    )
    if isinstance(claim, Response):
        return claim

    now = datetime.now(UTC)
    token = derive_runtime_registration_token(
        settings,
        enterprise_id=str(enterprise_id),
        actor_id=principal.user_id,
        idempotency_key=idempotency_key,
    )
    record = RuntimeRegistrationToken(
        id=new_id(),
        enterprise_id=str(enterprise_id),
        owner_type=payload.owner_type,
        owner_id=str(payload.owner_id),
        token_hash=registration_token_hash(token),
        created_by_user_id=principal.user_id,
        created_at=now,
        expires_at=now + timedelta(seconds=settings.runtime_registration_token_ttl_seconds),
    )
    existing = await session.scalar(
        select(RuntimeRegistrationToken.id).where(
            RuntimeRegistrationToken.token_hash == hash_token(token)
        )
    )
    if existing is not None:
        raise AppError(
            "idempotency_conflict",
            "Idempotency-Key was already used for a registration token",
            status_code=409,
        )
    session.add(record)
    await session.flush()
    response = _token_response(record, token)
    # Never persist the token secret.  The idempotency row keeps only metadata;
    # replay derives the same deterministic token from the key and pepper.
    stored_body = response.model_dump(mode="json")
    stored_body["token"] = ""
    return await complete_idempotent_write(
        claim,
        status_code=201,
        body=stored_body,
        response_body=response.model_dump(mode="json"),
    )
