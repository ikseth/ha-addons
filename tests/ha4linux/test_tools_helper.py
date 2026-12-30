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


# ------------------------------------------------------- views, orders and services

EXTRAS = """\
vistas:
  - nombre: batches
    descripcion: what can be undone
  - nombre: pending
servicios:
  - nombre: web
    descripcion: web page
    unidad: demo-web.service
  - nombre: engine
    servicio: demo.service
  - nombre: stolen
    servicio: sshd.service
ordenes:
  - nombre: undo
    descripcion: puts a batch back
    argumentos:
      - {nombre: batch, tipo: fila, vista: batches}
    modifica: true
    simulable: true
    simular_antes: true
    aviso: moves files
    duracion_max: 2h
  - nombre: tune
    argumentos:
      - {nombre: mode, tipo: opcion, valores: [fast, slow]}
      - {nombre: level, tipo: numero, minimo: 1, maximo: 9}
    modifica: true
  - nombre: console-only
    descripcion: documented, but not requestable
  - nombre: scan
    modifica: true
  - nombre: web
    modifica: true
  - nombre: blind
    modifica: true
    simular_antes: true
  - nombre: lost
    modifica: true
    argumentos: [{nombre: x, tipo: fila, vista: nope}]
  - nombre: free
    modifica: true
    argumentos: [{nombre: x, tipo: texto}]
  - nombre: spaced
    modifica: true
    argumentos: [{nombre: x, tipo: opcion, valores: ["a b"]}]
"""
BATCHES = {
    "formato": 1,
    "filas": [
        {"id": "2026-01-31", "ordenes": ["undo"]},
        {"id": "2026-01-30", "ordenes": []},
        {"id": "2026-01-29"},
        "junk",
    ],
}


@pytest.fixture
def full(env, monkeypatch):
    """The demo tool with views, orders and permanent services, owned by the user running the tests."""
    (env.root / "herramienta.yaml").write_text(MANIFEST + EXTRAS, encoding="utf-8")
    for path in (env.root.parent, env.root, env.root / "bin", env.root / "bin" / "demo", env.root / "herramienta.yaml"):
        path.chmod(0o755)
    monkeypatch.setattr(env.helper, "TRUSTED_UID", os.getuid())
    monkeypatch.setattr(env.helper, "PARENTS_STOP", env.root.parent)
    env.views = env.helper.STATE_ROOT / "demo" / "vistas"
    env.views.mkdir()
    (env.views / "batches.json").write_text(json.dumps(BATCHES), encoding="utf-8")
    env.policy = env.write_config(actuator={"allowed_orders": {"demo": ["undo", "tune"], "other": ["undo"]}})
    return env


def refused(env, argv, policy=None):
    with pytest.raises(env.helper.HelperError) as exc:
        env.helper.dispatch(argv, policy or env.policy)
    assert not any(os.path.basename(call[0]) == "systemd-run" for call in env.systemd.calls)
    return exc.value.code


def test_inventory_publishes_views_orders_and_services(full):
    full.systemd.set("demo-web.service", ActiveState="active")
    full.systemd.set("demo-undo-simular.service", ActiveState="activating")
    state = {"formato": 1, "resultado": "ok", "simulado": True, "argumentos": {"batch": "2026-01-31"}}
    (full.helper.STATE_ROOT / "demo" / "estado" / "undo.json").write_text(json.dumps(state), encoding="utf-8")
    data = full.helper.inventory(full.policy)
    tool = data["tools"][0]
    assert tool["views"] == [{"name": "batches", "description": "what can be undone"},
                             {"name": "pending", "description": ""}]
    orders = {order["name"]: order for order in tool["orders"]}
    undo = orders["undo"]
    assert undo["valid"] and undo["allowed"] and undo["simulate_first"] and undo["notice"] == "moves files"
    assert undo["arguments"] == [{"name": "batch", "description": "", "type": "row", "view": "batches"}]
    assert undo["state"] == state and undo["simulation_running"] and not undo["running"]
    assert "console-only" not in orders
    assert orders["tune"]["valid"] and orders["tune"]["simulation"] == "none"
    for name in ("scan", "web", "blind", "lost", "free", "spaced"):
        assert not orders[name]["valid"] and orders[name]["error"] and not orders[name]["allowed"], name
    services = {service["name"]: service for service in tool["services"]}
    assert services["web"]["service"]["active_state"] == "active"
    assert services["engine"]["service"]["exists"] is False
    assert not services["stolen"]["valid"] and services["stolen"]["service"] is None
    queried = [unit for call in full.systemd.calls if call[1] == "show" for unit in call[call.index("--") + 1:]]
    assert "sshd.service" not in queried
    assert data["policy"]["allowed_orders"] == {"demo": ["undo", "tune"]}
    assert data["tasks_total"] == 3


def test_tasks_can_ask_for_a_simulation_first(full):
    text = MANIFEST.replace(
        "    simulable: true\n", "    simulable: true\n    simular_antes: true\n    aviso: careful\n"
    )
    manifest = full.root / "herramienta.yaml"
    manifest.write_text(text.replace("simulable: false", "simulable: false\n    simular_antes: true"), encoding="utf-8")
    tasks = {task["name"]: task for task in full.helper.parse_manifest("demo", manifest)["tasks"]}
    assert tasks["scan"]["simulate_first"] and tasks["scan"]["notice"] == "careful" and tasks["scan"]["valid"]
    assert not tasks["clean"]["simulate_first"] and tasks["clean"]["notice"] is None
    assert not tasks["report"]["valid"]


def test_view_is_read(full):
    result = full.helper.dispatch(["view", "demo", "batches"], full.policy)
    assert result["ok"] and result["data"] == BATCHES and result["modified_at"].endswith("+00:00")
    only_sensor = full.write_config(actuator={"enabled": False})
    assert full.helper.dispatch(["view", "demo", "batches"], only_sensor)["ok"]


def test_view_rejections(full, tmp_path):
    assert refused(full, ["view", "demo", "pending"]) == "view_not_ready"
    assert refused(full, ["view", "demo", "ghost"]) == "view_not_found"
    assert refused(full, ["view", "demo", "../estado/scan"]) == "invalid_argument"
    assert refused(full, ["view", "demo"]) == "invalid_argument"
    assert refused(full, ["view", "other", "batches"]) == "tool_not_allowed"
    closed = full.write_config(module={"enabled": False}, actuator={"enabled": False})
    assert refused(full, ["view", "demo", "batches"], closed) == "disabled"

    target = full.views / "batches.json"
    for content in ("{broken", "[]", '{"formato": 2, "filas": []}', '{"formato": 1}', "[" * 200000):
        target.write_text(content, encoding="utf-8")
        assert refused(full, ["view", "demo", "batches"]) == "view_invalid"
    target.write_text(json.dumps({"formato": 1, "filas": [], "x": "y" * full.helper.MAX_VIEW_BYTES}), "utf-8")
    assert refused(full, ["view", "demo", "batches"]) == "view_too_large"


def test_view_never_follows_links_nor_blocks(full, tmp_path):
    secret = tmp_path / "secret"
    secret.mkdir()
    (secret / "batches.json").write_text(json.dumps(BATCHES), encoding="utf-8")
    target = full.views / "batches.json"
    target.unlink()
    target.symlink_to(secret / "batches.json")
    assert refused(full, ["view", "demo", "batches"]) == "view_invalid"
    target.unlink()
    os.mkfifo(target)
    assert refused(full, ["view", "demo", "batches"]) == "view_invalid"
    target.unlink()
    full.views.rmdir()
    full.views.symlink_to(secret)
    assert refused(full, ["view", "demo", "batches"]) == "view_invalid"


@pytest.mark.parametrize("simulate", [False, True])
def test_order_runs_without_waiting(full, simulate):
    verb, suffix = ("simulate-order", "-simular") if simulate else ("order", "")
    result = full.helper.dispatch([verb, "demo", "undo", "batch=2026-01-31"], full.policy)
    assert result["ok"] and result["simulated"] is simulate and result["unit"] == f"demo-undo{suffix}.service"
    assert result["arguments"] == {"batch": "2026-01-31"}
    command = full.systemd.calls[-1]
    assert command[0] == "/usr/bin/systemd-run" and "--no-block" in command and "--collect" in command
    assert f"--unit=demo-undo{suffix}.service" in command
    assert "--property=TimeoutStartSec=2h" in command and "--property=SuccessExitStatus=75 76" in command
    expected = [f"{full.root}/bin/demo", "undo", "2026-01-31"] + (["--simular"] if simulate else [])
    assert command[command.index("--") + 1:] == expected


def test_order_passes_values_in_the_declared_order(full):
    result = full.helper.dispatch(["order", "demo", "tune", "level=9", "mode=slow"], full.policy)
    assert result["ok"]
    assert full.systemd.calls[-1][-3:] == ["tune", "slow", "9"]


@pytest.mark.parametrize(
    ("argv", "code"),
    [
        (["order", "demo", "undo"], "invalid_argument"),
        (["order", "demo", "undo", "2026-01-31"], "invalid_argument"),
        (["order", "demo", "undo", "batch=2026-01-31", "batch=2026-01-31"], "invalid_argument"),
        (["order", "demo", "undo", "batch=2026-01-31", "x=1"], "invalid_argument"),
        (["order", "demo", "undo", "batch=--simular"], "invalid_argument"),
        (["order", "demo", "undo", "batch=$(id)"], "invalid_argument"),
        (["order", "demo", "undo", "batch=../../etc"], "invalid_argument"),
        (["order", "demo", "undo", "batch=2026-01-31\n"], "invalid_argument"),
        (["order", "demo", "undo", "batch="], "invalid_argument"),
        (["order", "demo", "undo", "batch=2025-01-01"], "argument_not_allowed"),
        (["order", "demo", "undo", "batch=2026-01-30"], "argument_not_allowed"),
        (["order", "demo", "undo", "batch=2026-01-29"], "argument_not_allowed"),
        (["order", "demo", "tune", "mode=other", "level=1"], "argument_not_allowed"),
        (["order", "demo", "tune", "mode=fast", "level=0"], "argument_not_allowed"),
        (["order", "demo", "tune", "mode=fast", "level=10"], "argument_not_allowed"),
        (["order", "demo", "tune", "mode=fast", "level=01"], "argument_not_allowed"),
        (["order", "demo", "tune", "mode=fast", "level=x"], "argument_not_allowed"),
        (["simulate-order", "demo", "tune", "mode=fast", "level=1"], "not_simulable"),
        (["order", "demo", "console-only"], "order_not_found"),
        (["order", "demo", "scan"], "order_invalid"),
        (["order", "demo", "ghost"], "order_not_found"),
        (["order", "demo", "../x"], "invalid_argument"),
        (["order", "other", "undo", "batch=2026-01-31"], "tool_not_allowed"),
        (["order", "demo"], "invalid_argument"),
        (["order", "demo", "undo", "a=1", "b=2", "c=3", "d=4"], "invalid_argument"),
        (["run", "demo", "undo"], "task_not_found"),
    ],
)
def test_order_rejections(full, argv, code):
    assert refused(full, argv) == code


def test_orders_are_closed_by_default(full):
    argv = ["simulate-order", "demo", "undo", "batch=2026-01-31"]
    assert refused(full, argv, full.write_config()) == "action_not_allowed"
    for value in ("*", ["undo"], {"demo": ["*"]}, {"demo": ["tune"]}):
        assert refused(full, argv, full.write_config(actuator={"allowed_orders": value})) == "action_not_allowed"
    allowed = {"allowed_orders": {"demo": ["undo"]}}
    assert refused(full, argv, full.write_config(actuator=allowed, readonly_mode=True)) == "disabled"
    assert refused(full, argv, full.write_config(actuator={**allowed, "enabled": False})) == "disabled"


@pytest.mark.parametrize("unit", ["demo-undo.service", "demo-undo-simular.service"])
def test_order_busy(full, unit):
    full.systemd.set(unit, ActiveState="activating")
    assert refused(full, ["order", "demo", "undo", "batch=2026-01-31"]) == "busy"


def test_order_needs_files_that_only_root_can_change(full, monkeypatch):
    argv = ["order", "demo", "undo", "batch=2026-01-31"]
    executable = full.root / "bin" / "demo"
    for path in (executable, executable.parent, full.root, full.root / "herramienta.yaml"):
        path.chmod(0o775)
        assert refused(full, argv) == "insecure", path
        path.chmod(0o755)
    monkeypatch.setattr(full.helper, "TRUSTED_UID", os.getuid() + 1)
    assert refused(full, argv) == "insecure"
    monkeypatch.setattr(full.helper, "TRUSTED_UID", os.getuid())
    real = full.root / "bin" / "real"
    executable.rename(real)
    executable.symlink_to(real)
    assert refused(full, argv) == "insecure"
    executable.unlink()
    assert refused(full, argv) == "insecure"
    real.rename(executable)
    assert full.helper.dispatch(argv, full.policy)["ok"]
