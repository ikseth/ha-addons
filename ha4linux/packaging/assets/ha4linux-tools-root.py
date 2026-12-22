#!/usr/bin/env python3
"""Root helper for the ha4linux tools module.

It inspects and controls *tools*: services that describe themselves with a
manifest (``herramienta.yaml``), keep the state of each task in
``/var/lib/<tool>/estado/<task>.json`` and run each task through the systemd
units ``<tool>-<task>.service`` and ``<tool>-<task>.timer``.

Security model:

- The agent calls this helper through ``sudo -n``. It only accepts a fixed verb,
  a tool name, a task name and, for ``logs``, a number of lines.
- The policy (enabled flags, allowed tools, search paths, allowed actions and
  limits) is read from the root-owned agent configuration file, never from the
  caller or from environment variables.
- Units come only from the manifest of an allowed tool and must be exactly
  ``<tool>-<task>.service`` / ``<tool>-<task>.timer``.
- Commands are fixed argument lists, run without a shell.

Output: one JSON document on stdout. Exit code 0 when ``ok`` is true, 1 otherwise.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

CONFIG_FILE = Path("/etc/ha4linux/config.json")
STATE_ROOT = Path("/var/lib")
MANIFEST_NAME = "herramienta.yaml"
SUPPORTED_MANIFEST_FORMATS = {1}
DEFAULT_SEARCH_PATHS = ["/srv/docker/stacks"]
ALL_ACTIONS = ("run", "simulate", "enable_schedule", "disable_schedule", "logs")
DEFAULT_LOGS_MAX_LINES = 200
DEFAULT_LOGS_MAX_BYTES = 65536
HARD_LOGS_MAX_LINES = 2000
HARD_LOGS_MAX_BYTES = 1048576
MAX_MANIFEST_BYTES = 262144
MAX_STATE_BYTES = 65536
SIMULATION_SUFFIX = "-simular"
SUCCESS_EXIT_STATUS = "75 76"
NAME_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,62}$")
RUNNING_STATES = {"active", "activating", "deactivating", "reloading"}
UNIT_PROPERTIES = (
    "Id",
    "LoadState",
    "ActiveState",
    "SubState",
    "Result",
    "UnitFileState",
    "ExecMainStartTimestamp",
    "ExecMainExitTimestamp",
    "ExecMainStatus",
    "LastTriggerUSec",
    "NextElapseUSecRealtime",
)
COPIED_SERVICE_PROPERTIES = {
    "Nice": re.compile(r"^-?\d{1,2}$"),
    "IOSchedulingClass": re.compile(r"^[a-z0-9-]{1,16}$"),
    "IOSchedulingPriority": re.compile(r"^\d$"),
    "TimeoutStartUSec": re.compile(r"^(infinity|[0-9a-z ]{1,32})$"),
}
COMMAND_TIMEOUT_SECONDS = 30

# Verb on the command line -> action name in the policy.
VERBS = {
    "inventory": None,
    "run": "run",
    "simulate": "simulate",
    "enable-schedule": "enable_schedule",
    "disable-schedule": "disable_schedule",
    "logs": "logs",
}


class HelperError(Exception):
    def __init__(self, code: str, message: str, **extra: Any) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.extra = extra


# --------------------------------------------------------------------------- policy


def _as_bool(value: Any, default: bool) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "yes", "on"}
    return default


def _as_list(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        items = value.split(",")
    elif isinstance(value, (list, tuple)):
        items = list(value)
    else:
        return []
    return [str(item).strip() for item in items if str(item).strip()]


def _as_int(value: Any, default: int, minimum: int, maximum: int) -> int:
    try:
        parsed = int(value) if value is not None else default
    except (TypeError, ValueError):
        parsed = default
    return max(minimum, min(maximum, parsed))


def _nested(config: dict[str, Any], *keys: str) -> Any:
    current: Any = config
    for key in keys:
        if not isinstance(current, dict):
            return None
        current = current.get(key)
    return current


class Policy:
    def __init__(self, config: dict[str, Any]) -> None:
        module = _nested(config, "modules", "tools") or {}
        actuator = _nested(config, "actuators", "tools") or {}
        if not isinstance(module, dict):
            module = {}
        if not isinstance(actuator, dict):
            actuator = {}

        self.readonly = _as_bool(config.get("readonly_mode"), False)
        self.module_enabled = _as_bool(module.get("enabled"), False)
        self.actuator_enabled = _as_bool(actuator.get("enabled"), False) and not self.readonly
        self.allowed_tools = [name for name in _as_list(module.get("allowed")) if NAME_RE.match(name)]
        search_paths = _as_list(module.get("search_paths")) or list(DEFAULT_SEARCH_PATHS)
        self.search_paths = [path for path in search_paths if path.startswith("/")]
        configured_actions = actuator.get("allowed_actions")
        if configured_actions is None:
            self.allowed_actions = list(ALL_ACTIONS)
        else:
            self.allowed_actions = [
                action for action in _as_list(configured_actions) if action in ALL_ACTIONS
            ]
        self.logs_max_lines = _as_int(
            actuator.get("logs_max_lines"), DEFAULT_LOGS_MAX_LINES, 1, HARD_LOGS_MAX_LINES
        )
        self.logs_max_bytes = _as_int(
            actuator.get("logs_max_bytes"), DEFAULT_LOGS_MAX_BYTES, 1024, HARD_LOGS_MAX_BYTES
        )

    def describe(self) -> dict[str, Any]:
        return {
            "module_enabled": self.module_enabled,
            "actuator_enabled": self.actuator_enabled,
            "readonly_mode": self.readonly,
            "allowed_tools": list(self.allowed_tools),
            "search_paths": list(self.search_paths),
            "allowed_actions": list(self.allowed_actions) if self.actuator_enabled else [],
            "logs_max_lines": self.logs_max_lines,
            "logs_max_bytes": self.logs_max_bytes,
        }


def load_policy(path: Path = CONFIG_FILE) -> Policy:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        payload = {}
    except (OSError, json.JSONDecodeError) as exc:
        raise HelperError("config_invalid", f"cannot read {path}: {exc}") from exc
    if not isinstance(payload, dict):
        raise HelperError("config_invalid", f"{path} must contain a JSON object")
    return Policy(payload)


# ------------------------------------------------------------------------ manifests


def _load_yaml(text: str) -> Any:
    try:
        import yaml  # type: ignore[import-not-found]
    except ImportError as exc:
        raise HelperError(
            "yaml_missing",
            "PyYAML is not installed for the system python3 "
            "(install python3-PyYAML, python3-yaml or python-yaml)",
        ) from exc
    try:
        return yaml.safe_load(text)
    except yaml.YAMLError as exc:
        raise HelperError("manifest_invalid", f"invalid YAML: {exc}") from exc


def find_manifest(tool: str, search_paths: list[str]) -> Path | None:
    for base in search_paths:
        candidate = Path(base) / tool / MANIFEST_NAME
        if candidate.is_file():
            return candidate
    return None


def _simulation_mode(value: Any) -> str:
    if value is True:
        return "full"
    if isinstance(value, str):
        token = value.strip().lower()
        if token in {"true", "yes", "si", "sí"}:
            return "full"
        if token in {"parcial", "partial"}:
            return "partial"
    return "none"


def _read_version(root: Path, manifest: dict[str, Any]) -> str | None:
    relative = manifest.get("version_fichero")
    if not isinstance(relative, str) or not relative.strip():
        return None
    candidate = (root / relative.strip()).resolve()
    try:
        candidate.relative_to(root.resolve())
    except ValueError:
        return None
    try:
        with candidate.open(encoding="utf-8") as handle:
            line = handle.readline(128).strip()
    except OSError:
        return None
    return line or None


def parse_manifest(tool: str, manifest_path: Path) -> dict[str, Any]:
    """Return the normalised description of a tool, raising HelperError if unusable."""
    stat = manifest_path.stat()
    if stat.st_mode & 0o002:
        raise HelperError("manifest_insecure", f"{manifest_path} is world-writable")
    if stat.st_size > MAX_MANIFEST_BYTES:
        raise HelperError("manifest_invalid", f"{manifest_path} is too large")
    data = _load_yaml(manifest_path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise HelperError("manifest_invalid", "manifest must be a mapping")
    if data.get("formato") not in SUPPORTED_MANIFEST_FORMATS:
        raise HelperError("manifest_invalid", f"unsupported manifest format {data.get('formato')!r}")
    if data.get("nombre") != tool:
        raise HelperError(
            "manifest_invalid", f"manifest name {data.get('nombre')!r} does not match {tool!r}"
        )

    root = manifest_path.parent
    tasks: list[dict[str, Any]] = []
    raw_tasks = data.get("tareas")
    if not isinstance(raw_tasks, list):
        raw_tasks = []
    seen: set[str] = set()
    for raw in raw_tasks:
        if not isinstance(raw, dict):
            continue
        name = raw.get("nombre")
        if not isinstance(name, str) or not NAME_RE.match(name) or name in seen:
            continue
        seen.add(name)
        task: dict[str, Any] = {
            "name": name,
            "description": str(raw.get("descripcion") or ""),
            "modifies": bool(raw.get("modifica", True)),
            "simulation": _simulation_mode(raw.get("simulable")),
            "max_duration": str(raw["duracion_max"]) if raw.get("duracion_max") else None,
            "service_unit": None,
            "timer_unit": None,
            "valid": True,
            "error": None,
        }
        expected_service = f"{tool}-{name}.service"
        expected_timer = f"{tool}-{name}.timer"
        if raw.get("servicio") != expected_service:
            task["valid"] = False
            task["error"] = f"service must be {expected_service!r}, got {raw.get('servicio')!r}"
        else:
            task["service_unit"] = expected_service
        timer = raw.get("temporizador")
        if timer is not None:
            if timer != expected_timer:
                task["valid"] = False
                task["error"] = f"timer must be {expected_timer!r}, got {timer!r}"
            else:
                task["timer_unit"] = expected_timer
        tasks.append(task)

    return {
        "name": tool,
        "description": str(data.get("descripcion") or ""),
        "version": _read_version(root, data),
        "manifest_format": data.get("formato"),
        "root": str(root),
        "manifest": str(manifest_path),
        "tasks": tasks,
    }


def load_tool(policy: Policy, tool: str) -> dict[str, Any]:
    if not NAME_RE.match(tool):
        raise HelperError("invalid_argument", "invalid tool name")
    if tool not in policy.allowed_tools:
        raise HelperError("tool_not_allowed", f"tool {tool!r} is not allowed")
    manifest_path = find_manifest(tool, policy.search_paths)
    if manifest_path is None:
        raise HelperError("tool_not_found", f"manifest of {tool!r} not found in search paths")
    try:
        return parse_manifest(tool, manifest_path)
    except (OSError, UnicodeDecodeError) as exc:
        raise HelperError("manifest_invalid", f"cannot read {manifest_path}: {exc}") from exc


def find_task(tool_info: dict[str, Any], task: str) -> dict[str, Any]:
    if not NAME_RE.match(task):
        raise HelperError("invalid_argument", "invalid task name")
    for item in tool_info["tasks"]:
        if item["name"] == task:
            if not item["valid"]:
                raise HelperError("task_invalid", item["error"] or "task is not valid")
            return item
    raise HelperError("task_not_found", f"task {task!r} not declared by {tool_info['name']!r}")


# -------------------------------------------------------------------------- systemd


def _command_env() -> dict[str, str]:
    return {
        "PATH": "/usr/sbin:/usr/bin:/sbin:/bin",
        "LC_ALL": "C.UTF-8",
        "TZ": "UTC",
        "SYSTEMD_PAGER": "cat",
        "PAGER": "cat",
        "SYSTEMD_COLORS": "0",
    }


def run_command(argv: list[str], timeout: int = COMMAND_TIMEOUT_SECONDS) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(
            argv,
            check=False,
            capture_output=True,
            text=True,
            errors="replace",
            timeout=timeout,
            env=_command_env(),
            stdin=subprocess.DEVNULL,
        )
    except subprocess.TimeoutExpired as exc:
        raise HelperError("command_timeout", f"{argv[0]} timed out after {timeout} s") from exc
    except OSError as exc:
        raise HelperError("command_failed", f"cannot run {argv[0]}: {exc}") from exc


def _binary(name: str) -> str:
    path = shutil.which(name, path=_command_env()["PATH"])
    if not path:
        raise HelperError("command_failed", f"{name} not found")
    return path


def parse_systemd_timestamp(value: str | None) -> str | None:
    if not value or value in {"n/a", "0"} or not value.endswith(" UTC"):
        return None
    try:
        parsed = datetime.strptime(value, "%a %Y-%m-%d %H:%M:%S %Z")
    except ValueError:
        return None
    return parsed.replace(tzinfo=timezone.utc).isoformat()


def show_units(units: list[str]) -> dict[str, dict[str, str]]:
    """Return systemd properties for each unit, keyed by unit name."""
    if not units:
        return {}
    result = run_command(
        [_binary("systemctl"), "show", f"--property={','.join(UNIT_PROPERTIES)}", "--", *units]
    )
    if result.returncode != 0:
        raise HelperError(
            "command_failed",
            f"systemctl show failed: {(result.stderr or result.stdout).strip() or 'unknown error'}",
        )
    blocks = result.stdout.split("\n\n")
    properties: dict[str, dict[str, str]] = {}
    for unit, block in zip(units, blocks):
        values = dict(line.split("=", 1) for line in block.splitlines() if "=" in line)
        properties[unit] = values
    return properties


def _exists(props: dict[str, str]) -> bool:
    return props.get("LoadState", "") not in {"", "not-found"}


def service_view(unit: str, props: dict[str, str]) -> dict[str, Any]:
    last_run_start = parse_systemd_timestamp(props.get("ExecMainStartTimestamp"))
    last_exit_status: int | None = None
    if last_run_start is not None:
        try:
            last_exit_status = int(props.get("ExecMainStatus", ""))
        except ValueError:
            last_exit_status = None
    return {
        "unit": unit,
        "exists": _exists(props),
        "active_state": props.get("ActiveState") or None,
        "sub_state": props.get("SubState") or None,
        "result": props.get("Result") or None,
        "last_run_start": last_run_start,
        "last_run_end": parse_systemd_timestamp(props.get("ExecMainExitTimestamp")),
        "last_exit_status": last_exit_status,
    }


def timer_view(unit: str, props: dict[str, str]) -> dict[str, Any]:
    unit_file_state = props.get("UnitFileState") or None
    return {
        "unit": unit,
        "exists": _exists(props),
        "enabled": unit_file_state in {"enabled", "enabled-runtime"},
        "unit_file_state": unit_file_state,
        "active": props.get("ActiveState") == "active",
        "active_state": props.get("ActiveState") or None,
        "next_run": parse_systemd_timestamp(props.get("NextElapseUSecRealtime")),
        "last_trigger": parse_systemd_timestamp(props.get("LastTriggerUSec")),
    }


def simulation_unit(tool: str, task: str) -> str:
    return f"{tool}-{task}{SIMULATION_SUFFIX}.service"


def _is_running(props: dict[str, str] | None) -> bool:
    return bool(props) and props.get("ActiveState") in RUNNING_STATES


# -------------------------------------------------------------------------- state


def read_task_state(tool: str, task: str) -> tuple[Any | None, str | None]:
    path = STATE_ROOT / tool / "estado" / f"{task}.json"
    try:
        if path.stat().st_size > MAX_STATE_BYTES:
            return None, "state file too large"
        return json.loads(path.read_text(encoding="utf-8")), None
    except FileNotFoundError:
        return None, None
    except (OSError, json.JSONDecodeError, UnicodeDecodeError) as exc:
        return None, f"cannot read state: {exc}"


# ------------------------------------------------------------------------- verbs


def _utc_now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def inventory(policy: Policy, only_tool: str | None = None) -> dict[str, Any]:
    if not policy.module_enabled and not policy.actuator_enabled:
        raise HelperError("disabled", "tools module is disabled in the configuration")
    names = list(policy.allowed_tools)
    if only_tool is not None:
        if only_tool not in names:
            raise HelperError("tool_not_allowed", f"tool {only_tool!r} is not allowed")
        names = [only_tool]

    tools: list[dict[str, Any]] = []
    invalid: list[dict[str, str]] = []
    for name in names:
        try:
            tools.append(load_tool(policy, name))
        except HelperError as exc:
            if exc.code == "yaml_missing":
                raise
            invalid.append({"name": name, "code": exc.code, "reason": exc.message})

    units: list[str] = []
    for tool in tools:
        for task in tool["tasks"]:
            if not task["valid"]:
                continue
            units.append(task["service_unit"])
            units.append(simulation_unit(tool["name"], task["name"]))
            if task["timer_unit"]:
                units.append(task["timer_unit"])
    properties = show_units(units)

    totals = {"tasks": 0, "running": 0, "failed": 0}
    for tool in tools:
        for task in tool["tasks"]:
            service_unit = task.pop("service_unit")
            timer_unit = task.pop("timer_unit")
            state, state_error = read_task_state(tool["name"], task["name"])
            task["state"] = state
            task["state_error"] = state_error
            if not task["valid"]:
                task.update(service=None, schedule=None, running=False, simulation_running=False)
                continue
            service_props = properties.get(service_unit, {})
            simulation_props = properties.get(simulation_unit(tool["name"], task["name"]), {})
            task["service"] = service_view(service_unit, service_props)
            task["schedule"] = (
                timer_view(timer_unit, properties.get(timer_unit, {})) if timer_unit else None
            )
            task["running"] = _is_running(service_props)
            task["simulation_running"] = _is_running(simulation_props)
            totals["tasks"] += 1
            if task["running"] or task["simulation_running"]:
                totals["running"] += 1
            result = state.get("resultado") if isinstance(state, dict) else None
            if service_props.get("ActiveState") == "failed" or result == "fallo":
                totals["failed"] += 1

    return {
        "ok": True,
        "refreshed_at": _utc_now(),
        "tools_total": len(tools),
        "tasks_total": totals["tasks"],
        "tasks_running": totals["running"],
        "tasks_failed": totals["failed"],
        "tools": tools,
        "invalid": invalid,
        "policy": policy.describe(),
    }


def _require_action(policy: Policy, action: str) -> None:
    if not policy.actuator_enabled:
        raise HelperError("disabled", "tools actuator is disabled in the configuration")
    if action not in policy.allowed_actions:
        raise HelperError("action_not_allowed", f"action {action!r} is not allowed")


def _check_not_running(tool: str, task: dict[str, Any]) -> dict[str, dict[str, str]]:
    service_unit = task["service_unit"]
    sim_unit = simulation_unit(tool, task["name"])
    properties = show_units([service_unit, sim_unit])
    if not _exists(properties.get(service_unit, {})):
        raise HelperError("unit_not_found", f"{service_unit} is not loaded in systemd")
    if _is_running(properties.get(service_unit)) or _is_running(properties.get(sim_unit)):
        raise HelperError("busy", f"task {task['name']!r} of {tool!r} is already running")
    return properties


def _checked(result: subprocess.CompletedProcess, what: str) -> None:
    if result.returncode != 0:
        detail = (result.stderr or result.stdout).strip() or f"exit status {result.returncode}"
        raise HelperError("command_failed", f"{what} failed: {detail}")


def action_run(policy: Policy, tool: str, task_name: str) -> dict[str, Any]:
    _require_action(policy, "run")
    task = find_task(load_tool(policy, tool), task_name)
    _check_not_running(tool, task)
    unit = task["service_unit"]
    _checked(run_command([_binary("systemctl"), "start", "--no-block", "--", unit]), "systemctl start")
    return {"ok": True, "unit": unit, "simulated": False, "requested_at": _utc_now()}


def parse_exec_start_argv(value: str) -> list[str] | None:
    """Extract argv from the first command of systemctl's ExecStart property."""
    match = re.search(r"argv\[\]=(.*?) ;", value)
    if not match:
        return None
    return match.group(1).split()


def _service_properties(unit: str) -> dict[str, str]:
    names = ["ExecStart", *COPIED_SERVICE_PROPERTIES]
    result = run_command([_binary("systemctl"), "show", f"--property={','.join(names)}", "--", unit])
    _checked(result, "systemctl show")
    return dict(line.split("=", 1) for line in result.stdout.splitlines() if "=" in line)


def build_simulation_command(
    tool_info: dict[str, Any], task: dict[str, Any], service_props: dict[str, str], systemd_run: str
) -> list[str]:
    tool = tool_info["name"]
    argv = parse_exec_start_argv(service_props.get("ExecStart", ""))
    expected_bin = str(Path(tool_info["root"]) / "bin" / tool)
    if (
        not argv
        or len(argv) != 3
        or os.path.realpath(argv[0]) != os.path.realpath(expected_bin)
        or argv[1:] != ["ejecutar", task["name"]]
    ):
        raise HelperError(
            "unexpected_exec_start",
            f"{task['service_unit']} does not run '{expected_bin} ejecutar {task['name']}'",
        )
    command = [
        systemd_run,
        "--no-block",
        "--collect",
        "--quiet",
        f"--unit={simulation_unit(tool, task['name'])}",
        f"--description={tool}: {task['name']} (simulation requested through ha4linux)",
        "--property=Type=oneshot",
        f"--property=SuccessExitStatus={SUCCESS_EXIT_STATUS}",
    ]
    for name, pattern in COPIED_SERVICE_PROPERTIES.items():
        value = (service_props.get(name) or "").strip()
        if not value or not pattern.match(value):
            continue
        target = "TimeoutStartSec" if name == "TimeoutStartUSec" else name
        command.append(f"--property={target}={value}")
    command.extend(["--", argv[0], "ejecutar", task["name"], "--simular"])
    return command


def action_simulate(policy: Policy, tool: str, task_name: str) -> dict[str, Any]:
    _require_action(policy, "simulate")
    tool_info = load_tool(policy, tool)
    task = find_task(tool_info, task_name)
    if task["simulation"] == "none":
        raise HelperError("not_simulable", f"task {task_name!r} of {tool!r} cannot be simulated")
    _check_not_running(tool, task)
    command = build_simulation_command(
        tool_info, task, _service_properties(task["service_unit"]), _binary("systemd-run")
    )
    _checked(run_command(command), "systemd-run")
    return {
        "ok": True,
        "unit": simulation_unit(tool, task_name),
        "simulated": True,
        "simulation": task["simulation"],
        "requested_at": _utc_now(),
    }


def action_schedule(policy: Policy, tool: str, task_name: str, enable: bool) -> dict[str, Any]:
    action = "enable_schedule" if enable else "disable_schedule"
    _require_action(policy, action)
    task = find_task(load_tool(policy, tool), task_name)
    timer = task["timer_unit"]
    if not timer:
        raise HelperError("no_schedule", f"task {task_name!r} of {tool!r} declares no timer")
    before = show_units([timer]).get(timer, {})
    if not _exists(before):
        raise HelperError("unit_not_found", f"{timer} is not loaded in systemd")
    verb = "enable" if enable else "disable"
    _checked(run_command([_binary("systemctl"), verb, "--now", "--", timer]), f"systemctl {verb}")
    after = show_units([timer]).get(timer, {})
    return {
        "ok": True,
        "unit": timer,
        "previous": timer_view(timer, before),
        "schedule": timer_view(timer, after),
    }


def trim_log_lines(lines: list[str], max_bytes: int) -> tuple[list[str], bool]:
    """Keep the newest lines that fit in max_bytes (UTF-8, one newline per line)."""
    kept: list[str] = []
    total = 0
    for line in reversed(lines):
        size = len(line.encode("utf-8")) + 1
        if total + size > max_bytes:
            return list(reversed(kept)), True
        kept.append(line)
        total += size
    return list(reversed(kept)), False


def action_logs(policy: Policy, tool: str, task_name: str, lines_arg: str) -> dict[str, Any]:
    _require_action(policy, "logs")
    task = find_task(load_tool(policy, tool), task_name)
    if not re.match(r"^\d{1,5}$", lines_arg):
        raise HelperError("invalid_argument", "lines must be a positive integer")
    requested = int(lines_arg)
    if requested < 1:
        raise HelperError("invalid_argument", "lines must be a positive integer")
    lines = min(requested, policy.logs_max_lines)
    units = [task["service_unit"], simulation_unit(tool, task_name)]
    command = [_binary("journalctl"), "--no-pager", "--quiet", "-o", "short-iso", "-n", str(lines)]
    for unit in units:
        command.extend(["-u", unit])
    result = run_command(command)
    _checked(result, "journalctl")
    raw_lines = [line for line in result.stdout.splitlines() if line.strip()]
    kept, truncated = trim_log_lines(raw_lines, policy.logs_max_bytes)
    return {
        "ok": True,
        "units": units,
        "requested_lines": requested,
        "max_lines": policy.logs_max_lines,
        "max_bytes": policy.logs_max_bytes,
        "truncated": truncated or requested > lines,
        "lines": kept,
    }


def dispatch(argv: list[str], policy: Policy) -> dict[str, Any]:
    if not argv or argv[0] not in VERBS:
        raise HelperError("invalid_argument", f"verb must be one of: {', '.join(VERBS)}")
    verb, args = argv[0], argv[1:]
    if verb == "inventory":
        if len(args) > 1:
            raise HelperError("invalid_argument", "usage: inventory [<tool>]")
        if args and not NAME_RE.match(args[0]):
            raise HelperError("invalid_argument", "invalid tool name")
        return inventory(policy, args[0] if args else None)
    if verb == "logs":
        if len(args) != 3:
            raise HelperError("invalid_argument", "usage: logs <tool> <task> <lines>")
        return action_logs(policy, args[0], args[1], args[2])
    if len(args) != 2:
        raise HelperError("invalid_argument", f"usage: {verb} <tool> <task>")
    tool, task = args
    if verb == "run":
        return action_run(policy, tool, task)
    if verb == "simulate":
        return action_simulate(policy, tool, task)
    return action_schedule(policy, tool, task, enable=(verb == "enable-schedule"))


def main(argv: list[str]) -> int:
    try:
        if os.geteuid() != 0:
            raise HelperError("not_root", "this helper must run as root (through sudo -n)")
        payload = dispatch(argv, load_policy())
    except HelperError as exc:
        payload = {"ok": False, "code": exc.code, "error": exc.message, **exc.extra}
    except Exception as exc:  # noqa: BLE001 - never leak a traceback to the caller
        payload = {"ok": False, "code": "helper_failed", "error": f"{type(exc).__name__}: {exc}"}
    sys.stdout.write(json.dumps(payload, ensure_ascii=False) + "\n")
    return 0 if payload.get("ok") else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
