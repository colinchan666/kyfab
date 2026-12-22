"""Infrastructure clients created once per application process."""

from dataclasses import dataclass

from kyfab.core.cache import Cache, create_cache
from kyfab.core.config import Settings
from kyfab.core.database import Database, create_database
from kyfab.core.object_store import ObjectStore, create_object_store


@dataclass(slots=True)
class Infrastructure:
    """PostgreSQL, Redis, and object storage connections."""

    database: Database
    cache: Cache
    object_store: ObjectStore

    async def aclose(self) -> None:
        """Close every infrastructure client."""

        await self.object_store.aclose()
        await self.cache.aclose()
        await self.database.dispose()


def create_infrastructure(settings: Settings) -> Infrastructure:
    """Construct lazy infrastructure clients."""

    return Infrastructure(
        database=create_database(settings),
        cache=create_cache(settings),
        object_store=create_object_store(settings),
    )
