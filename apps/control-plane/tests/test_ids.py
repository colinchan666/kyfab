from uuid import RFC_4122, UUID

from kyfab.core.ids import new_id


def test_new_id_is_time_ordered_uuid7() -> None:
    first = UUID(new_id(timestamp_ms=1_700_000_000_000))
    second = UUID(new_id(timestamp_ms=1_700_000_000_001))

    assert first.version == 7
    assert first.variant == RFC_4122
    assert second.version == 7
    assert second.variant == RFC_4122
    assert (first.int >> 80) == 1_700_000_000_000
    assert (second.int >> 80) == 1_700_000_000_001
    assert str(first) < str(second)


def test_new_ids_are_unique() -> None:
    identifiers = {new_id() for _ in range(1_000)}

    assert len(identifiers) == 1_000
