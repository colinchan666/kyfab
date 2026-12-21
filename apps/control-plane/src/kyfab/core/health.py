"""Readiness probing shared by the API and operational tooling."""

import asyncio
import logging
from collections.abc import Sequence
from dataclasses import dataclass
from enum import StrEnum
from typing import Literal, Protocol

from kyfab.core.cache import Cache
from kyfab.core.database import Database
from kyfab.core.infrastructure import Infrastructure
from kyfab.core.object_store import ObjectStore

logger = logging.getLogger(__name__)


class ProbeStatus(StrEnum):
    """Status of one infrastructure dependency."""

    OK = "ok"
    ERROR = "error"


class Probe(Protocol):
    """An asynchronous readiness probe."""

    name: str

    async def check(self) -> None:
        """Raise when the dependency is unavailable."""


@dataclass(frozen=True, slots=True)
class ReadinessReport:
    """Aggregate readiness result."""

    status: Literal["ready", "unavailable"]
    checks: dict[str, ProbeStatus]

    @property
    def is_ready(self) -> bool:
        return self.status == "ready"


class HealthService:
    """Run readiness probes concurrently and report a sanitized result."""

    def __init__(self, probes: Sequence[Probe], timeout_seconds: float) -> None:
        names = [probe.name for probe in probes]
        if len(names) != len(set(names)):
            raise ValueError("readiness probe names must be unique")
        self._probes = tuple(probes)
        self._timeout_seconds = timeout_seconds

    async def readiness(self) -> ReadinessReport:
        """Run all probes and return ready only when every probe succeeds."""

        statuses = await asyncio.gather(*(self._run_probe(probe) for probe in self._probes))
        checks = {probe.name: status for probe, status in zip(self._probes, statuses, strict=True)}
        ready = all(status is ProbeStatus.OK for status in statuses)
        return ReadinessReport(
            status="ready" if ready else "unavailable",
            checks=checks,
        )

    async def _run_probe(self, probe: Probe) -> ProbeStatus:
        try:
            async with asyncio.timeout(self._timeout_seconds):
                await probe.check()
        except TimeoutError:
            logger.warning("readiness probe timed out probe=%s", probe.name)
            return ProbeStatus.ERROR
        except Exception as exc:
            logger.warning(
                "readiness probe failed probe=%s error=%s",
                probe.name,
                type(exc).__name__,
            )
            return ProbeStatus.ERROR
        return ProbeStatus.OK


class DatabaseProbe:
    """Check PostgreSQL with a simple query."""

    name = "postgresql"

    def __init__(self, database: Database) -> None:
        self._database = database

    async def check(self) -> None:
        await self._database.ping()


class CacheProbe:
    """Check Redis with PING."""

    name = "redis"

    def __init__(self, cache: Cache) -> None:
        self._cache = cache

    async def check(self) -> None:
        await self._cache.ping()


class ObjectStoreProbe:
    """Check the configured S3 bucket."""

    name = "object_store"

    def __init__(self, object_store: ObjectStore) -> None:
        self._object_store = object_store

    async def check(self) -> None:
        await self._object_store.check()


def build_health_service(infrastructure: Infrastructure, timeout_seconds: float) -> HealthService:
    """Create the process-wide readiness service."""

    return HealthService(
        probes=(
            DatabaseProbe(infrastructure.database),
            CacheProbe(infrastructure.cache),
            ObjectStoreProbe(infrastructure.object_store),
        ),
        timeout_seconds=timeout_seconds,
    )
