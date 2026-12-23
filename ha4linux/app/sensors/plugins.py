from __future__ import annotations

from typing import Any

from app.core.plugins import PluginsClient
from app.sensors.base import Sensor


class PluginsSensor(Sensor):
    """Readings of every allowed plugin (exec and tool), served from a background cache."""

    id = "plugins"

    def __init__(self, client: PluginsClient) -> None:
        self._client = client

    def collect(self) -> dict[str, Any]:
        return self._client.view()
