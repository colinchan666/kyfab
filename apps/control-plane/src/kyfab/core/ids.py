"""Time-sortable identifier generation."""

import secrets
import time
from uuid import UUID

_VERSION_7 = 0x7
_VARIANT_RFC_4122 = 0x2
_TIMESTAMP_MASK = (1 << 48) - 1


def new_uuid7(timestamp_ms: int | None = None) -> UUID:
    """Return a UUIDv7 ordered by the supplied or current millisecond timestamp."""

    millis = timestamp_ms if timestamp_ms is not None else time.time_ns() // 1_000_000
    timestamp = millis & _TIMESTAMP_MASK
    rand_a = secrets.randbits(12)
    rand_b = secrets.randbits(62)
    value = (
        (timestamp << 80) | (_VERSION_7 << 76) | (rand_a << 64) | (_VARIANT_RFC_4122 << 62) | rand_b
    )
    return UUID(int=value)


def new_id(timestamp_ms: int | None = None) -> str:
    """Return a new UUIDv7 as an unformatted identifier string."""

    return str(new_uuid7(timestamp_ms=timestamp_ms))
