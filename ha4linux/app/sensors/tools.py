from __future__ import annotations

from typing import Any

from app.core.tools import ToolsClient
from app.sensors.base import Sensor


class ToolsSensor(Sensor):
    """Inventory of the allowed tools, their tasks, last state and schedule.

    Served from a cache refreshed in background so ``GET /v1/sensors`` never
    waits for systemd or the root helper.
    """

    id = "tools"

    def __init__(self, client: ToolsClient) -> None:
        self._client = client

    def collect(self) -> dict[str, Any]:
        return self._client.cached_inventory()
