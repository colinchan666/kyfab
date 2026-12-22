"""HTTP responses for stored idempotent results."""

from fastapi import Response, status
from fastapi.responses import JSONResponse

from kyfab.api.errors import AppError
from kyfab.modules.platform.idempotency import IdempotencyClaim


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
