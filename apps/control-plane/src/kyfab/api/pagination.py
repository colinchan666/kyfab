"""Shared cursor-pagination helpers for API list endpoints."""

from kyfab.api.errors import AppError

DEFAULT_PAGE_LIMIT = 50
MAX_PAGE_LIMIT = 200


def cursor_offset(cursor: str | None) -> int:
    """Decode the current opaque cursor format into a zero-based offset."""

    if cursor is None:
        return 0
    try:
        offset = int(cursor)
    except ValueError as exc:
        raise AppError("validation_failed", "Invalid cursor", status_code=400) from exc
    if offset < 0:
        raise AppError("validation_failed", "Invalid cursor", status_code=400)
    return offset


def next_cursor(offset: int, limit: int, row_count: int) -> str | None:
    """Return the next cursor when one more row exists beyond ``limit``."""

    return str(offset + limit) if row_count > limit else None
