"""Agent side of ha4 plugins (contract 1, docs/ha4/PLUGINS.md).

Two kinds of plugin share one view:

- ``exec``: a directory with ``ha4-plugin.yaml``. Inventory, collection and
  actions go through the root helper ``ha4linux-plugins-root.py``.
- ``tool``: a tool described by ``herramienta.yaml`` (the ``tools`` module of
  0.5.19). Its inventory comes from the tools client and its actions go through
  the ``tool_manager`` actuator, so the existing policy applies unchanged.

``view()`` never waits for a plugin: it serves the last results and schedules
the inventory refresh and the collections that are due in background.
"""

from __future__ import annotations

import logging
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Callable, Optional

from app.core.root_helper import helper_available, run_helper

LOGGER = logging.getLogger(__name__)

CONTRACT = 1
HELPER_PATH = Path("/opt/ha4linux/ha4linux-plugins-root.py")
INVENTORY_TIMEOUT_SECONDS = 60
COLLECT_TIMEOUT_SECONDS = 60
INVOKE_TIMEOUT_SECONDS = 330
MAX_PARALLEL_COLLECTS = 4
STATES = ("ok", "up", "mark", "check", "fail", "down")
PROBLEM_STATES = {"fail", "down", "error"}
ATTENTION_STATES = {"mark", "check"}
TOOL_VERBS = ("run", "enable_schedule", "disable_schedule", "logs")


class PluginsHelperUnavailable(RuntimeError):
    pass


# ---------------------------------------------------------------- tools as plugins


def tool_task_status(task: dict[str, Any]) -> str:
    """Common state of one task of a tool."""
    if not task.get("valid", True):
        return "error"
    if task.get("running") or task.get("simulation_running"):
        return "check"
    service = task.get("service") or {}
    state = task.get("state") if isinstance(task.get("state"), dict) else {}
    result = state.get("resultado")
    if service.get("active_state") == "failed" or result == "fallo":
        return "fail"
    if result == "ok":
        return "ok"
    if result in {"omitido", "ocupado"}:
        return "mark"
    return "check"


def service_status(service: dict[str, Any]) -> str:
    """Common state of a permanent service of a tool."""
    if not service.get("valid", True):
        return "error"
    unit = service.get("service") or {}
    state = unit.get("active_state")
    if not unit.get("exists"):
        return "down"
    if state == "failed":
        return "fail"
    if state == "active":
        return "up"
    return "check" if state in {"activating", "reloading", "deactivating"} else "down"


def _scalar_metrics(raw: Any) -> dict[str, Any]:
    if not isinstance(raw, dict):
        return {}
    return {
        str(key): value
        for key, value in list(raw.items())[:50]
        if value is None or isinstance(value, (bool, int, float)) or (isinstance(value, str) and len(value) <= 512)
    }


def _confirmation(item: dict[str, Any]) -> dict[str, Any]:
    """What a client must do or say before asking for a task or an order."""
    return {"simulate_first": bool(item.get("simulate_first")), "notice": item.get("notice")}


def tool_as_plugin(tool: dict[str, Any], refreshed_at: Optional[str], allowed_verbs: list[str]) -> dict[str, Any]:
    """Map one entry of the tools inventory to the common plugin view."""
    readings: list[dict[str, Any]] = []
    actions: list[dict[str, Any]] = []
    for task in tool.get("tasks", []):
        state = task.get("state") if isinstance(task.get("state"), dict) else {}
        readings.append(
            {
                "sensor": "task",
                "instance": task.get("name"),
                "status": tool_task_status(task),
                "value": state.get("resultado"),
                "unit": None,
                "summary": (str(state.get("resumen"))[:512] if state.get("resumen") else None)
                or task.get("error"),
                "metrics": _scalar_metrics(state.get("metricas")),
            }
        )
        if not task.get("valid", True):
            continue
        simulable = task.get("simulation") in {"full", "partial"}
        for verb in TOOL_VERBS:
            if verb in {"enable_schedule", "disable_schedule"} and task.get("schedule") is None:
                continue
            allowed = verb in allowed_verbs
            if verb == "run":
                allowed = "run" in allowed_verbs or ("simulate" in allowed_verbs and simulable)
            actions.append(
                {
                    "name": f"{task['name']}.{verb}",
                    "description": task.get("description") or "",
                    "modifies": bool(task.get("modifies")) if verb != "logs" else False,
                    "simulable": simulable if verb == "run" else False,
                    "timeout": None,
                    "allowed": allowed,
                    **(_confirmation(task) if verb == "run" else {}),
                }
            )
    for service in tool.get("services", []):
        readings.append(
            {
                "sensor": "service",
                "instance": service.get("name"),
                "status": service_status(service),
                "value": (service.get("service") or {}).get("active_state"),
                "unit": None,
                "summary": service.get("error") or service.get("description") or None,
                "metrics": {},
            }
        )
    for order in tool.get("orders", []):
        if not order.get("valid", True):
            continue
        actions.append(
            {
                "name": f"{order['name']}.order",
                "description": order.get("description") or "",
                "modifies": bool(order.get("modifies", True)),
                "simulable": order.get("simulation") in {"full", "partial"},
                "timeout": None,
                "allowed": bool(order.get("allowed")),
                "arguments": order.get("arguments") or [],
                **_confirmation(order),
            }
        )
    sensors = [{"name": "task", "description": "last result of each task", "unit": None}]
    if tool.get("services"):
        sensors.append({"name": "service", "description": "state of each permanent service", "unit": None})
    return {
        "name": tool.get("name"),
        "kind": "tool",
        "version": tool.get("version"),
        "description": tool.get("description") or "",
        "target": {"kind": "host"},
        "privileged": True,
        "privileged_allowed": True,
        "collect": None,
        "sensors": sensors,
        "actions": actions,
        "views": tool.get("views") or [],
        "status": "ok",
        "error": None,
        "collected_at": refreshed_at,
        "duration_ms": None,
        "readings": readings,
        "problems": [],
    }


# ------------------------------------------------------------------------ client


class PluginsClient:
    def __init__(
        self,
        inventory_sec: int,
        helper_path: Path = HELPER_PATH,
        tools_inventory: Optional[Callable[[], dict[str, Any]]] = None,
        tools_allowed_verbs: Optional[list[str]] = None,
    ) -> None:
        self.helper_path = helper_path
        self.inventory_sec = max(int(inventory_sec), 30)
        self.tools_inventory = tools_inventory
        self.tools_allowed_verbs = list(tools_allowed_verbs or [])
        self._lock = threading.Lock()
        self._inventory: Optional[dict[str, Any]] = None
        self._inventory_error: Optional[dict[str, Any]] = None
        self._inventory_monotonic = 0.0
        self._results: dict[str, dict[str, Any]] = {}
        self._next_due: dict[str, float] = {}
        self._worker_running = False
        if not helper_available(self.helper_path):
            raise PluginsHelperUnavailable(
                f"plugins helper {self.helper_path} not executable or sudo not available"
            )

    # ------------------------------------------------------------------ helper

    def run_helper(self, *args: str, timeout: int = COLLECT_TIMEOUT_SECONDS) -> dict[str, Any]:
        return run_helper(self.helper_path, list(args), timeout, "plugins")

    # -------------------------------------------------------------- inventory

    def refresh_inventory(self) -> None:
        payload = self.run_helper("inventory", timeout=INVENTORY_TIMEOUT_SECONDS)
        with self._lock:
            self._inventory_monotonic = time.monotonic()
            if payload.get("ok"):
                payload.pop("ok", None)
                self._inventory = payload
                self._inventory_error = None
                names = {plugin["name"] for plugin in payload.get("plugins", [])}
                for name in list(self._results):
                    if name not in names:
                        self._results.pop(name, None)
                        self._next_due.pop(name, None)
            else:
                self._inventory_error = {"code": payload.get("code"), "error": payload.get("error")}
                LOGGER.warning("Plugins inventory failed: %s", payload.get("error"))

    def collect(self, name: str) -> dict[str, Any]:
        """Run the collect command of one exec plugin now and store its result."""
        payload = self.run_helper("collect", name, timeout=COLLECT_TIMEOUT_SECONDS)
        if payload.get("ok") and isinstance(payload.get("plugin"), dict):
            result = payload["plugin"]
        else:
            result = {
                "name": name,
                "status": "error",
                "error": {"code": payload.get("code") or "helper_failed", "message": payload.get("error")},
                "readings": [],
                "problems": [],
                "collected_at": None,
                "duration_ms": None,
            }
        with self._lock:
            self._results[name] = result
            interval = self._interval(name)
            self._next_due[name] = time.monotonic() + interval
        return result

    def invalidate(self, name: Optional[str] = None) -> None:
        with self._lock:
            if name is None:
                self._inventory_monotonic = 0.0
            else:
                self._next_due[name] = 0.0

    def invoke(self, name: str, action: str, simulate: bool) -> dict[str, Any]:
        args = ["invoke", name, action, *(["--simulate"] if simulate else [])]
        result = self.run_helper(*args, timeout=INVOKE_TIMEOUT_SECONDS)
        self.invalidate(name)
        return result

    def ensure_inventory(self) -> None:
        """Load the exec inventory now if there is none yet (actions must not depend on the cache)."""
        with self._lock:
            loaded = self._inventory is not None
        if not loaded:
            self.refresh_inventory()

    def is_exec_plugin(self, name: str) -> bool:
        self.ensure_inventory()
        with self._lock:
            return any(plugin["name"] == name for plugin in (self._inventory or {}).get("plugins", []))

    def _interval(self, name: str) -> int:
        for plugin in (self._inventory or {}).get("plugins", []):
            if plugin["name"] == name and plugin.get("collect"):
                return int(plugin["collect"]["interval"])
        return 60

    # ------------------------------------------------------------- background

    def _due(self) -> tuple[bool, list[str]]:
        now = time.monotonic()
        inventory_due = self._inventory_monotonic == 0.0 or now - self._inventory_monotonic >= self.inventory_sec
        names = [
            plugin["name"]
            for plugin in (self._inventory or {}).get("plugins", [])
            if plugin.get("collect") and self._next_due.get(plugin["name"], 0.0) <= now
        ]
        return inventory_due, names

    def _schedule(self) -> None:
        with self._lock:
            if self._worker_running:
                return
            inventory_due, names = self._due()
            if not inventory_due and not names:
                return
            self._worker_running = True
        threading.Thread(target=self._work, name="ha4linux-plugins", daemon=True).start()

    def _work(self) -> None:
        try:
            with self._lock:
                inventory_due, _ = self._due()
            if inventory_due:
                self.refresh_inventory()
            with self._lock:
                _, names = self._due()
            if names:
                with ThreadPoolExecutor(max_workers=MAX_PARALLEL_COLLECTS) as pool:
                    list(pool.map(self.collect, names))
        except Exception:  # noqa: BLE001 - keep the agent alive
            LOGGER.exception("Plugins refresh failed")
        finally:
            with self._lock:
                self._worker_running = False

    # ------------------------------------------------------------------ view

    def view(self, schedule: bool = True) -> dict[str, Any]:
        if schedule:
            self._schedule()
        with self._lock:
            inventory = self._inventory
            inventory_error = self._inventory_error
            results = {name: dict(result) for name, result in self._results.items()}
            refreshing = self._worker_running

        plugins: list[dict[str, Any]] = []
        invalid: list[dict[str, Any]] = []
        if inventory is None:
            status = "loading" if inventory_error is None else "error"
        else:
            status = "ok" if inventory_error is None else "stale"
            for manifest in inventory.get("plugins", []):
                result = results.get(manifest["name"])
                entry = dict(manifest)
                if result is None:
                    entry.update(
                        status="pending" if manifest.get("collect") else "ok",
                        error=None, readings=[], problems=[], collected_at=None, duration_ms=None,
                    )
                else:
                    entry.update(
                        status=result.get("status", "error"),
                        error=result.get("error"),
                        readings=result.get("readings", []),
                        problems=result.get("problems", []),
                        collected_at=result.get("collected_at"),
                        duration_ms=result.get("duration_ms"),
                    )
                plugins.append(entry)
            invalid.extend({**item, "kind": "exec"} for item in inventory.get("invalid", []))

        tools_status = None
        if self.tools_inventory is not None:
            try:
                tools = self.tools_inventory()
            except Exception as exc:  # noqa: BLE001 - tools failures must not hide exec plugins
                tools = None
                tools_status = {"status": "error", "error": str(exc)}
            if tools is not None:
                tools_status = {"status": tools.get("status"), "error": tools.get("error")}
                names = {plugin["name"] for plugin in plugins}
                for tool in tools.get("tools", []):
                    if tool.get("name") in names:
                        invalid.append({"name": tool.get("name"), "kind": "tool", "code": "name_conflict",
                                        "reason": "an exec plugin already uses this name"})
                        continue
                    plugins.append(tool_as_plugin(tool, tools.get("refreshed_at"), self.tools_allowed_verbs))
                invalid.extend({**item, "kind": "tool"} for item in tools.get("invalid", []))

        readings = [reading for plugin in plugins for reading in plugin.get("readings", [])]
        payload: dict[str, Any] = {
            "status": status,
            "contract": CONTRACT,
            "refresh_in_progress": refreshing,
            "refreshed_at": (inventory or {}).get("refreshed_at"),
            "plugins_total": len(plugins),
            "plugins_error": sum(1 for plugin in plugins if plugin.get("status") == "error"),
            "readings_total": len(readings),
            "readings_problem": sum(1 for reading in readings if reading.get("status") in PROBLEM_STATES),
            "readings_attention": sum(1 for reading in readings if reading.get("status") in ATTENTION_STATES),
            "plugins": sorted(plugins, key=lambda plugin: str(plugin.get("name"))),
            "invalid": invalid,
            "policy": (inventory or {}).get("policy"),
            "tools": tools_status,
        }
        if inventory_error is not None:
            payload["error"] = inventory_error.get("error")
            payload["error_code"] = inventory_error.get("code")
        return payload
