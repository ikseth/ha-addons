"""An agent 0.7.x (plugins, tools with views, orders and services, schema 1.2; since 0.6.1 the hardware sensor and link
details in network) creates exactly the same entities as before."""
from __future__ import annotations

import copy
from contextlib import ExitStack
from typing import Any
from unittest.mock import patch

from homeassistant.helpers import entity_registry as er
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.ha4linux.api import HA4LinuxApiClient
from custom_components.ha4linux.const import DOMAIN

BASE_SENSORS = {
    "cpu_load": {"available": True, "data": {"load_1": 0.1, "load_5": 0.1, "load_15": 0.1, "cpu_count": 4}},
    "memory": {"available": True, "data": {"total_kb": 1000, "available_kb": 500, "used_kb": 500, "used_percent": 50}},
    "network": {"available": True, "data": {"total_rx_bytes": 1, "total_tx_bytes": 1, "rx_kib_window": 0, "tx_kib_window": 0,
                                            "window_seconds": 1, "aggregate_mode": "selected",
                                            "selected_interfaces": ["eth0"], "interfaces": {"eth0": {
                                                "rx_bytes": 1, "tx_bytes": 1, "rx_kib_window": 0, "tx_kib_window": 0}}}},
}
NETWORK_061 = {"mac": "52:54:00:aa:bb:cc", "state": "up",
               "addresses": [{"family": "inet", "address": "192.0.2.7", "prefix": 24, "scope": "global"}]}
HARDWARE = {"available": True, "data": {"cpu_model": "CPU", "cpu_count": 4, "vendor": "V", "product": "P", "board": "B",
                                        "bios_version": "1", "boot_time": "2026-12-25T00:00:00+00:00", "disks_error": None,
                                        "disks": [{"name": "sda", "size_bytes": 1, "model": "M", "serial": "S",
                                                   "rotational": False, "transport": "sata", "type": "disk"}]}}
PLUGINS = {
    "available": True,
    "data": {"status": "ok", "contract": 1, "plugins_total": 1, "plugins": [
        {"name": "heartbeat-file", "kind": "exec", "status": "ok",
         "readings": [{"sensor": "age", "instance": "x", "status": "ok", "value": 3}]}]},
}


def agent_patches(new_agent: bool):
    async def health(client):
        return {"status": "ok"}

    async def capabilities(client) -> dict[str, Any]:
        caps: dict[str, Any] = {"sensors": sorted(BASE_SENSORS), "actuators": []}
        if new_agent:
            caps["sensors"] = sorted([*BASE_SENSORS, "plugins", "tools", "hardware"])
            caps.update(api_version="0.7.0", schema_version="1.2", actuators=["plugin_manager", "tool_manager"], platform="linux",
                        auth={"token": "legacy", "scope": "admin"}, tls={"enabled": True},
                        actuator_details={"plugin_manager": {"actions": ["status", "invoke"]}})
        return caps

    async def version(client):
        return {"api_version": "0.7.0" if new_agent else "0.5.19",
                "schema_version": "1.2" if new_agent else "1.0", "platform": "linux",
                "min_integration_version": "0.3.0", "max_integration_version": "0.6.x"}

    async def sensors(client):
        data = copy.deepcopy(BASE_SENSORS)
        if new_agent:
            data["network"]["data"]["interfaces"]["eth0"].update(NETWORK_061)
            data["hardware"] = HARDWARE
            data["plugins"] = PLUGINS
            data["tools"] = {"available": True, "data": {"status": "ok", "tools": [
                {"name": "demo", "tasks": [], "views": [{"name": "batches", "description": ""}],
                 "orders": [{"name": "undo", "valid": True, "allowed": True, "arguments": []}],
                 "services": [{"name": "web", "valid": True, "service": {"active_state": "active"}}]}]}}
        return data

    async def update_status(client):
        return {"supported": False}

    return [patch.object(HA4LinuxApiClient, name, new=func) for name, func in {
        "health": health, "capabilities": capabilities, "version": version,
        "sensors": sensors, "update_status": update_status,
    }.items()]


async def _entities(hass, new_agent: bool, unique: str) -> set[str]:
    entry = MockConfigEntry(domain=DOMAIN, title=f"HA4Linux {unique}", unique_id=f"192.0.2.{unique}:8099",
                            data={"host": f"192.0.2.{unique}", "port": 8099, "token": "t",
                                  "use_https": True, "verify_ssl": False})
    with ExitStack() as stack:
        for item in agent_patches(new_agent):
            stack.enter_context(item)
        entry.add_to_hass(hass)
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
    registry = er.async_get(hass)
    # Integration-wide entities (system updates, integration update) are created once; compare per host.
    return {
        record.unique_id.removeprefix(entry.entry_id)
        for record in er.async_entries_for_config_entry(registry, entry.entry_id)
        if record.unique_id.startswith(entry.entry_id)
    }


async def test_plugins_do_not_change_entities(hass, aioclient_mock):
    from custom_components.ha4linux import update as update_platform

    aioclient_mock.get(update_platform.INTEGRATION_UPDATE_MANIFEST_URL, json={"version": "0.5.18"})
    old = await _entities(hass, new_agent=False, unique="10")
    new = await _entities(hass, new_agent=True, unique="11")
    assert old and old == new
