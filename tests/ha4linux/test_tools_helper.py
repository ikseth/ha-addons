"""Root helper of the tools module: policy, manifests, units and fixed commands."""

from __future__ import annotations

import importlib.util
import json
import os
from pathlib import Path
from subprocess import CompletedProcess

import pytest

ASSETS = Path(__file__).resolve().parents[2] / "ha4linux/packaging/assets"

MANIFEST = """\
formato: 1
nombre: demo
descripcion: demo tool
version_fichero: VERSION
tareas:
  - nombre: scan
    descripcion: scans things
    servicio: demo-scan.service
    temporizador: demo-scan.timer
    modifica: true
    simulable: true
    duracion_max: 4h
  - nombre: clean
    servicio: demo-clean.service
    temporizador: demo-clean.timer
    simulable: parcial
  - nombre: report
    servicio: demo-report.service
    modifica: false
    simulable: false
  - nombre: rogue
    servicio: sshd.service
    temporizador: demo-rogue.timer
"""


def load_helper():
    spec = importlib.util.spec_from_file_location("tools_root", ASSETS / "ha4linux-tools-root.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class FakeSystemd:
    """Answers systemctl/journalctl/systemd-run calls made through run_command."""

    def __init__(self) -> None:
        self.units: dict[str, dict[str, str]] = {}
        self.calls: list[list[str]] = []
        self.journal: list[str] = []
        self.exec_start: dict[str, str] = {}

    def set(self, unit: str, **props: str) -> None:
        self.units.setdefault(unit, {"LoadState": "loaded", "ActiveState": "inactive"}).update(props)

    def __call__(self, argv, timeout=30):
        self.calls.append(list(argv))
        name = os.path.basename(argv[0])
        if name == "systemctl" and argv[1] == "show":
            units = argv[argv.index("--") + 1:]
            blocks = []
            for unit in units:
                props = dict(self.units.get(unit, {"LoadState": "not-found", "ActiveState": "inactive"}))
                props["Id"] = unit
                if unit in self.exec_start:
                    props["ExecStart"] = self.exec_start[unit]
                    props.setdefault("Nice", "10")
                    props.setdefault("IOSchedulingClass", "2")
                    props.setdefault("IOSchedulingPriority", "6")
                    props.setdefault("TimeoutStartUSec", "4h")
                blocks.append("\n".join(f"{k}={v}" for k, v in props.items()))
            return CompletedProcess(argv, 0, "\n\n".join(blocks) + "\n", "")
        if name == "journalctl":
            count = int(argv[argv.index("-n") + 1])
            return CompletedProcess(argv, 0, "\n".join(self.journal[-count:]) + "\n", "")
        return CompletedProcess(argv, 0, "", "")


@pytest.fixture
def env(tmp_path, monkeypatch):
    helper = load_helper()
    stacks = tmp_path / "stacks"
    root = stacks / "demo"
    (root / "bin").mkdir(parents=True)
    (root / "herramienta.yaml").write_text(MANIFEST, encoding="utf-8")
    (root / "VERSION").write_text("1.2.3\n", encoding="utf-8")
    (root / "bin" / "demo").write_text("#!/bin/sh\n", encoding="utf-8")
    other = stacks / "other"
    other.mkdir()
    (other / "herramienta.yaml").write_text(MANIFEST.replace("nombre: demo", "nombre: other"), "utf-8")
    state_root = tmp_path / "var-lib"
    (state_root / "demo" / "estado").mkdir(parents=True)
    (state_root / "demo" / "estado" / "scan.json").write_text(
        json.dumps({"formato": 1, "resultado": "ok", "resumen": "fine"}), encoding="utf-8"
    )
    (state_root / "demo" / "estado" / "clean.json").write_text("{broken", encoding="utf-8")
    config = tmp_path / "config.json"

    def write_config(module=None, actuator=None, **top):
        payload = {
            "modules": {"tools": {"enabled": True, "allowed": ["demo", "missing"],
                                  "search_paths": [str(stacks)], **(module or {})}},
            "actuators": {"tools": {"enabled": True, **(actuator or {})}},
            **top,
        }
        config.write_text(json.dumps(payload), encoding="utf-8")
        return helper.load_policy(config)

    systemd = FakeSystemd()
    for unit in ("demo-scan.service", "demo-clean.service", "demo-report.service"):
        systemd.set(unit, Result="success")
    systemd.set("demo-scan.timer", ActiveState="active", UnitFileState="enabled",
                NextElapseUSecRealtime="Wed 2026-12-23 03:00:00 UTC")
    systemd.set("demo-clean.timer", UnitFileState="disabled")
    systemd.exec_start["demo-scan.service"] = (
        f"{{ path={root}/bin/demo ; argv[]={root}/bin/demo ejecutar scan ; ignore_errors=no ; "
        "start_time=[n/a] ; stop_time=[n/a] ; pid=0 ; code=(null) ; status=0/0 }"
    )
    systemd.exec_start["demo-clean.service"] = systemd.exec_start["demo-scan.service"].replace(
        "ejecutar scan", "ejecutar clean"
    )
    monkeypatch.setattr(helper, "run_command", systemd)
    monkeypatch.setattr(helper, "_binary", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(helper, "STATE_ROOT", state_root)

    class Env:
        pass

    e = Env()
    e.helper, e.policy, e.systemd, e.root, e.write_config = helper, write_config(), systemd, root, write_config
    return e


def test_policy_defaults_are_closed(tmp_path):
    helper = load_helper()
    policy = helper.load_policy(tmp_path / "absent.json")
    assert not policy.module_enabled and not policy.actuator_enabled
    assert policy.allowed_tools == []
    with pytest.raises(helper.HelperError) as exc:
        helper.inventory(policy)
    assert exc.value.code == "disabled"


def test_policy_filters_names_and_readonly(env):
    policy = env.write_config(module={"allowed": ["demo", "../etc", "Bad Name"]}, readonly_mode=True)
    assert policy.allowed_tools == ["demo"]
    assert policy.actuator_enabled is False
    assert policy.describe()["allowed_actions"] == []


def test_inventory_reports_tasks_state_and_schedule(env):
    data = env.helper.inventory(env.policy)
    assert data["ok"] is True
    assert [tool["name"] for tool in data["tools"]] == ["demo"]
    assert data["invalid"] == [{"name": "missing", "code": "tool_not_found",
                                "reason": "manifest of 'missing' not found in search paths"}]
    tool = data["tools"][0]
    assert tool["version"] == "1.2.3"
    tasks = {task["name"]: task for task in tool["tasks"]}
    scan = tasks["scan"]
    assert scan["simulation"] == "full"
    assert scan["state"]["resultado"] == "ok"
    assert scan["schedule"]["enabled"] is True
    assert scan["schedule"]["next_run"] == "2026-12-23T03:00:00+00:00"
    assert scan["service"]["unit"] == "demo-scan.service"
    assert scan["running"] is False and scan["simulation_running"] is False
    assert tasks["clean"]["simulation"] == "partial"
    assert tasks["clean"]["state"] is None and "cannot read state" in tasks["clean"]["state_error"]
    assert tasks["clean"]["schedule"]["enabled"] is False
    assert tasks["report"]["schedule"] is None and tasks["report"]["simulation"] == "none"
    assert tasks["rogue"]["valid"] is False and tasks["rogue"]["service"] is None
    assert data["tasks_total"] == 3
    queried = [unit for call in env.systemd.calls if call[1] == "show" for unit in call[call.index("--") + 1:]]
    assert "sshd.service" not in queried
    assert "other" not in json.dumps(data["tools"])


def test_inventory_counts_running_and_failed(env):
    env.systemd.set("demo-scan.service", ActiveState="activating")
    env.systemd.set("demo-clean.service", ActiveState="failed")
    data = env.helper.inventory(env.policy)
    assert data["tasks_running"] == 1
    assert data["tasks_failed"] == 1


def test_manifest_checks(env, tmp_path):
    manifest = env.root / "herramienta.yaml"
    with pytest.raises(env.helper.HelperError) as exc:
        env.helper.parse_manifest("other", manifest)
    assert exc.value.code == "manifest_invalid"
    manifest.chmod(0o666)
    try:
        with pytest.raises(env.helper.HelperError) as exc:
            env.helper.parse_manifest("demo", manifest)
        assert exc.value.code == "manifest_insecure"
    finally:
        manifest.chmod(0o644)


def test_version_file_cannot_escape_root(env):
    manifest = env.root / "herramienta.yaml"
    manifest.write_text(MANIFEST.replace("version_fichero: VERSION", "version_fichero: ../../x"), "utf-8")
    assert env.helper.parse_manifest("demo", manifest)["version"] is None


@pytest.mark.parametrize(
    ("argv", "code"),
    [
        (["run", "other", "scan"], "tool_not_allowed"),
        (["run", "demo", "nope"], "task_not_found"),
        (["run", "demo", "rogue"], "task_invalid"),
        (["run", "demo", "../x"], "invalid_argument"),
        (["run", "demo-scan.service", "scan"], "invalid_argument"),
        (["run", "demo"], "invalid_argument"),
        (["reboot", "demo", "scan"], "invalid_argument"),
        (["simulate", "demo", "report"], "not_simulable"),
        (["enable-schedule", "demo", "report"], "no_schedule"),
        (["logs", "demo", "scan", "-5"], "invalid_argument"),
        (["inventory", "other"], "tool_not_allowed"),
    ],
)
def test_rejections(env, argv, code):
    with pytest.raises(env.helper.HelperError) as exc:
        env.helper.dispatch(argv, env.policy)
    assert exc.value.code == code
    assert not any(call[1] in {"start", "enable", "disable"} for call in env.systemd.calls)
    assert not any(os.path.basename(call[0]) == "systemd-run" for call in env.systemd.calls)


def test_actions_disabled_or_not_allowed(env):
    policy = env.write_config(actuator={"enabled": False})
    with pytest.raises(env.helper.HelperError) as exc:
        env.helper.dispatch(["run", "demo", "scan"], policy)
    assert exc.value.code == "disabled"
    policy = env.write_config(actuator={"allowed_actions": ["logs"]})
    with pytest.raises(env.helper.HelperError) as exc:
        env.helper.dispatch(["run", "demo", "scan"], policy)
    assert exc.value.code == "action_not_allowed"


def test_run_starts_without_waiting(env):
    result = env.helper.dispatch(["run", "demo", "scan"], env.policy)
    assert result["ok"] is True and result["unit"] == "demo-scan.service"
    assert env.systemd.calls[-1] == ["/usr/bin/systemctl", "start", "--no-block", "--", "demo-scan.service"]


@pytest.mark.parametrize("busy_unit", ["demo-scan.service", "demo-scan-simular.service"])
def test_run_rejects_when_busy(env, busy_unit):
    env.systemd.set(busy_unit, ActiveState="active")
    with pytest.raises(env.helper.HelperError) as exc:
        env.helper.dispatch(["run", "demo", "scan"], env.policy)
    assert exc.value.code == "busy"


def test_simulate_builds_transient_unit(env):
    result = env.helper.dispatch(["simulate", "demo", "clean"], env.policy)
    assert result["ok"] is True
    assert result["unit"] == "demo-clean-simular.service"
    assert result["simulation"] == "partial"
    command = env.systemd.calls[-1]
    assert command[0] == "/usr/bin/systemd-run"
    assert "--no-block" in command and "--collect" in command
    assert "--unit=demo-clean-simular.service" in command
    assert "--property=Type=oneshot" in command
    assert "--property=SuccessExitStatus=75 76" in command
    assert "--property=Nice=10" in command
    assert "--property=TimeoutStartSec=4h" in command
    assert command[command.index("--") + 1:] == [f"{env.root}/bin/demo", "ejecutar", "clean", "--simular"]


def test_simulate_refuses_unexpected_exec_start(env):
    env.systemd.exec_start["demo-scan.service"] = (
        "{ path=/bin/sh ; argv[]=/bin/sh -c evil ; ignore_errors=no ; start_time=[n/a] }"
    )
    with pytest.raises(env.helper.HelperError) as exc:
        env.helper.dispatch(["simulate", "demo", "scan"], env.policy)
    assert exc.value.code == "unexpected_exec_start"
    assert not any(os.path.basename(call[0]) == "systemd-run" for call in env.systemd.calls)


@pytest.mark.parametrize(("verb", "systemctl_verb"), [("enable-schedule", "enable"), ("disable-schedule", "disable")])
def test_schedule(env, verb, systemctl_verb):
    result = env.helper.dispatch([verb, "demo", "scan"], env.policy)
    assert result["ok"] is True and result["unit"] == "demo-scan.timer"
    assert ["/usr/bin/systemctl", systemctl_verb, "--now", "--", "demo-scan.timer"] in env.systemd.calls
    assert result["previous"]["enabled"] is True


def test_schedule_requires_loaded_timer(env):
    del env.systemd.units["demo-scan.timer"]
    with pytest.raises(env.helper.HelperError) as exc:
        env.helper.dispatch(["enable-schedule", "demo", "scan"], env.policy)
    assert exc.value.code == "unit_not_found"


def test_logs_capped_by_lines_and_bytes(env):
    policy = env.write_config(actuator={"logs_max_lines": 5, "logs_max_bytes": 1024})
    env.systemd.journal = [f"line {i} " + "x" * 300 for i in range(20)]
    result = env.helper.dispatch(["logs", "demo", "scan", "100"], policy)
    command = env.systemd.calls[-1]
    assert command[command.index("-n") + 1] == "5"
    assert command.count("-u") == 2 and "demo-scan-simular.service" in command
    assert result["truncated"] is True
    assert result["lines"][-1].startswith("line 19 ")
    assert sum(len(line) + 1 for line in result["lines"]) <= 1024


def test_trim_keeps_newest_lines(env):
    lines, truncated = env.helper.trim_log_lines(["aaaa", "bbbb", "cccc"], 10)
    assert lines == ["bbbb", "cccc"] and truncated is True
    assert env.helper.trim_log_lines(["a"], 10) == (["a"], False)


def test_main_requires_root(capsys, monkeypatch):
    helper = load_helper()
    monkeypatch.setattr(helper.os, "geteuid", lambda: 1000)
    assert helper.main(["inventory"]) == 1
    payload = json.loads(capsys.readouterr().out)
    assert payload == {"ok": False, "code": "not_root",
                       "error": "this helper must run as root (through sudo -n)"}


def test_main_never_leaks_tracebacks(capsys, monkeypatch):
    helper = load_helper()
    monkeypatch.setattr(helper.os, "geteuid", lambda: 0)
    monkeypatch.setattr(helper, "load_policy", lambda: (_ for _ in ()).throw(ValueError("boom")))
    assert helper.main(["inventory"]) == 1
    payload = json.loads(capsys.readouterr().out)
    assert payload["code"] == "helper_failed" and "boom" in payload["error"]


def test_parse_exec_start_argv(env):
    value = "{ path=/x/bin/demo ; argv[]=/x/bin/demo ejecutar scan ; ignore_errors=no }"
    assert env.helper.parse_exec_start_argv(value) == ["/x/bin/demo", "ejecutar", "scan"]
    assert env.helper.parse_exec_start_argv("") is None
