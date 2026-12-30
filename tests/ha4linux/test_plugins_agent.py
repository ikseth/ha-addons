"""Agent side of ha4 plugins: client cache, tools as plugins, plugin_manager and registry."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

HA4LINUX = Path(__file__).resolve().parents[2] / "ha4linux"
sys.path.insert(0, str(HA4LINUX))
from app.actuators.plugin_manager import PluginManagerActuator
from app.actuators.tool_manager import ToolManagerActuator
from app.core.plugins import (
    PluginsClient,
    PluginsHelperUnavailable,
    service_status,
    tool_as_plugin,
    tool_task_status,
)
from app.core.tools import ToolsClient
from app.sensors.plugins import PluginsSensor

INVENTORY = {
    "ok": True,
    "contract": 1,
    "refreshed_at": "2026-12-22T20:00:00+00:00",
    "plugins": [
        {
            "name": "demo", "kind": "exec", "version": "1.0.0", "description": "", "target": {"kind": "host"},
            "privileged": False, "privileged_allowed": False, "collect": {"interval": 60, "timeout": 5},
            "sensors": [{"name": "thing", "description": "", "unit": None}],
            "actions": [{"name": "poke", "description": "", "modifies": True, "simulable": True, "timeout": 10, "allowed": True}],
        }
    ],
    "invalid": [{"name": "broken", "code": "insecure", "reason": "x"}],
    "policy": {"module_enabled": True},
}

TOOLS = {
    "status": "ok",
    "refreshed_at": "2026-12-22T20:00:00+00:00",
    "tools": [
        {
            "name": "dedup", "description": "d", "version": "0.1.1",
            "tasks": [
                {"name": "aplicar", "description": "a", "modifies": True, "simulation": "full", "valid": True,
                 "state": {"resultado": "ok", "resumen": "nada", "metricas": {"n": 3, "lista": [1]}},
                 "service": {"active_state": "inactive"}, "schedule": {"enabled": False}, "running": False,
                 "simulation_running": False},
                {"name": "purgar", "description": "p", "modifies": True, "simulation": "none", "valid": True,
                 "state": None, "service": {"active_state": "failed"}, "schedule": None, "running": False,
                 "simulation_running": False},
                {"name": "rota", "valid": False, "error": "service must be...", "state": None, "service": None,
                 "schedule": None},
            ],
        }
    ],
    "invalid": [{"name": "otra", "code": "tool_not_found", "reason": "x"}],
}


class FakeHelper:
    def __init__(self):
        self.calls = []

    def __call__(self, *args, timeout=None):
        self.calls.append(args)
        if args[0] == "inventory":
            return json.loads(json.dumps(INVENTORY))
        if args[0] == "collect":
            return {"ok": True, "plugin": {"name": args[1], "status": "ok", "error": None, "collected_at": "t",
                                           "duration_ms": 3, "problems": [],
                                           "readings": [{"sensor": "thing", "status": "fail", "value": 1}]}}
        return {"ok": True, "plugin": args[1], "action": args[2], "simulated": "--simulate" in args}


def make_client(tools=None, verbs=None):
    with patch("app.core.plugins.helper_available", return_value=True):
        client = PluginsClient(inventory_sec=300, tools_inventory=tools, tools_allowed_verbs=verbs or [])
    client.run_helper = FakeHelper()
    return client


def test_client_requires_helper(tmp_path):
    with pytest.raises(PluginsHelperUnavailable):
        PluginsClient(inventory_sec=60, helper_path=tmp_path / "missing.py")


def test_view_loading_then_merged():
    client = make_client()
    with patch.object(client, "_schedule"):
        assert client.view()["status"] == "loading"
    client.refresh_inventory()
    view = client.view(schedule=False)
    assert view["status"] == "ok" and view["plugins"][0]["status"] == "pending"
    assert view["invalid"] == [{"name": "broken", "code": "insecure", "reason": "x", "kind": "exec"}]
    client.collect("demo")
    view = client.view(schedule=False)
    assert view["plugins"][0]["status"] == "ok"
    assert view["readings_problem"] == 1 and view["plugins_error"] == 0


def test_background_work_refreshes_and_collects():
    client = make_client()
    client._worker_running = True
    client._work()
    assert [call[0] for call in client.run_helper.calls] == ["inventory", "collect"]
    assert not client._worker_running
    client.run_helper.calls.clear()
    with client._lock:
        assert client._due() == (False, [])
    client.invalidate("demo")
    with client._lock:
        assert client._due() == (False, ["demo"])


def test_schedule_never_blocks():
    client = make_client()
    with patch("app.core.plugins.threading.Thread") as thread:
        client.view()
        client.view()
    assert thread.call_count == 1


def test_inventory_failure_keeps_last_data():
    client = make_client()
    client.refresh_inventory()
    client.run_helper = lambda *a, **k: {"ok": False, "code": "helper_timeout", "error": "slow"}
    client.refresh_inventory()
    view = client.view(schedule=False)
    assert view["status"] == "stale" and view["error_code"] == "helper_timeout" and view["plugins"]


def test_collect_helper_failure_is_plugin_error():
    client = make_client()
    client.refresh_inventory()
    client.run_helper = lambda *a, **k: {"ok": False, "code": "helper_failed", "error": "sudo"}
    result = client.collect("demo")
    assert result["status"] == "error" and result["error"]["code"] == "helper_failed"


@pytest.mark.parametrize(
    "task, status",
    [
        ({"valid": False}, "error"),
        ({"running": True}, "check"),
        ({"service": {"active_state": "failed"}, "state": {"resultado": "ok"}}, "fail"),
        ({"state": {"resultado": "fallo"}}, "fail"),
        ({"state": {"resultado": "ok"}}, "ok"),
        ({"state": {"resultado": "omitido"}}, "mark"),
        ({"state": {"resultado": "ocupado"}}, "mark"),
        ({"state": None}, "check"),
    ],
)
def test_tool_task_status(task, status):
    assert tool_task_status(task) == status


def test_tool_as_plugin():
    plugin = tool_as_plugin(TOOLS["tools"][0], TOOLS["refreshed_at"], ["simulate", "logs"])
    assert plugin["kind"] == "tool" and plugin["version"] == "0.1.1"
    readings = {r["instance"]: r for r in plugin["readings"]}
    assert readings["aplicar"]["status"] == "ok" and readings["aplicar"]["metrics"] == {"n": 3}
    assert readings["purgar"]["status"] == "fail" and readings["rota"]["status"] == "error"
    actions = {a["name"]: a for a in plugin["actions"]}
    assert set(actions) == {
        "aplicar.run", "aplicar.enable_schedule", "aplicar.disable_schedule", "aplicar.logs", "purgar.run", "purgar.logs",
    }
    assert actions["aplicar.run"]["allowed"] and actions["aplicar.run"]["simulable"]
    assert not actions["purgar.run"]["allowed"]  # only simulate is allowed and purgar cannot be simulated
    assert actions["aplicar.logs"]["allowed"] and not actions["aplicar.logs"]["modifies"]
    assert not actions["aplicar.enable_schedule"]["allowed"]


@pytest.mark.parametrize(
    "service, status",
    [
        ({"service": {"exists": True, "active_state": "active"}}, "up"),
        ({"service": {"exists": True, "active_state": "activating"}}, "check"),
        ({"service": {"exists": True, "active_state": "inactive"}}, "down"),
        ({"service": {"exists": True, "active_state": "failed"}}, "fail"),
        ({"service": {"exists": False, "active_state": "inactive"}}, "down"),
        ({"valid": False, "service": None}, "error"),
    ],
)
def test_service_status(service, status):
    assert service_status(service) == status


def test_tool_views_orders_and_services_as_plugin():
    argument = {"name": "batch", "description": "", "type": "row", "view": "batches"}
    tool = {
        "name": "dedup",
        "tasks": [{"name": "aplicar", "simulation": "full", "modifies": True, "simulate_first": True, "notice": "moves"}],
        "views": [{"name": "batches", "description": "what can be undone"}],
        "orders": [
            {"name": "undo", "simulation": "full", "modifies": True, "simulate_first": True, "notice": None,
             "arguments": [argument], "valid": True, "allowed": True},
            {"name": "bad", "valid": False, "error": "x"},
        ],
        "services": [{"name": "web", "description": "page", "valid": True, "error": None,
                      "service": {"exists": True, "active_state": "active"}}],
    }
    plugin = tool_as_plugin(tool, "t", ["run"])
    assert plugin["views"] == tool["views"]
    assert [s["name"] for s in plugin["sensors"]] == ["task", "service"]
    reading = next(r for r in plugin["readings"] if r["sensor"] == "service")
    assert (reading["instance"], reading["status"], reading["value"]) == ("web", "up", "active")
    actions = {a["name"]: a for a in plugin["actions"]}
    assert actions["aplicar.run"]["simulate_first"] is True and actions["aplicar.run"]["notice"] == "moves"
    assert "simulate_first" not in actions["aplicar.logs"]
    assert actions["undo.order"] == {
        "name": "undo.order", "description": "", "modifies": True, "simulable": True, "timeout": None, "allowed": True,
        "arguments": [argument], "simulate_first": True, "notice": None,
    }
    assert "bad.order" not in actions
    assert tool_as_plugin({"name": "old", "tasks": []}, "t", [])["views"] == []


def test_view_includes_tools_and_name_conflicts():
    tools = json.loads(json.dumps(TOOLS))
    tools["tools"].append({"name": "demo", "tasks": []})
    client = make_client(tools=lambda: tools)
    client.refresh_inventory()
    view = client.view(schedule=False)
    assert [p["name"] for p in view["plugins"]] == ["dedup", "demo"]
    assert {(i["name"], i["kind"], i["code"]) for i in view["invalid"]} == {
        ("broken", "exec", "insecure"), ("demo", "tool", "name_conflict"), ("otra", "tool", "tool_not_found"),
    }


def test_view_survives_tools_failure():
    def boom():
        raise RuntimeError("tools helper failed")

    client = make_client(tools=boom)
    client.refresh_inventory()
    view = client.view(schedule=False)
    assert view["tools"] == {"status": "error", "error": "tools helper failed"}
    assert [p["name"] for p in view["plugins"]] == ["demo"]


def test_sensor_serves_view():
    client = make_client()
    with patch.object(client, "_schedule"):
        assert PluginsSensor(client).collect()["status"] == "loading"


# ------------------------------------------------------------------ actuator


class FakeToolManager(ToolManagerActuator):
    def __init__(self):
        self.calls = []
        self.allowed_actions = ["simulate", "logs"]

    def execute(self, action, params):
        self.calls.append((action, params))
        return {"ok": True}


def make_actuator():
    client = make_client(tools=lambda: TOOLS)
    client.refresh_inventory()
    tool_manager = FakeToolManager()
    return PluginManagerActuator(client, tool_manager), client, tool_manager


def test_actuator_scopes():
    actuator, _, _ = make_actuator()
    assert actuator.required_scope("status", {}) == "read"
    assert actuator.required_scope("invoke", {"action": "aplicar.logs"}) == "read"
    assert actuator.required_scope("invoke", {"action": "aplicar.run"}) == "action"
    assert actuator.required_scope("invoke", {"action": "poke"}) == "action"
    assert actuator.required_scope("invoke", {"action": "batches.view"}) == "read"
    assert actuator.required_scope("invoke", {"action": "undo.order", "simulate": True}) == "action"
    assert actuator.required_scope("invoke", {"action": "view"}) == "action"
    assert ToolManagerActuator.required_scope(None, "view", {}) == "read"
    assert ToolManagerActuator.required_scope(None, "order", {}) == "action"
    assert ToolManagerActuator.required_scope(None, "simulate_order", {}) == "action"
    assert actuator.required_scope("bogus", {}) == "action"
    assert ToolManagerActuator.required_scope(None, "logs", {}) == "read"
    assert ToolManagerActuator.required_scope(None, "run", {}) == "action"


def test_actuator_invoke_exec_plugin():
    actuator, client, _ = make_actuator()
    result = actuator.execute("invoke", {"plugin": "demo", "action": "poke", "simulate": True})
    assert result["ok"] and result["simulated"] is True
    assert result["action"] == "invoke" and result["plugin_action"] == "poke"
    assert client.run_helper.calls[-1] == ("invoke", "demo", "poke", "--simulate")
    assert client._next_due["demo"] == 0.0


def test_actuator_invoke_tool_routes_to_tool_manager():
    actuator, _, tool_manager = make_actuator()
    tool_manager.execute = lambda action, params: (tool_manager.calls.append((action, params)) or
                                                    {"ok": True, "action": action, "tool": "dedup"})
    result = actuator.execute("invoke", {"plugin": "dedup", "action": "aplicar.run", "simulate": True})
    assert result["ok"] and result["action"] == "invoke" and result["tool_action"] == "simulate"
    assert result["plugin_action"] == "aplicar.run" and result["simulated"] is True
    assert actuator.execute("invoke", {"plugin": "dedup", "action": "aplicar.logs", "lines": 5})["ok"]
    assert tool_manager.calls == [
        ("simulate", {"tool": "dedup", "task": "aplicar"}),
        ("logs", {"tool": "dedup", "task": "aplicar", "lines": 5}),
    ]
    result = actuator.execute("invoke", {"plugin": "dedup", "action": "aplicar.logs", "simulate": True})
    assert result["code"] == "not_simulable"
    assert actuator.execute("invoke", {"plugin": "dedup", "action": "aplicar.rm"})["code"] == "action_not_found"


def test_actuator_invoke_views_and_orders():
    actuator, _, tool_manager = make_actuator()
    tool_manager.execute = lambda action, params: (tool_manager.calls.append((action, params)) or
                                                    {"ok": True, "action": action, "tool": "dedup"})
    result = actuator.execute("invoke", {"plugin": "dedup", "action": "batches.view"})
    assert result["ok"] and result["tool_action"] == "view" and result["simulated"] is False
    undo = {"plugin": "dedup", "action": "undo.order", "arguments": {"batch": "2026-01-31"}}
    assert actuator.execute("invoke", undo)["tool_action"] == "order"
    result = actuator.execute("invoke", {**undo, "simulate": True})
    assert result["tool_action"] == "simulate_order" and result["simulated"] is True
    order = {"tool": "dedup", "order": "undo", "arguments": {"batch": "2026-01-31"}}
    assert tool_manager.calls == [
        ("view", {"tool": "dedup", "view": "batches"}), ("order", order), ("simulate_order", order),
    ]
    for params, code in (
        ({"action": "batches.view", "simulate": True}, "not_simulable"),
        ({"action": "batches.view", "arguments": {}}, "invalid_argument"),
        ({"action": "aplicar.run", "arguments": {"x": "1"}}, "invalid_argument"),
    ):
        assert actuator.execute("invoke", {"plugin": "dedup", **params})["code"] == code
    assert len(tool_manager.calls) == 3


@pytest.mark.parametrize(
    "params, code",
    [
        ({"plugin": "../x", "action": "poke"}, "invalid_argument"),
        ({"plugin": "demo"}, "invalid_argument"),
        ({"plugin": "demo", "action": "poke", "simulate": "yes"}, "invalid_argument"),
        ({"plugin": "demo", "action": "poke", "cmd": "rm -rf /"}, "invalid_argument"),
        ({"plugin": "demo", "action": "poke", "lines": 3}, "invalid_argument"),
        ({"plugin": "demo", "action": "poke", "arguments": {"x": "1"}}, "invalid_argument"),
        ({"plugin": "ghost", "action": "poke"}, "plugin_not_found"),
    ],
)
def test_actuator_invoke_rejections(params, code):
    actuator, _, _ = make_actuator()
    assert actuator.execute("invoke", params)["code"] == code


def test_actions_do_not_wait_for_the_cache():
    """Right after a restart the caches are empty: actions must still find exec plugins and tools."""
    client = make_client(tools=lambda: {"status": "loading", "tools": [], "invalid": []})
    tool_manager = FakeToolManager()
    actuator = PluginManagerActuator(client, tool_manager)
    result = actuator.execute("invoke", {"plugin": "demo", "action": "poke"})
    assert result["ok"] and client.run_helper.calls[0] == ("inventory",)
    assert actuator.execute("invoke", {"plugin": "dedup", "action": "aplicar.logs"})["ok"]
    assert tool_manager.calls == [("logs", {"tool": "dedup", "task": "aplicar"})]
    tool_manager.execute = lambda action, params: {"ok": True, "refreshed_at": "t", "tools": TOOLS["tools"]}
    status = actuator.execute("status", {"plugin": "dedup"})
    assert status["ok"] and status["plugin"]["kind"] == "tool" and status["plugin"]["name"] == "dedup"


def test_actuator_status():
    actuator, client, _ = make_actuator()
    assert actuator.execute("status", {})["plugins_total"] == 2
    result = actuator.execute("status", {"plugin": "demo", "refresh": True})
    assert result["plugin"]["status"] == "ok" and client.run_helper.calls[-1] == ("collect", "demo")
    assert actuator.execute("status", {"plugin": "ghost"})["code"] == "plugin_not_found"
    assert actuator.execute("bogus", {})["code"] == "unknown_action"


# ------------------------------------------------------------------ registry


def _registry(tmp_path, monkeypatch, config):
    from app.core.config import Settings
    from app.core.registry import ModuleRegistry

    path = tmp_path / "config.json"
    path.write_text(json.dumps(config), encoding="utf-8")
    monkeypatch.setenv("HA4LINUX_CONFIG_FILE", str(path))
    for var in ("HA4LINUX_SENSORS_CPU", "HA4LINUX_SENSORS_PLUGINS", "HA4LINUX_ACTUATOR_PLUGINS"):
        monkeypatch.delenv(var, raising=False)
    settings = Settings()
    registry = ModuleRegistry(settings)
    with patch("app.core.plugins.helper_available", return_value=True), \
            patch.object(ToolsClient, "helper_available", return_value=True):
        registry.load()
    return registry


BASE = {"modules": {name: {"enabled": False} for name in (
    "cpu", "memory", "network", "raid", "virtualbox", "services", "filesystem", "system_info", "hardware", "app_policies")},
    "actuators": {name: {"enabled": False} for name in ("session", "app_policy", "message", "virtualbox")}}


@pytest.mark.parametrize(
    "module, actuator, readonly, sensors, actuators",
    [
        (False, False, False, set(), set()),
        (True, False, False, {"plugins"}, set()),
        (True, True, False, {"plugins"}, {"plugin_manager"}),
        (True, True, True, {"plugins"}, set()),
    ],
)
def test_registry_is_opt_in(tmp_path, monkeypatch, module, actuator, readonly, sensors, actuators):
    config = json.loads(json.dumps(BASE))
    config["readonly_mode"] = readonly
    config["modules"]["plugins"] = {"enabled": module}
    config["actuators"]["plugins"] = {"enabled": actuator}
    registry = _registry(tmp_path, monkeypatch, config)
    assert set(registry.sensors) == sensors
    assert set(registry.actuators) == actuators
    assert registry.required_scope("plugin_manager", "status", {}) == ("read" if actuators else "action")
    assert registry.required_scope("missing", "status", {}) == "action"


def test_registry_links_tools(tmp_path, monkeypatch):
    config = json.loads(json.dumps(BASE))
    config["modules"]["plugins"] = {"enabled": True}
    config["actuators"]["plugins"] = {"enabled": True}
    config["modules"]["tools"] = {"enabled": True}
    config["actuators"]["tools"] = {"enabled": True, "allowed_actions": ["simulate", "logs"]}
    registry = _registry(tmp_path, monkeypatch, config)
    assert set(registry.sensors) == {"tools", "plugins"}
    assert set(registry.actuators) == {"tool_manager", "plugin_manager"}
    assert registry.plugins_client.tools_allowed_verbs == ["simulate", "logs"]
    assert registry.actuators["plugin_manager"].tool_manager is registry.actuators["tool_manager"]
