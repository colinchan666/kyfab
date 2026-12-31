import asyncio
import hashlib
import os
import uuid
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import delete, func, select
from sqlalchemy.exc import DBAPIError, IntegrityError

from kyfab.api.routes.iam import EnterpriseUpdateRequest
from kyfab.core.config import Settings
from kyfab.core.database import create_database
from kyfab.core.errors import DomainError
from kyfab.core.ids import new_id
from kyfab.modules.iam.models import Enterprise
from kyfab.modules.platform.envelope import build_domain_envelope
from kyfab.modules.platform.idempotency import (
    claim_idempotency,
    purge_expired_idempotency_keys,
    request_fingerprint,
    store_idempotency_result,
)
from kyfab.modules.platform.models import IdempotencyKey, OutboxEvent
from kyfab.modules.platform.outbox import (
    append_outbox_event,
    claim_pending_outbox_events,
    mark_outbox_published,
    purge_published_outbox_events,
)

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(
        os.getenv("KYFAB_RUN_INTEGRATION") != "1",
        reason="requires the local development services",
    ),
]


async def test_legacy_success_cannot_replay_with_a_v2_request() -> None:
    database = create_database(Settings(environment="test", _env_file=None))
    enterprise_id = new_id()
    key = dict(enterprise_id=enterprise_id, actor_id=new_id(), scope="legacy.patch", key=new_id())
    try:
        async with database.session_factory() as session:
            session.add(Enterprise(id=enterprise_id, name="Legacy", slug=f"legacy-{enterprise_id}"))
            await session.flush()
            legacy_hash = hashlib.sha256(b'{"name":"X","settings":null}').hexdigest()
            claim = await claim_idempotency(session, **key, request_hash=legacy_hash)
            await store_idempotency_result(session, claim, status_code=200, body={"name": "X"})
            assert not (await claim_idempotency(session, **key, request_hash=legacy_hash)).is_new
            for payload in (
                EnterpriseUpdateRequest(name="X"),
                EnterpriseUpdateRequest(name="X", settings=None),
            ):
                with pytest.raises(DomainError) as conflict:
                    await claim_idempotency(
                        session, **key, request_hash=request_fingerprint(payload)
                    )
                assert conflict.value.code == "idempotency_conflict"
    finally:
        await database.dispose()


def test_outbox_is_transactional_and_retention_helpers_work() -> None:
    settings = Settings(environment="test", _env_file=None)

    async def run() -> None:
        database = create_database(settings)
        enterprise_id = new_id()
        suffix = uuid.uuid4().hex[:10]
        try:
            async with database.session_factory() as session:
                session.add(
                    Enterprise(
                        id=enterprise_id,
                        name=f"Platform {suffix}",
                        slug=f"platform-{suffix}",
                        status="active",
                        settings={},
                    )
                )
                await session.commit()
                try:
                    append_outbox_event(
                        session,
                        enterprise_id=enterprise_id,
                        aggregate_type="task",
                        aggregate_id="rolled-back-task",
                        event_type="task.created",
                        payload={"task_id": "rolled-back-task"},
                    )
                    await session.rollback()
                    rolled_back_count = await session.scalar(
                        select(func.count())
                        .select_from(OutboxEvent)
                        .where(OutboxEvent.enterprise_id == enterprise_id)
                    )
                    assert rolled_back_count == 0

                    event = append_outbox_event(
                        session,
                        enterprise_id=enterprise_id,
                        aggregate_type="task",
                        aggregate_id="task-1",
                        event_type="task.created",
                        payload={"task_id": "task-1"},
                        actor_type="user",
                        actor_id="user-1",
                    )
                    with pytest.raises(ValueError, match="must be flushed"):
                        build_domain_envelope(event)
                    await session.flush()
                    envelope = build_domain_envelope(event)
                    assert envelope["event_id"] == event.id
                    assert envelope["actor"] == {"type": "user", "id": "user-1"}
                    await session.commit()
                    event_id = event.id
                    async with database.session_factory() as read_session:
                        stored = await read_session.get(OutboxEvent, event_id)
                        assert stored is not None
                        assert stored is not event
                        assert stored.type == "task.created"
                        assert stored.actor_type == "user"
                        assert stored.actor_id == "user-1"
                        assert stored.published_at is None
                    stored = await session.get(OutboxEvent, event_id)
                    assert stored is not None

                    pending = await claim_pending_outbox_events(session, limit=100)
                    assert any(item.id == event_id for item in pending)
                    mark_outbox_published(
                        stored,
                        published_at=datetime.now(UTC) - timedelta(days=31),
                    )
                    await session.commit()
                    remaining = await session.get(OutboxEvent, event_id)
                    assert remaining is not None
                    assert remaining.published_at is not None

                    purged = await purge_published_outbox_events(
                        session, before=datetime.now(UTC) - timedelta(days=30)
                    )
                    await session.commit()
                    assert purged >= 1
                    assert await session.get(OutboxEvent, event_id) is None

                    claim = await claim_idempotency(
                        session,
                        enterprise_id=enterprise_id,
                        actor_type="agent",
                        actor_id="agent-1",
                        scope="platform.test",
                        key=f"idempotency-{suffix}",
                        request_hash="0" * 64,
                        ttl_seconds=-1,
                    )
                    await session.commit()
                    key = await session.get(IdempotencyKey, claim.record.id)
                    assert key is not None
                    assert key.actor_type == "agent"

                    expired = await purge_expired_idempotency_keys(
                        session, now=datetime.now(UTC) + timedelta(seconds=1)
                    )
                    await session.commit()
                    assert expired >= 1
                    assert await session.get(IdempotencyKey, claim.record.id) is None
                finally:
                    await session.rollback()
                    await session.execute(delete(Enterprise).where(Enterprise.id == enterprise_id))
                    await session.commit()
        finally:
            await database.dispose()

    asyncio.run(run())


@pytest.mark.parametrize(
    ("actor_type", "actor_id", "valid"),
    [
        (None, None, True),
        ("user", "user-1", True),
        ("agent", "agent-1", True),
        ("system", "control-plane", True),
        ("user", "a" * 200, True),
        ("user", None, False),
        (None, "user-1", False),
        ("bot", "bot-1", False),
        ("user", "", False),
        ("user", "a" * 201, False),
    ],
)
def test_outbox_actor_database_constraints(
    actor_type: str | None, actor_id: str | None, valid: bool
) -> None:
    settings = Settings(environment="test", _env_file=None)

    async def run() -> None:
        database = create_database(settings)
        enterprise_id = new_id()
        suffix = uuid.uuid4().hex[:10]
        try:
            async with database.session_factory() as session:
                session.add(
                    Enterprise(
                        id=enterprise_id,
                        name=f"Outbox actor {suffix}",
                        slug=f"outbox-actor-{suffix}",
                        status="active",
                        settings={},
                    )
                )
                await session.commit()
                try:
                    event = OutboxEvent(
                        enterprise_id=enterprise_id,
                        aggregate_type="task",
                        aggregate_id="task-1",
                        type="task.created",
                        payload={},
                        actor_type=actor_type,
                        actor_id=actor_id,
                    )
                    session.add(event)
                    if valid:
                        await session.commit()
                        async with database.session_factory() as read_session:
                            stored = await read_session.get(OutboxEvent, event.id)
                            assert stored is not None
                            assert stored is not event
                            assert stored.actor_type == actor_type
                            assert stored.actor_id == actor_id
                            envelope = build_domain_envelope(stored)
                            assert envelope["actor"] == (
                                {"type": actor_type, "id": actor_id}
                                if actor_type is not None
                                else {"type": "system", "id": "legacy"}
                            )
                    else:
                        too_long = actor_id is not None and len(actor_id) > 200
                        expected_error = DBAPIError if too_long else IntegrityError
                        message = (
                            "value too long for type character varying"
                            if too_long
                            else "ck_platform_outbox_events_actor_pair"
                        )
                        with pytest.raises(expected_error, match=message):
                            await session.flush()
                        await session.rollback()
                        count = await session.scalar(
                            select(func.count())
                            .select_from(OutboxEvent)
                            .where(OutboxEvent.enterprise_id == enterprise_id)
                        )
                        assert count == 0
                finally:
                    await session.rollback()
                    await session.execute(delete(Enterprise).where(Enterprise.id == enterprise_id))
                    await session.commit()
        finally:
            await database.dispose()

    asyncio.run(run())
