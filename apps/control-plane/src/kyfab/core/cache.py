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

    async def aclose(self) -> None:
        """Close the Redis connection pool."""

        await self.client.aclose()


def create_cache(settings: Settings) -> Cache:
    """Create a lazy Redis client."""

    return Cache(client=Redis.from_url(settings.redis_url, decode_responses=True))
