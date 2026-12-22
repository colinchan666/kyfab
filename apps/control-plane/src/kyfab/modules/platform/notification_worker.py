"""A-09 outbox-driven notification projection worker skeleton.

The worker consumes a named checkpoint over the append-only outbox.  It does not
use the dispatcher's global ``published_at`` marker, so notification projection
cannot hide an event from other outbox consumers.
"""

from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from kyfab.core.config import get_settings
from kyfab.modules.platform.models import OutboxCheckpoint, OutboxEvent
from kyfab.modules.platform.notifications import (
    NotificationPayload,
    NotificationType,
    append_notification_once,
)

DEFAULT_NOTIFICATION_CONSUMER = "notifications"


@dataclass(frozen=True, slots=True)
class NotificationIntent:
    """One user notification produced from one outbox event."""

    user_id: str
    notification_type: NotificationType
    payload: NotificationPayload
    dedupe_key: str


NotificationEventHandler = Callable[[OutboxEvent], Awaitable[Sequence[NotificationIntent]]]


class NotificationWorker:
    """Route selected outbox events into idempotent user notifications."""

    def __init__(self, consumer_name: str = DEFAULT_NOTIFICATION_CONSUMER) -> None:
        if not consumer_name or len(consumer_name) > 100:
            raise ValueError("consumer_name must contain 1-100 characters")
        self._consumer_name = consumer_name
        self._handlers: dict[str, NotificationEventHandler] = {}

    @property
    def consumer_name(self) -> str:
        return self._consumer_name

    def register_handler(
        self,
        event_type: str,
        handler: NotificationEventHandler,
    ) -> None:
        """Register the projection for one published event type."""

        if not event_type:
            raise ValueError("event_type must not be empty")
        if event_type in self._handlers:
            raise ValueError(f"handler already registered for {event_type}")
        self._handlers[event_type] = handler

    async def project_event(self, event: OutboxEvent) -> list[NotificationIntent]:
        """Return notification intents for the event type, if a handler exists."""

        handler = self._handlers.get(event.type)
        if handler is None:
            return []
        return list(await handler(event))

    async def run_once(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        *,
        limit: int | None = None,
    ) -> int:
        """Consume one checkpointed batch and return the event count processed.

        A successful batch commits both notification rows and the checkpoint in
        the same transaction.  A failure rolls back both, so the batch is
        retried on the next run.  Notification dedupe keys make the retries
        safe.  No schedule/loop is started here; deployment decides the cadence.
        """

        if limit is None:
            limit = get_settings().notification_worker_batch_size
        if limit <= 0:
            return 0
        async with session_factory() as session, session.begin():
            now = datetime.now(UTC)
            await session.execute(
                pg_insert(OutboxCheckpoint)
                .values(
                    name=self._consumer_name,
                    last_event_id=None,
                    updated_at=now,
                )
                .on_conflict_do_nothing(index_elements=["name"])
            )
            checkpoint = await session.scalar(
                select(OutboxCheckpoint)
                .where(OutboxCheckpoint.name == self._consumer_name)
                .with_for_update()
            )
            if checkpoint is None:
                raise RuntimeError("notification consumer checkpoint unavailable")

            query = select(OutboxEvent).order_by(OutboxEvent.id).limit(limit)
            if checkpoint.last_event_id is not None:
                query = query.where(OutboxEvent.id > checkpoint.last_event_id)
            events = list(await session.scalars(query))
            if not events:
                return 0

            for event in events:
                for intent in await self.project_event(event):
                    await append_notification_once(
                        session,
                        enterprise_id=event.enterprise_id,
                        user_id=intent.user_id,
                        notification_type=intent.notification_type,
                        payload=intent.payload,
                        dedupe_key=intent.dedupe_key,
                        source_event_id=event.id,
                        created_at=event.occurred_at,
                    )
            checkpoint.last_event_id = events[-1].id
            checkpoint.updated_at = datetime.now(UTC)
            return len(events)
