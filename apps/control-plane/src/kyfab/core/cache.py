"""Redis cache client used by the control plane."""

from dataclasses import dataclass

from redis.asyncio import Redis

from kyfab.core.config import Settings


@dataclass(slots=True)
class Cache:
    """Async Redis wrapper for health checks and future queue/cache use."""

    client: Redis

    async def ping(self) -> None:
        """Raise if Redis does not answer a PING."""

        if not await self.client.ping():
            raise RuntimeError("Redis ping returned false")

    async def consume_rate_limit(
        self,
        key: str,
        *,
        limit: int,
        window_seconds: int,
    ) -> bool:
        """Count an attempt in a fixed Redis window and return whether it is allowed."""

        async with self.client.pipeline(transaction=True) as pipe:
            pipe.incr(key)
            pipe.expire(key, window_seconds, nx=True)
            count, _ = await pipe.execute()
        return int(count) <= limit

    async def aclose(self) -> None:
        """Close the Redis connection pool."""

        await self.client.aclose()


def create_cache(settings: Settings) -> Cache:
    """Create a lazy Redis client."""

    return Cache(client=Redis.from_url(settings.redis_url, decode_responses=True))
