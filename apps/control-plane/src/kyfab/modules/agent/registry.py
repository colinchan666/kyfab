"""Connection registry for the B-04 Agent Gateway.

Maps live runtime ids to their active WebSocket so server-side actors
(C's orchestration via B-10, X-02 integration, test drivers) can
dispatch commands to the connected node. The registry lives on the
app state: one process, one connection per runtime (nodes reconnect,
replacing their entry).
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from typing import Any

from fastapi import WebSocket

logger = logging.getLogger(__name__)


class GatewayConnectionRegistry:
    """Runtime-id -> live node WebSocket."""

    def __init__(self) -> None:
        self._connections: dict[str, WebSocket] = {}
        # H-01 rev 2: worker_start_v1 is negotiated per connection; the
        # registry remembers the current connection's result so driver
        # entries dispatching on the live socket honour it.
        self._worker_start_v1: dict[str, bool] = {}

    def register(
        self,
        runtime_id: str,
        websocket: WebSocket,
        *,
        worker_start_v1: bool = False,
    ) -> None:
        self._connections[runtime_id] = websocket
        self._worker_start_v1[runtime_id] = worker_start_v1

    def worker_start_v1(self, runtime_id: str) -> bool:
        """Whether the live connection for runtime_id negotiated worker_start_v1."""

        return self._worker_start_v1.get(runtime_id, False)

    def unregister(self, runtime_id: str) -> None:
        self._connections.pop(runtime_id, None)
        self._worker_start_v1.pop(runtime_id, None)

    def get(self, runtime_id: str) -> WebSocket | None:
        return self._connections.get(runtime_id)

    async def send_frame(self, runtime_id: str, frame: dict[str, Any]) -> bool:
        """Send a frame to the runtime's live connection; False if offline."""

        websocket = self._connections.get(runtime_id)
        if websocket is None:
            return False
        await websocket.send_json(frame)
        return True


def get_registry(app: Any) -> GatewayConnectionRegistry:
    """The app-scoped registry, created on first use."""

    registry = getattr(app.state, "agent_gateway_registry", None)
    if registry is None:
        registry = GatewayConnectionRegistry()
        app.state.agent_gateway_registry = registry
    return registry


def build_registry_notifier(
    app: Any,
) -> Callable[[str, dict[str, Any]], Awaitable[None]]:
    """Post-commit node notifier backed by the live connection registry."""

    registry = get_registry(app)

    async def notify(runtime_id: str, frame: dict[str, Any]) -> None:
        try:
            await registry.send_frame(runtime_id, frame)
        except Exception:  # noqa: BLE001 — the node may have dropped mid-send
            logger.warning(
                "agent gateway: notification send failed for runtime %s",
                runtime_id,
                exc_info=True,
            )

    return notify
