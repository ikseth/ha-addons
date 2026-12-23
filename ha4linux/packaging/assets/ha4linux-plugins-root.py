#!/usr/bin/env python3
"""Root helper for ha4 plugins (contract 1, see docs/ha4/PLUGINS.md).

A plugin is a directory ``<PLUGINS_DIR>/<name>/`` with a manifest
(``ha4-plugin.yaml``) and executables that print one JSON document. The agent
never runs a plugin itself: it calls this helper through ``sudo -n``.

Security model:

- Only a fixed verb and validated names are accepted; the policy (enabled
  flags, allowed plugins, privileged plugins, allowed actions) is read from the
  root-owned agent configuration, never from the caller or the environment.
- Before every run the plugin tree is checked: the directory, every file in it
  and every parent directory up to ``/`` must belong to root and must not be
  writable by group or others; no symbolic links, no setuid/setgid files.
- Commands are the fixed argument lists of the manifest, relative to the plugin
  directory, run without a shell, with a clean environment, ``stdin`` closed, a
  time limit (the whole process group is killed) and an output limit.
- Sensors run as an unprivileged user (``ha4plugin`` by default), unless the
  manifest declares ``privileged: true`` *and* the configuration lists the plugin
  in ``modules.plugins.privileged``. Actions run as root and only if the
  configuration allows that action of that plugin. Actions take no parameters.

Output: one JSON document on stdout. Exit code 0 when ``ok`` is true, 1 otherwise.
"""

from __future__ import annotations

import json
import os
import pwd
import re
import selectors
import signal
import stat
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

CONFIG_FILE = Path("/etc/ha4linux/config.json")
PLUGINS_DIR = Path("/etc/ha4linux/plugins.d")
PLUGINS_CONF_DIR = Path("/etc/ha4linux/plugins.conf.d")
MANIFEST_NAME = "ha4-plugin.yaml"
CONTRACT = 1
PLATFORM = "linux"
DEFAULT_PLUGIN_USER = "ha4plugin"
# Owner every plugin file and parent directory must have. Tests override it.
TRUSTED_UID = 0
# Parent directories are checked up to (and including) this one. Tests override it.
PARENTS_STOP = Path("/")

NAME_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,62}$")
SENSOR_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,62}$")
INSTANCE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:@/+-]{0,63}$")
DURATION_RE = re.compile(r"^(\d{1,6})\s*([smhd]?)$")

STATES = ("ok", "up", "mark", "check", "fail", "down")
TARGET_KINDS = ("host", "device")

SENSOR_TIMEOUT_DEFAULT = 10
SENSOR_TIMEOUT_MAX = 30
ACTION_TIMEOUT_DEFAULT = 60
ACTION_TIMEOUT_MAX = 300
INTERVAL_DEFAULT = 60
INTERVAL_MIN = 10
INTERVAL_MAX = 86400
OUTPUT_MAX_DEFAULT = 65536
OUTPUT_MAX_MIN = 4096
OUTPUT_MAX_HARD = 262144
STDERR_KEEP = 2048
MAX_MANIFEST_BYTES = 65536
MAX_PLUGIN_FILES = 512
MAX_READINGS = 500
MAX_METRICS = 50
MAX_TEXT = 512
MAX_SENSORS = 100
MAX_ACTIONS = 50
KILL_GRACE_SECONDS = 2


class HelperError(Exception):
    """Failure of the request itself (helper ``ok: false``)."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


class PluginError(Exception):
    """Failure of one plugin; the request succeeds and the plugin shows the error."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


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
        module = _nested(config, "modules", "plugins") or {}
        actuator = _nested(config, "actuators", "plugins") or {}
        if not isinstance(module, dict):
            module = {}
        if not isinstance(actuator, dict):
            actuator = {}

        self.readonly = _as_bool(config.get("readonly_mode"), False)
        self.module_enabled = _as_bool(module.get("enabled"), False)
        self.actuator_enabled = _as_bool(actuator.get("enabled"), False) and not self.readonly
        allowed = _as_list(module.get("allowed"))
        self.allow_all = "*" in allowed
        self.allowed = [name for name in allowed if NAME_RE.match(name)]
        self.privileged = [name for name in _as_list(module.get("privileged")) if NAME_RE.match(name)]
        user = str(module.get("user") or DEFAULT_PLUGIN_USER).strip()
        self.user = user if NAME_RE.match(user) else DEFAULT_PLUGIN_USER
        self.max_output_bytes = _as_int(
            module.get("max_output_bytes"), OUTPUT_MAX_DEFAULT, OUTPUT_MAX_MIN, OUTPUT_MAX_HARD
        )
        self.allowed_actions: dict[str, list[str]] = {}
        raw_actions = actuator.get("allowed_actions")
        if isinstance(raw_actions, dict):
            for plugin, actions in raw_actions.items():
                if isinstance(plugin, str) and NAME_RE.match(plugin):
                    self.allowed_actions[plugin] = [a for a in _as_list(actions) if NAME_RE.match(a)]

    def is_allowed(self, name: str) -> bool:
        return self.allow_all or name in self.allowed

    def action_allowed(self, plugin: str, action: str) -> bool:
        return self.actuator_enabled and action in self.allowed_actions.get(plugin, [])

    def describe(self) -> dict[str, Any]:
        return {
            "module_enabled": self.module_enabled,
            "actuator_enabled": self.actuator_enabled,
            "readonly_mode": self.readonly,
            "allowed": ["*"] if self.allow_all else list(self.allowed),
            "privileged": list(self.privileged),
            "user": self.user,
            "max_output_bytes": self.max_output_bytes,
            "allowed_actions": dict(self.allowed_actions) if self.actuator_enabled else {},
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


# ------------------------------------------------------------------------- security


def _check_owner_mode(path: Path, st: os.stat_result) -> None:
    if st.st_uid != TRUSTED_UID:
        raise PluginError("insecure", f"{path} is not owned by root")
    if st.st_mode & 0o022:
        raise PluginError("insecure", f"{path} is writable by group or others")


def check_parents(path: Path) -> None:
    """Every directory above ``path`` up to PARENTS_STOP must be root-owned and not writable by others."""
    current = path.parent
    stop = PARENTS_STOP
    while True:
        try:
            st = os.lstat(current)
        except OSError as exc:
            raise PluginError("insecure", f"cannot inspect {current}: {exc}") from exc
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
            raise PluginError("insecure", f"{current} is not a real directory")
        _check_owner_mode(current, st)
        if current == stop or current == current.parent:
            return
        current = current.parent


def check_tree(root: Path) -> None:
    """The plugin directory and everything in it: root-owned, not group/world-writable, no links."""
    try:
        st = os.lstat(root)
    except FileNotFoundError as exc:
        raise PluginError("not_found", f"{root} does not exist") from exc
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
        raise PluginError("insecure", f"{root} is not a real directory")
    check_parents(root)
    _check_owner_mode(root, st)
    count = 0
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        for name in [*dirnames, *filenames]:
            count += 1
            if count > MAX_PLUGIN_FILES:
                raise PluginError("insecure", f"{root} has more than {MAX_PLUGIN_FILES} entries")
            entry = Path(dirpath) / name
            est = os.lstat(entry)
            if stat.S_ISLNK(est.st_mode):
                raise PluginError("insecure", f"{entry} is a symbolic link")
            if not (stat.S_ISDIR(est.st_mode) or stat.S_ISREG(est.st_mode)):
                raise PluginError("insecure", f"{entry} is not a regular file or directory")
            if est.st_mode & (stat.S_ISUID | stat.S_ISGID):
                raise PluginError("insecure", f"{entry} has the setuid or setgid bit")
            _check_owner_mode(entry, est)


def check_config_file(path: Path) -> None:
    st = os.lstat(path)
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
        raise PluginError("insecure", f"{path} is not a regular file")
    _check_owner_mode(path, st)
    check_parents(path)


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
        raise PluginError("manifest_invalid", f"invalid YAML: {exc}") from exc


def parse_duration(value: Any, default: int, minimum: int, maximum: int, field: str) -> int:
    if value is None:
        return default
    if isinstance(value, bool):
        raise PluginError("manifest_invalid", f"{field}: invalid duration {value!r}")
    if isinstance(value, int):
        seconds = value
    else:
        match = DURATION_RE.match(str(value).strip())
        if not match:
            raise PluginError("manifest_invalid", f"{field}: invalid duration {value!r}")
        seconds = int(match.group(1)) * {"": 1, "s": 1, "m": 60, "h": 3600, "d": 86400}[match.group(2)]
    if seconds < minimum:
        raise PluginError("manifest_invalid", f"{field}: {seconds} s is below {minimum} s")
    return min(seconds, maximum)


def _text(value: Any, limit: int = MAX_TEXT) -> str:
    return str(value or "")[:limit]


def parse_command(root: Path, value: Any, field: str) -> list[str]:
    if not isinstance(value, list) or not value or not all(isinstance(i, str) and i for i in value):
        raise PluginError("manifest_invalid", f"{field}: command must be a non-empty list of strings")
    if len(value) > 32 or any(len(item) > 256 or "\x00" in item for item in value):
        raise PluginError("manifest_invalid", f"{field}: command too long")
    program = value[0]
    if program.startswith("/"):
        raise PluginError("manifest_invalid", f"{field}: the program must be relative to the plugin directory")
    resolved = (root / program).resolve()
    try:
        resolved.relative_to(root.resolve())
    except ValueError as exc:
        raise PluginError("manifest_invalid", f"{field}: {program!r} is outside the plugin directory") from exc
    return [str(resolved), *value[1:]]


def parse_manifest(name: str, root: Path) -> dict[str, Any]:
    """Normalised manifest of a plugin; raises PluginError when it is unusable."""
    manifest_path = root / MANIFEST_NAME
    try:
        st = os.lstat(manifest_path)
    except FileNotFoundError as exc:
        raise PluginError("manifest_invalid", f"{MANIFEST_NAME} not found") from exc
    if st.st_size > MAX_MANIFEST_BYTES:
        raise PluginError("manifest_invalid", f"{MANIFEST_NAME} is too large")
    try:
        data = _load_yaml(manifest_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError) as exc:
        raise PluginError("manifest_invalid", f"cannot read {MANIFEST_NAME}: {exc}") from exc
    if not isinstance(data, dict):
        raise PluginError("manifest_invalid", "manifest must be a mapping")
    if data.get("contract") != CONTRACT:
        raise PluginError("manifest_invalid", f"unsupported contract {data.get('contract')!r}")
    if data.get("name") != name:
        raise PluginError("manifest_invalid", f"manifest name {data.get('name')!r} does not match {name!r}")

    platforms = _as_list(data.get("platforms")) or [PLATFORM]
    if PLATFORM not in platforms:
        raise PluginError("manifest_invalid", f"plugin does not declare platform {PLATFORM!r}")

    target_raw = data.get("target") or {"kind": "host"}
    if not isinstance(target_raw, dict) or target_raw.get("kind", "host") not in TARGET_KINDS:
        raise PluginError("manifest_invalid", "target.kind must be 'host' or 'device'")
    target = {"kind": target_raw.get("kind", "host")}
    if target["kind"] == "device":
        target["device_type"] = _text(target_raw.get("device_type"), 64) or None

    sensors: list[dict[str, Any]] = []
    raw_sensors = data.get("sensors") or []
    if not isinstance(raw_sensors, list) or len(raw_sensors) > MAX_SENSORS:
        raise PluginError("manifest_invalid", "sensors must be a list")
    for raw in raw_sensors:
        if not isinstance(raw, dict) or not isinstance(raw.get("name"), str) or not SENSOR_RE.match(raw["name"]):
            raise PluginError("manifest_invalid", f"invalid sensor {raw!r}")
        if any(s["name"] == raw["name"] for s in sensors):
            raise PluginError("manifest_invalid", f"duplicated sensor {raw['name']!r}")
        sensors.append(
            {
                "name": raw["name"],
                "description": _text(raw.get("description")),
                "unit": _text(raw.get("unit"), 16) or None,
            }
        )

    collect = None
    if data.get("collect") is not None:
        raw_collect = data["collect"]
        if not isinstance(raw_collect, dict):
            raise PluginError("manifest_invalid", "collect must be a mapping")
        collect = {
            "command": parse_command(root, raw_collect.get("command"), "collect"),
            "interval": parse_duration(raw_collect.get("interval"), INTERVAL_DEFAULT, INTERVAL_MIN, INTERVAL_MAX, "collect.interval"),
            "timeout": parse_duration(raw_collect.get("timeout"), SENSOR_TIMEOUT_DEFAULT, 1, SENSOR_TIMEOUT_MAX, "collect.timeout"),
        }
    if sensors and collect is None:
        raise PluginError("manifest_invalid", "sensors are declared but there is no collect command")

    actions: list[dict[str, Any]] = []
    raw_actions = data.get("actions") or []
    if not isinstance(raw_actions, list) or len(raw_actions) > MAX_ACTIONS:
        raise PluginError("manifest_invalid", "actions must be a list")
    for raw in raw_actions:
        if not isinstance(raw, dict) or not isinstance(raw.get("name"), str) or not NAME_RE.match(raw["name"]):
            raise PluginError("manifest_invalid", f"invalid action {raw!r}")
        if any(a["name"] == raw["name"] for a in actions):
            raise PluginError("manifest_invalid", f"duplicated action {raw['name']!r}")
        if raw.get("params") not in (None, [], {}):
            raise PluginError("manifest_invalid", f"action {raw['name']!r}: parameters are not supported in contract 1")
        actions.append(
            {
                "name": raw["name"],
                "description": _text(raw.get("description")),
                "command": parse_command(root, raw.get("command"), f"action {raw['name']}"),
                "modifies": _as_bool(raw.get("modifies"), True),
                "simulable": _as_bool(raw.get("simulable"), False),
                "timeout": parse_duration(raw.get("timeout"), ACTION_TIMEOUT_DEFAULT, 1, ACTION_TIMEOUT_MAX, f"action {raw['name']}.timeout"),
            }
        )

    return {
        "name": name,
        "kind": "exec",
        "version": _text(data.get("version"), 64) or None,
        "description": _text(data.get("description")),
        "platforms": platforms,
        "target": target,
        "privileged": _as_bool(data.get("privileged"), False),
        "collect": collect,
        "sensors": sensors,
        "actions": actions,
    }


def load_plugin(name: str) -> dict[str, Any]:
    """Check the tree and parse the manifest. Raises PluginError."""
    if not NAME_RE.match(name):
        raise PluginError("invalid_name", f"invalid plugin name {name!r}")
    root = PLUGINS_DIR / name
    check_tree(root)
    return parse_manifest(name, root)


def plugin_names(policy: Policy) -> list[str]:
    names = set(policy.allowed)
    if policy.allow_all:
        try:
            names.update(entry.name for entry in PLUGINS_DIR.iterdir() if NAME_RE.match(entry.name))
        except FileNotFoundError:
            pass
    return sorted(names)


def public_manifest(manifest: dict[str, Any], policy: Policy) -> dict[str, Any]:
    """Manifest as published by the API: without command lines, with the policy applied."""
    collect = manifest["collect"]
    return {
        "name": manifest["name"],
        "kind": manifest["kind"],
        "version": manifest["version"],
        "description": manifest["description"],
        "target": manifest["target"],
        "privileged": manifest["privileged"],
        "privileged_allowed": manifest["name"] in policy.privileged,
        "collect": {"interval": collect["interval"], "timeout": collect["timeout"]} if collect else None,
        "sensors": manifest["sensors"],
        "actions": [
            {
                "name": action["name"],
                "description": action["description"],
                "modifies": action["modifies"],
                "simulable": action["simulable"],
                "timeout": action["timeout"],
                "allowed": policy.action_allowed(manifest["name"], action["name"]),
            }
            for action in manifest["actions"]
        ],
    }


# ------------------------------------------------------------------------ execution


def _utc_now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def plugin_env(name: str, root: Path, simulate: bool | None = None) -> dict[str, str]:
    env = {
        "PATH": "/usr/sbin:/usr/bin:/sbin:/bin",
        "LC_ALL": "C.UTF-8",
        "LANG": "C.UTF-8",
        "TZ": "UTC",
        "HOME": "/",
        "HA4_PLUGIN_CONTRACT": str(CONTRACT),
        "HA4_PLUGIN_NAME": name,
        "HA4_PLUGIN_DIR": str(root),
        "HA4_PLUGIN_PLATFORM": PLATFORM,
    }
    config_file = PLUGINS_CONF_DIR / f"{name}.json"
    if config_file.exists():
        check_config_file(config_file)
        env["HA4_PLUGIN_CONFIG"] = str(config_file)
    if simulate is not None:
        env["HA4_PLUGIN_SIMULATE"] = "1" if simulate else "0"
    return env


def _kill_group(process: subprocess.Popen) -> None:
    for sig in (signal.SIGTERM, signal.SIGKILL):
        try:
            os.killpg(process.pid, sig)
        except ProcessLookupError:
            return
        try:
            process.wait(timeout=KILL_GRACE_SECONDS)
            return
        except subprocess.TimeoutExpired:
            continue


def run_limited(
    argv: list[str],
    cwd: Path,
    env: dict[str, str],
    timeout: int,
    max_bytes: int,
    user: str | None = None,
) -> dict[str, Any]:
    """Run argv without a shell; stop it on timeout or when stdout exceeds max_bytes.

    ``user``: run as that account (requires root). ``None`` keeps the caller's identity.
    """
    kwargs: dict[str, Any] = {}
    if user is not None:
        try:
            account = pwd.getpwnam(user)
        except KeyError as exc:
            raise PluginError("user_missing", f"plugin user {user!r} does not exist") from exc
        if account.pw_uid == 0:
            raise PluginError("insecure", f"plugin user {user!r} must not be root")
        kwargs.update(user=account.pw_uid, group=account.pw_gid, extra_groups=[])
    started = time.monotonic()
    try:
        process = subprocess.Popen(
            argv,
            cwd=str(cwd),
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            start_new_session=True,
            close_fds=True,
            **kwargs,
        )
    except OSError as exc:
        raise PluginError("exec_failed", f"cannot run {Path(argv[0]).name}: {exc}") from exc

    stdout = bytearray()
    stderr = bytearray()
    outcome = None
    selector = selectors.DefaultSelector()
    selector.register(process.stdout, selectors.EVENT_READ, "out")
    selector.register(process.stderr, selectors.EVENT_READ, "err")
    deadline = started + timeout
    try:
        while selector.get_map():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                outcome = "timeout"
                break
            for key, _ in selector.select(timeout=min(remaining, 0.5)):
                chunk = os.read(key.fileobj.fileno(), 65536)
                if not chunk:
                    selector.unregister(key.fileobj)
                    continue
                if key.data == "out":
                    stdout.extend(chunk)
                    if len(stdout) > max_bytes:
                        outcome = "output_too_large"
                        break
                elif len(stderr) < STDERR_KEEP:
                    stderr.extend(chunk[: STDERR_KEEP - len(stderr)])
            if outcome:
                break
        if outcome:
            _kill_group(process)
        else:
            try:
                process.wait(timeout=max(deadline - time.monotonic(), 0.1))
            except subprocess.TimeoutExpired:
                outcome = "timeout"
                _kill_group(process)
    finally:
        selector.close()
        process.stdout.close()
        process.stderr.close()
        if process.poll() is None:
            _kill_group(process)
    return {
        "outcome": outcome or "exited",
        "exit_status": process.returncode,
        "stdout": bytes(stdout),
        "stderr": bytes(stderr).decode("utf-8", errors="replace").strip(),
        "duration_ms": int((time.monotonic() - started) * 1000),
    }


def _parse_output(run: dict[str, Any], timeout: int, max_bytes: int) -> Any:
    if run["outcome"] == "timeout":
        raise PluginError("timeout", f"plugin did not finish within {timeout} s")
    if run["outcome"] == "output_too_large":
        raise PluginError("output_too_large", f"plugin printed more than {max_bytes} bytes")
    if run["exit_status"] != 0:
        detail = run["stderr"].splitlines()[-1] if run["stderr"] else ""
        raise PluginError("plugin_failed", f"exit status {run['exit_status']}" + (f": {detail}" if detail else ""))
    try:
        return json.loads(run["stdout"].decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise PluginError("invalid_output", f"output is not one JSON document: {exc}") from exc


def _scalar(value: Any) -> bool:
    return value is None or isinstance(value, (bool, int, float)) or (isinstance(value, str) and len(value) <= MAX_TEXT)


def normalize_readings(manifest: dict[str, Any], payload: Any) -> tuple[list[dict[str, Any]], list[str]]:
    """Validate the collect output. Returns the readings and the problems found."""
    if not isinstance(payload, dict) or payload.get("contract") != CONTRACT:
        raise PluginError("invalid_output", f"output must be an object with contract {CONTRACT}")
    raw_readings = payload.get("readings")
    if not isinstance(raw_readings, list):
        raise PluginError("invalid_output", "output must have a 'readings' list")
    declared = {sensor["name"]: sensor for sensor in manifest["sensors"]}
    readings: list[dict[str, Any]] = []
    problems: list[str] = []
    seen: set[tuple[str, str | None]] = set()
    for index, raw in enumerate(raw_readings[:MAX_READINGS]):
        if not isinstance(raw, dict):
            problems.append(f"reading {index}: not an object")
            continue
        sensor = raw.get("sensor")
        if sensor not in declared:
            problems.append(f"reading {index}: sensor {sensor!r} is not declared")
            continue
        instance = raw.get("instance")
        if instance is not None and (not isinstance(instance, str) or not INSTANCE_RE.match(instance)):
            problems.append(f"reading {index}: invalid instance {instance!r}")
            continue
        if (sensor, instance) in seen:
            problems.append(f"reading {index}: duplicated {sensor}/{instance}")
            continue
        seen.add((sensor, instance))
        status = raw.get("status")
        reading: dict[str, Any] = {
            "sensor": sensor,
            "instance": instance,
            "status": status,
            "value": raw.get("value"),
            "unit": declared[sensor]["unit"],
            "summary": _text(raw.get("summary")) or None,
            "metrics": {},
        }
        if status not in STATES:
            problems.append(f"reading {index}: invalid status {status!r}")
            reading["status"] = "error"
        if not _scalar(reading["value"]):
            problems.append(f"reading {index}: value must be a number, a short string, a boolean or null")
            reading["value"] = None
        metrics = raw.get("metrics")
        if isinstance(metrics, dict):
            for key, value in list(metrics.items())[:MAX_METRICS]:
                if isinstance(key, str) and SENSOR_RE.match(key) and _scalar(value):
                    reading["metrics"][key] = value
        readings.append(reading)
    if len(raw_readings) > MAX_READINGS:
        problems.append(f"only the first {MAX_READINGS} readings are kept")
    return readings, problems


def sensor_user(policy: Policy, manifest: dict[str, Any]) -> str | None:
    """Account the collect command runs as; ``None`` means root."""
    if manifest["privileged"]:
        if manifest["name"] not in policy.privileged:
            raise PluginError(
                "privileged_not_allowed",
                "the plugin declares privileged: true but modules.plugins.privileged does not list it",
            )
        return None
    return policy.user


def collect(policy: Policy, name: str) -> dict[str, Any]:
    if not policy.module_enabled:
        raise HelperError("disabled", "plugins module is disabled in the configuration")
    if not NAME_RE.match(name):
        raise HelperError("invalid_argument", "invalid plugin name")
    if not policy.is_allowed(name):
        raise HelperError("plugin_not_allowed", f"plugin {name!r} is not allowed")
    view: dict[str, Any] = {
        "name": name,
        "kind": "exec",
        "status": "error",
        "error": None,
        "readings": [],
        "problems": [],
        "collected_at": _utc_now(),
        "duration_ms": None,
    }
    try:
        manifest = load_plugin(name)
        view["version"] = manifest["version"]
        if manifest["collect"] is None:
            view["status"] = "ok"
            return {"ok": True, "plugin": view}
        user = sensor_user(policy, manifest)
        root = PLUGINS_DIR / name
        if os.geteuid() != 0:
            user = None  # only root can switch accounts (tests, development)
        run = run_limited(
            manifest["collect"]["command"],
            root,
            plugin_env(name, root),
            manifest["collect"]["timeout"],
            policy.max_output_bytes,
            user=user,
        )
        view["duration_ms"] = run["duration_ms"]
        payload = _parse_output(run, manifest["collect"]["timeout"], policy.max_output_bytes)
        view["readings"], view["problems"] = normalize_readings(manifest, payload)
        view["status"] = "ok"
    except PluginError as exc:
        view["error"] = {"code": exc.code, "message": exc.message}
    return {"ok": True, "plugin": view}


def invoke(policy: Policy, name: str, action_name: str, simulate: bool) -> dict[str, Any]:
    if not policy.actuator_enabled:
        raise HelperError("disabled", "plugins actuator is disabled in the configuration")
    if not NAME_RE.match(name) or not NAME_RE.match(action_name):
        raise HelperError("invalid_argument", "invalid plugin or action name")
    if not policy.is_allowed(name):
        raise HelperError("plugin_not_allowed", f"plugin {name!r} is not allowed")
    if not policy.action_allowed(name, action_name):
        raise HelperError("action_not_allowed", f"action {action_name!r} of {name!r} is not allowed")
    base = {"plugin": name, "action": action_name, "simulated": simulate, "requested_at": _utc_now()}
    try:
        manifest = load_plugin(name)
        action = next((a for a in manifest["actions"] if a["name"] == action_name), None)
        if action is None:
            raise PluginError("action_not_found", f"plugin {name!r} does not declare {action_name!r}")
        if simulate and not action["simulable"]:
            raise PluginError("not_simulable", f"action {action_name!r} cannot be simulated")
        root = PLUGINS_DIR / name
        argv = [*action["command"], *(["--simulate"] if simulate else [])]
        run = run_limited(argv, root, plugin_env(name, root, simulate), action["timeout"], policy.max_output_bytes)
        payload = _parse_output(run, action["timeout"], policy.max_output_bytes)
        if not isinstance(payload, dict) or not isinstance(payload.get("ok"), bool):
            raise PluginError("invalid_output", "action output must be an object with a boolean 'ok'")
        result = {
            **base,
            "ok": payload["ok"],
            "summary": _text(payload.get("summary")) or None,
            "data": payload.get("data") if isinstance(payload.get("data"), dict) else {},
            "duration_ms": run["duration_ms"],
        }
        if not payload["ok"]:
            result["code"] = "action_failed"
            result["error"] = result["summary"] or "the action reported a failure"
        return result
    except PluginError as exc:
        return {**base, "ok": False, "code": exc.code, "error": exc.message}


def inventory(policy: Policy) -> dict[str, Any]:
    if not policy.module_enabled and not policy.actuator_enabled:
        raise HelperError("disabled", "plugins module is disabled in the configuration")
    plugins: list[dict[str, Any]] = []
    invalid: list[dict[str, str]] = []
    for name in plugin_names(policy):
        try:
            plugins.append(public_manifest(load_plugin(name), policy))
        except PluginError as exc:
            invalid.append({"name": name, "code": exc.code, "reason": exc.message})
    return {
        "ok": True,
        "contract": CONTRACT,
        "refreshed_at": _utc_now(),
        "plugins": plugins,
        "invalid": invalid,
        "policy": policy.describe(),
    }


def dispatch(argv: list[str], policy: Policy) -> dict[str, Any]:
    if not argv:
        raise HelperError("invalid_argument", "usage: inventory | collect <plugin> | invoke <plugin> <action> [--simulate]")
    verb, args = argv[0], argv[1:]
    if verb == "inventory" and not args:
        return inventory(policy)
    if verb == "collect" and len(args) == 1:
        return collect(policy, args[0])
    if verb == "invoke" and len(args) in (2, 3):
        if len(args) == 3 and args[2] != "--simulate":
            raise HelperError("invalid_argument", "usage: invoke <plugin> <action> [--simulate]")
        return invoke(policy, args[0], args[1], simulate=len(args) == 3)
    raise HelperError("invalid_argument", "usage: inventory | collect <plugin> | invoke <plugin> <action> [--simulate]")


def main(argv: list[str]) -> int:
    try:
        if os.geteuid() != 0:
            raise HelperError("not_root", "this helper must run as root (through sudo -n)")
        payload = dispatch(argv, load_policy())
    except HelperError as exc:
        payload = {"ok": False, "code": exc.code, "error": exc.message}
    except Exception as exc:  # noqa: BLE001 - never leak a traceback to the caller
        payload = {"ok": False, "code": "helper_failed", "error": f"{type(exc).__name__}: {exc}"}
    sys.stdout.write(json.dumps(payload, ensure_ascii=False) + "\n")
    return 0 if payload.get("ok") else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
