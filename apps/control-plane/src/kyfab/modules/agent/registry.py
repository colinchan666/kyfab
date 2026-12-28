"""Connection registry for the B-04 Agent Gateway.

Maps live runtime ids to their active WebSocket so server-side actors
(C's orchestration via B-10, X-02 integration, test drivers) can
dispatch commands to the connected node. The registry lives on the
app state: one process, one connection per runtime (nodes reconnect,
replacing their entry).
"""

from __future__ import annotations

from typing import Any

from fastapi import WebSocket


class GatewayConnectionRegistry:
    """Runtime-id -> live node WebSocket."""

    def __init__(self) -> None:
        self._connections: dict[str, WebSocket] = {}

    def register(self, runtime_id: str, websocket: WebSocket) -> None:
        self._connections[runtime_id] = websocket

    def unregister(self, runtime_id: str) -> None:
        self._connections.pop(runtime_id, None)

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
