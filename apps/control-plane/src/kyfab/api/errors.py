"""Machine-readable API error contract."""

import logging
from typing import Any

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field
from starlette.exceptions import HTTPException as StarletteHTTPException

from kyfab.core.errors import DomainError
from kyfab.core.ids import new_id

logger = logging.getLogger(__name__)


class ErrorDetail(BaseModel):
    """Error object inside the public error envelope."""

    code: str
    message: str
    details: dict[str, Any] = Field(default_factory=dict)
    request_id: str


class ErrorEnvelope(BaseModel):
    """Envelope used by every JSON API error."""

    error: ErrorDetail


DOMAIN_ERROR_STATUS_CODES: dict[str, int] = {
    "validation_failed": 400,
    "invalid_login_state": 400,
    "invalid_login_ticket": 400,
    "unauthenticated": 401,
    "oidc_token_invalid": 401,
    "forbidden": 403,
    "account_unavailable": 403,
    "account_not_provisioned": 403,
    "account_disabled": 403,
    "enterprise_disabled": 403,
    "not_found": 404,
    "enterprise_not_found": 404,
    "idempotency_conflict": 409,
    "state_conflict": 409,
    "quota_exceeded": 409,
    "rate_limited": 429,
    "oidc_configuration_invalid": 500,
    "oidc_not_configured": 503,
    "oidc_unavailable": 503,
    "dependency_unavailable": 503,
}


class AppError(Exception):
    """Base exception for expected, user-visible application errors."""

    def __init__(
        self,
        code: str,
        message: str,
        *,
        status_code: int = 400,
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status_code = status_code
        self.details = details or {}


def request_id_for(request: Request) -> str:
    """Return the request ID, generating one only if middleware did not run."""

    request_id = getattr(request.state, "request_id", None)
    if isinstance(request_id, str) and request_id:
        return request_id
    request_id = new_id()
    request.state.request_id = request_id
    return request_id


def error_response(
    *,
    request: Request,
    status_code: int,
    code: str,
    message: str,
    details: dict[str, Any] | None = None,
) -> JSONResponse:
    """Build the standard error response."""

    envelope = ErrorEnvelope(
        error=ErrorDetail(
            code=code,
            message=message,
            details=details or {},
            request_id=request_id_for(request),
        )
    )
    request_id = envelope.error.request_id
    response = JSONResponse(status_code=status_code, content=envelope.model_dump(mode="json"))
    # Exception handlers run above request_id_middleware for unhandled errors,
    # so do not rely on the middleware to attach this header.
    response.headers["X-Request-ID"] = request_id
    return response


def register_exception_handlers(app: FastAPI) -> None:
    """Register the control plane's public error mappings."""

    @app.exception_handler(DomainError)
    async def handle_domain_error(request: Request, exc: DomainError) -> JSONResponse:
        status_code = DOMAIN_ERROR_STATUS_CODES.get(exc.code)
        if status_code is None:
            logger.error(
                "unmapped domain error path=%s code=%s request_id=%s",
                request.url.path,
                exc.code,
                request_id_for(request),
            )
            status_code = 500
        return error_response(
            request=request,
            status_code=status_code,
            code=exc.code,
            message=exc.message,
            details=exc.details,
        )

    @app.exception_handler(AppError)
    async def handle_app_error(request: Request, exc: AppError) -> JSONResponse:
        return error_response(
            request=request,
            status_code=exc.status_code,
            code=exc.code,
            message=exc.message,
            details=exc.details,
        )

    @app.exception_handler(RequestValidationError)
    async def handle_validation_error(
        request: Request,
        exc: RequestValidationError,
    ) -> JSONResponse:
        # Do not echo request inputs: validation errors can contain tokens or
        # other sensitive values supplied by the caller.
        errors = [
            {
                "loc": error.get("loc", []),
                "type": error.get("type", "validation_error"),
                "msg": error.get("msg", "invalid value"),
            }
            for error in exc.errors()
        ]
        return error_response(
            request=request,
            status_code=400,
            code="validation_failed",
            message="Request validation failed",
            details={"errors": errors},
        )

    @app.exception_handler(StarletteHTTPException)
    async def handle_http_error(
        request: Request,
        exc: StarletteHTTPException,
    ) -> JSONResponse:
        if exc.status_code == 404:
            return error_response(
                request=request,
                status_code=404,
                code="not_found",
                message="Resource not found",
            )
        if exc.status_code == 405:
            return error_response(
                request=request,
                status_code=405,
                code="method_not_allowed",
                message="Method not allowed",
            )
        if exc.status_code < 500:
            return error_response(
                request=request,
                status_code=exc.status_code,
                code="http_error",
                message=str(exc.detail),
            )
        return error_response(
            request=request,
            status_code=500,
            code="internal_error",
            message="Internal server error",
        )

    @app.exception_handler(Exception)
    async def handle_unexpected_error(request: Request, exc: Exception) -> JSONResponse:
        logger.error(
            "unhandled API exception path=%s request_id=%s",
            request.url.path,
            request_id_for(request),
            exc_info=(type(exc), exc, exc.__traceback__),
        )
        return error_response(
            request=request,
            status_code=500,
            code="internal_error",
            message="Internal server error",
        )
