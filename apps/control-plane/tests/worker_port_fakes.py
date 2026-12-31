"""Shared test doubles for H-01 worker ports (same signatures as B's fakes)."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field


@dataclass
class FakeUnstartedRunPort:
    result: int = 0
    error: Exception | None = None
    entered: asyncio.Event | None = None
    release: asyncio.Event | None = None
    calls: list[dict[str, str]] = field(default_factory=list)

    async def cancel_unstarted_runs(
        self,
        session: object,
        *,
        enterprise_id: str,
        project_id: str,
        task_id: str,
        authorization_id: str,
    ) -> int:
        self.calls.append(
            {
                "enterprise_id": enterprise_id,
                "project_id": project_id,
                "task_id": task_id,
                "authorization_id": authorization_id,
            }
        )
        if self.entered is not None:
            self.entered.set()
        if self.release is not None:
            await self.release.wait()
        if self.error is not None:
            raise self.error
        return self.result
