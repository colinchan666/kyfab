"""Errors raised by application/domain services, independent of HTTP."""

from typing import Any


class DomainError(Exception):
    """A stable, caller-visible domain failure before HTTP mapping."""

    def __init__(
        self,
        code: str,
        message: str,
        *,
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.details = details or {}
