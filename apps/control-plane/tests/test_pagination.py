import pytest

from kyfab.api.errors import AppError
from kyfab.api.pagination import cursor_offset, next_cursor


def test_cursor_offset_handles_empty_and_valid_offsets() -> None:
    assert cursor_offset(None) == 0
    assert cursor_offset("0") == 0
    assert cursor_offset("42") == 42


@pytest.mark.parametrize("cursor", ["not-a-number", "-1", ""])
def test_cursor_offset_rejects_invalid_values(cursor: str) -> None:
    with pytest.raises(AppError) as caught:
        cursor_offset(cursor)

    assert caught.value.code == "validation_failed"
    assert caught.value.status_code == 400


def test_next_cursor_is_only_returned_when_another_row_exists() -> None:
    assert next_cursor(0, 50, 50) is None
    assert next_cursor(0, 50, 51) == "50"
    assert next_cursor(50, 50, 51) == "100"
