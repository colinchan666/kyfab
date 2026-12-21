import asyncio
import logging

import pytest

from kyfab.core.health import HealthService, ProbeStatus


class _Probe:
    def __init__(self, name: str = "postgresql", error: Exception | None = None) -> None:
        self.name = name
        self._error = error

    async def check(self) -> None:
        if self._error is not None:
            raise self._error


class _SlowProbe:
    name = "redis"

    async def check(self) -> None:
        await asyncio.sleep(0.1)


async def test_all_probes_ready() -> None:
    service = HealthService(
        probes=(_Probe("postgresql"), _Probe("redis")),
        timeout_seconds=0.5,
    )

    report = await service.readiness()

    assert report.is_ready is True
    assert report.status == "ready"
    assert report.checks == {
        "postgresql": ProbeStatus.OK,
        "redis": ProbeStatus.OK,
    }


async def test_failing_probe_makes_service_unavailable(caplog: pytest.LogCaptureFixture) -> None:
    service = HealthService(
        probes=(_Probe("postgresql", RuntimeError("do-not-log-this-secret")),),
        timeout_seconds=0.5,
    )

    with caplog.at_level(logging.WARNING):
        report = await service.readiness()

    assert report.is_ready is False
    assert report.status == "unavailable"
    assert report.checks["postgresql"] is ProbeStatus.ERROR
    assert "do-not-log-this-secret" not in caplog.text


async def test_timed_out_probe_makes_service_unavailable() -> None:
    service = HealthService(probes=(_SlowProbe(),), timeout_seconds=0.001)

    report = await service.readiness()

    assert report.is_ready is False
    assert report.checks["redis"] is ProbeStatus.ERROR


def test_probe_names_must_be_unique() -> None:
    with pytest.raises(ValueError, match="unique"):
        HealthService(
            probes=(_Probe("postgresql"), _Probe("postgresql")),
            timeout_seconds=0.5,
        )
