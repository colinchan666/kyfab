"""Request-scoped context shared by middleware and logging."""

from contextvars import ContextVar, Token

_request_id: ContextVar[str | None] = ContextVar("kyfab_request_id", default=None)


def bind_request_id(value: str) -> Token[str | None]:
    """Bind a request ID to the current task context."""

    return _request_id.set(value)


def reset_request_id(token: Token[str | None]) -> None:
    """Restore the previous request ID."""

    _request_id.reset(token)


def current_request_id() -> str | None:
    """Return the request ID bound to the current task, if any."""

    return _request_id.get()
