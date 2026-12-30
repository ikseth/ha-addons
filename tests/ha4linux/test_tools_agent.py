"""Agent side of the tools module: client, cache, actuator, registry and packaging."""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
from pathlib import Path
from subprocess import CompletedProcess
from unittest.mock import patch

import pytest

HA4LINUX = Path(__file__).resolve().parents[2] / "ha4linux"
sys.path.insert(0, str(HA4LINUX))
from app.actuators.tool_manager import ToolManagerActuator
from app.core.tools import ToolsClient, ToolsHelperUnavailable
from app.sensors.tools import ToolsSensor


def make_client(**kwargs) -> ToolsClient:
    with patch.object(ToolsClient, "helper_available", return_value=True):
        return ToolsClient(cache_sec=60, **kwargs)


class FakeHelper:
    def __init__(self, responses=None):
        self.calls = []
        self.responses = responses or {}

    def __call__(self, *args):
        self.calls.append(args)
        return dict(self.responses.get(args[0], {"ok": True}))


def test_client_requires_helper(tmp_path):
    with pytest.raises(ToolsHelperUnavailable):
        ToolsClient(cache_sec=60, helper_path=tmp_path / "missing.py")


def test_run_helper_uses_sudo_and_parses_json():
    client = make_client()
    seen = {}

    def run(command, **kwargs):
        seen["command"] = command
        return CompletedProcess(command, 1, '{"ok": false, "code": "busy", "error": "x"}\n', "")

    with patch("app.core.tools.os.geteuid", return_value=1000), patch("app.core.tools.subprocess.run", run):
        result = client.run_helper("run", "demo", "scan")
    assert seen["command"] == ["sudo", "-n", str(client.helper_path), "run", "demo", "scan"]
    assert result == {"ok": False, "code": "busy", "error": "x"}


def test_run_helper_handles_garbage_and_timeouts():
    client = make_client()
    with patch("app.core.tools.subprocess.run",
               return_value=CompletedProcess([], 1, "", "sudo: a password is required")):
        result = client.run_helper("inventory")
    assert result["code"] == "helper_failed" and "password" in result["error"]

    def timeout(command, **kwargs):
        raise subprocess.TimeoutExpired(command, 60)

    with patch("app.core.tools.subprocess.run", timeout):
        assert client.run_helper("inventory")["code"] == "helper_timeout"


def test_cache_loading_then_ok_then_stale():
    client = make_client()
    inventory = {"ok": True, "tools_total": 1, "tools": [{"name": "demo"}], "invalid": []}
    client.run_helper = FakeHelper({"inventory": inventory})
    with patch.object(client, "_schedule_refresh_if_needed"):
        first = ToolsSensor(client).collect()
    assert first["status"] == "loading" and first["tools"] == []

    client._refresh()
    data = ToolsSensor(client).collect()
    assert data["status"] == "ok" and data["tools_total"] == 1 and "ok" not in data

    client.run_helper = FakeHelper({"inventory": {"ok": False, "code": "yaml_missing", "error": "no yaml"}})
    client._refresh()
    with patch.object(client, "_schedule_refresh_if_needed"):
        stale = client.cached_inventory()
    assert stale["status"] == "stale" and stale["error_code"] == "yaml_missing"
    assert stale["tools_total"] == 1


def test_cache_error_without_data_makes_sensor_unavailable():
    client = make_client()
    client.run_helper = FakeHelper({"inventory": {"ok": False, "code": "disabled", "error": "disabled"}})
    client._refresh()
    with patch.object(client, "_schedule_refresh_if_needed"), pytest.raises(RuntimeError):
        client.cached_inventory()


def test_refresh_is_scheduled_only_when_stale():
    client = make_client()
    client.run_helper = FakeHelper({"inventory": {"ok": True, "tools": []}})
    with patch("app.core.tools.threading.Thread") as thread:
        client.cached_inventory()
        assert thread.call_count == 1
        client._refresh()
        client.cached_inventory()
        assert thread.call_count == 1
        client.invalidate()
        client.cached_inventory()
        assert thread.call_count == 2


def actuator(actions=("run", "simulate", "enable_schedule", "disable_schedule", "logs")):
    client = make_client()
    client.run_helper = FakeHelper()
    return ToolManagerActuator(client, actions, logs_max_lines=200, logs_max_bytes=65536), client


@pytest.mark.parametrize(
    ("action", "params", "code"),
    [
        ("reboot", {"tool": "demo", "task": "scan"}, "unknown_action"),
        ("run", {"tool": "demo"}, "invalid_argument"),
        ("run", {"tool": "demo", "task": "demo-scan.service"}, "invalid_argument"),
        ("run", {"tool": "/srv/x", "task": "scan"}, "invalid_argument"),
        ("run", {"tool": ["demo"], "task": "scan"}, "invalid_argument"),
        ("logs", {"tool": "demo", "task": "scan", "lines": "many"}, "invalid_argument"),
        ("logs", {"tool": "demo", "task": "scan", "lines": 0}, "invalid_argument"),
    ],
)
def test_actuator_rejects_before_helper(action, params, code):
    manager, client = actuator()
    result = manager.execute(action, params)
    assert result["ok"] is False and result["code"] == code
    assert client.run_helper.calls == []


def test_actuator_respects_allowed_actions():
    manager, client = actuator(actions=["logs"])
    assert manager.execute("run", {"tool": "demo", "task": "scan"})["code"] == "action_not_allowed"
    assert manager.describe()["actions"] == ["status", "view", "order", "simulate_order", "logs"]
    assert manager.describe()["allowed_actions"] == ["logs"]
    with pytest.raises(ValueError):
        ToolManagerActuator(client, ["run", "shell"], 200, 65536)


@pytest.mark.parametrize(
    ("action", "extra", "args"),
    [
        ("run", {}, ("run", "demo", "scan")),
        ("simulate", {}, ("simulate", "demo", "scan")),
        ("enable_schedule", {}, ("enable-schedule", "demo", "scan")),
        ("disable_schedule", {}, ("disable-schedule", "demo", "scan")),
        ("logs", {}, ("logs", "demo", "scan", "50")),
        ("logs", {"lines": "20"}, ("logs", "demo", "scan", "20")),
    ],
)
def test_actuator_forwards_only_names(action, extra, args):
    manager, client = actuator()
    with patch.object(client, "invalidate") as invalidate:
        result = manager.execute(action, {"tool": "demo", "task": "scan", "unit": "sshd.service", **extra})
    assert client.run_helper.calls == [args]
    assert result["ok"] is True and result["action"] == action
    assert invalidate.called == (action != "logs")


def test_actuator_forwards_views_and_orders():
    manager, client = actuator(actions=["logs"])
    with patch.object(client, "invalidate") as invalidate:
        result = manager.execute("view", {"tool": "demo", "view": "batches"})
        assert result["ok"] and result["action"] == "view" and not invalidate.called
        arguments = {"batch": "2026-01-31", "level": 3}
        result = manager.execute("order", {"tool": "demo", "order": "undo", "arguments": arguments})
        assert result["ok"] and result["action"] == "order" and result["order"] == "undo" and invalidate.called
        assert manager.execute("simulate_order", {"tool": "demo", "order": "undo"})["action"] == "simulate_order"
    assert client.run_helper.calls == [
        ("view", "demo", "batches"),
        ("order", "demo", "undo", "batch=2026-01-31", "level=3"),
        ("simulate-order", "demo", "undo"),
    ]


@pytest.mark.parametrize(
    ("action", "params"),
    [
        ("view", {"tool": "demo"}),
        ("view", {"tool": "demo", "view": "../x"}),
        ("view", {"tool": "demo", "view": "batches\n"}),
        ("order", {"tool": "demo"}),
        ("order", {"tool": "demo", "order": "undo", "arguments": ["x"]}),
        ("order", {"tool": "demo", "order": "undo", "arguments": {"batch": "--simular"}}),
        ("order", {"tool": "demo", "order": "undo", "arguments": {"batch": "a b"}}),
        ("order", {"tool": "demo", "order": "undo", "arguments": {"batch": True}}),
        ("order", {"tool": "demo", "order": "undo", "arguments": {"batch": -1}}),
        ("order", {"tool": "demo", "order": "undo", "arguments": {"batch=x": "1"}}),
        ("order", {"tool": "demo", "order": "undo", "arguments": {"a": "1", "b": "1", "c": "1", "d": "1"}}),
    ],
)
def test_actuator_rejects_bad_views_and_orders(action, params):
    manager, client = actuator()
    assert manager.execute(action, params)["code"] == "invalid_argument"
    assert client.run_helper.calls == []


def test_actuator_status_is_fresh():
    manager, client = actuator()
    client.run_helper = FakeHelper({"inventory": {"ok": True, "tools": []}})
    assert manager.execute("status", {})["ok"] is True
    assert manager.execute("status", {"tool": "demo"})["ok"] is True
    assert client.run_helper.calls == [("inventory",), ("inventory", "demo")]
    assert manager.execute("status", {"tool": "../x"})["code"] == "invalid_argument"


def _registry(tmp_path, monkeypatch, tools_module, tools_actuator, readonly=False):
    config = {
        "readonly_mode": readonly,
        "modules": {name: {"enabled": False} for name in
                    ("cpu", "memory", "network", "raid", "virtualbox", "services", "filesystem",
                     "system_info", "hardware", "app_policies")},
        "actuators": {name: {"enabled": False} for name in ("session", "app_policy", "message", "virtualbox")},
    }
    config["modules"]["tools"] = {"enabled": tools_module}
    config["actuators"]["tools"] = {"enabled": tools_actuator}
    path = tmp_path / "config.json"
    path.write_text(json.dumps(config), encoding="utf-8")
    monkeypatch.setenv("HA4LINUX_CONFIG_FILE", str(path))
    from app.core.config import Settings
    from app.core.registry import ModuleRegistry

    registry = ModuleRegistry(Settings())
    with patch.object(ToolsClient, "helper_available", return_value=True):
        registry.load()
    return registry


@pytest.mark.parametrize(
    ("module", "act", "readonly", "sensors", "actuators"),
    [
        (False, False, False, [], []),
        (True, False, False, ["tools"], []),
        (True, True, False, ["tools"], ["tool_manager"]),
        (True, True, True, ["tools"], []),
    ],
)
def test_registry_is_opt_in(tmp_path, monkeypatch, module, act, readonly, sensors, actuators):
    registry = _registry(tmp_path, monkeypatch, module, act, readonly)
    assert sorted(registry.sensors) == sensors
    assert sorted(registry.actuators) == actuators


def test_sudoers_grants_only_the_helper():
    installer = (HA4LINUX / "packaging/common/install-client.sh").read_text(encoding="utf-8")
    example = (HA4LINUX / "packaging/assets/sudoers.ha4linux").read_text(encoding="utf-8")
    line = "Cmnd_Alias HA4LINUX_TOOLS = /opt/ha4linux/ha4linux-tools-root.py *"
    assert line in installer and line in example
    assert "ha4linux ALL=(root) NOPASSWD: HA4LINUX_TOOLS" in installer
    assert "ha4linux ALL=(root) NOPASSWD: HA4LINUX_TOOLS" in example
    assert "systemd-run" not in example and "journalctl" not in example
    for worker in ("ha4linux-update-apply-worker.py", "ha4linux-update-rollback-worker.py"):
        text = (HA4LINUX / "packaging/assets" / worker).read_text(encoding="utf-8")
        assert "/opt/ha4linux/ha4linux-tools-root.py" in text


@pytest.mark.skipif(shutil.which("visudo") is None, reason="visudo not available")
def test_sudoers_example_syntax(tmp_path):
    copy = tmp_path / "sudoers"
    copy.write_text((HA4LINUX / "packaging/assets/sudoers.ha4linux").read_text(encoding="utf-8"))
    copy.chmod(0o440)
    result = subprocess.run(["visudo", "-cf", str(copy)], check=False, capture_output=True, text=True)
    if "permission" in (result.stderr + result.stdout).lower():
        pytest.skip("visudo needs privileges here")
    assert result.returncode == 0, result.stderr


def test_config_example_ships_tools_disabled():
    example = json.loads((HA4LINUX / "packaging/assets/ha4linux.config.example.json").read_text())
    assert example["modules"]["tools"]["enabled"] is False
    assert example["modules"]["tools"]["allowed"] == []
    assert example["actuators"]["tools"]["enabled"] is False
