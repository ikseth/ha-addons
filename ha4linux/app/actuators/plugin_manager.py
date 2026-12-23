from __future__ import annotations

import re
from typing import Any, Optional

from app.actuators.base import Actuator
from app.core.plugins import TOOL_VERBS, PluginsClient, tool_as_plugin

_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,62}$")
_TOOL_ACTION_RE = re.compile(r"^([a-z0-9][a-z0-9-]{0,62})\.([a-z_]{1,32})$")


def _error(code: str, message: str) -> dict[str, Any]:
    return {"ok": False, "code": code, "error": message}


class PluginManagerActuator(Actuator):
    """Status and actions of plugins.

    - ``status``: the common view; with ``{"plugin": x, "refresh": true}`` the
      exec plugin ``x`` is collected now.
    - ``invoke``: ``{"plugin", "action", "simulate"}``. Exec plugins go to the
      root helper (allowlist in the root-owned configuration). Tool plugins use
      ``<task>.<verb>`` and go through ``tool_manager``; ``<task>.run`` with
      ``simulate: true`` is the tool simulation.
    """

    id = "plugin_manager"

    def __init__(self, client: PluginsClient, tool_manager: Optional[Actuator] = None) -> None:
        self.client = client
        self.tool_manager = tool_manager

    def describe(self) -> dict[str, Any]:
        return {
            "actions": ["status", "invoke"],
            "contract": 1,
            "params": {
                "status": {"plugin": "optional plugin name", "refresh": "collect that plugin now"},
                "invoke": {"plugin": "plugin name", "action": "declared action", "simulate": "bool"},
            },
            "tools": self.tool_manager is not None,
        }

    def required_scope(self, action: str, params: dict[str, Any]) -> str:
        if action == "status":
            return "read"
        if action == "invoke":
            match = _TOOL_ACTION_RE.match(str(params.get("action") or ""))
            if match and match.group(2) == "logs":
                return "read"
        return "action"

    def execute(self, action: str, params: dict[str, Any]) -> dict[str, Any]:
        action_key = str(action).strip().lower()
        if action_key == "status":
            return self._status(params)
        if action_key == "invoke":
            return self._invoke(params)
        return _error("unknown_action", f"Unknown action '{action}'")

    def _status(self, params: dict[str, Any]) -> dict[str, Any]:
        plugin = params.get("plugin")
        if plugin in (None, ""):
            return {"ok": True, "action": "status", **self.client.view()}
        if not isinstance(plugin, str) or not _NAME_RE.match(plugin):
            return _error("invalid_argument", "Invalid plugin name")
        is_exec = self.client.is_exec_plugin(plugin)
        if is_exec and params.get("refresh") is True:
            self.client.collect(plugin)
        for entry in self.client.view()["plugins"]:
            if entry["name"] == plugin:
                return {"ok": True, "action": "status", "plugin": entry}
        if not is_exec and self.tool_manager is not None:
            # The tools cache may still be loading: ask tool_manager directly.
            result = self.tool_manager.execute("status", {"tool": plugin})
            tools = result.get("tools") if result.get("ok") else None
            if tools:
                view = tool_as_plugin(tools[0], result.get("refreshed_at"), self.client.tools_allowed_verbs)
                return {"ok": True, "action": "status", "plugin": view}
        return _error("plugin_not_found", f"Plugin '{plugin}' not found or not allowed")

    def _invoke(self, params: dict[str, Any]) -> dict[str, Any]:
        plugin = params.get("plugin")
        target = params.get("action")
        simulate = params.get("simulate", False)
        if not isinstance(plugin, str) or not _NAME_RE.match(plugin) or not isinstance(target, str):
            return _error("invalid_argument", "Parameters 'plugin' and 'action' are required")
        if not isinstance(simulate, bool):
            return _error("invalid_argument", "Parameter 'simulate' must be a boolean")
        extra = set(params) - {"plugin", "action", "simulate", "lines"}
        if extra:
            return _error("invalid_argument", f"Actions take no parameters: {', '.join(sorted(extra))}")

        if not self.client.is_exec_plugin(plugin):
            # Tools are resolved by tool_manager, which applies the tools policy itself.
            if self.tool_manager is not None and _TOOL_ACTION_RE.match(target):
                return self._invoke_tool(plugin, target, simulate, params.get("lines"))
            return _error("plugin_not_found", f"Plugin '{plugin}' not found or not allowed")
        if not _NAME_RE.match(target):
            return _error("invalid_argument", "Invalid action name")
        if "lines" in params:
            return _error("invalid_argument", "Actions take no parameters: lines")
        result = self.client.invoke(plugin, target, simulate)
        return {**result, "action": "invoke", "plugin": plugin, "plugin_action": target}

    def _invoke_tool(self, tool: str, target: str, simulate: bool, lines: Any) -> dict[str, Any]:
        match = _TOOL_ACTION_RE.match(target)
        if not match or match.group(2) not in TOOL_VERBS:
            return _error("action_not_found", f"Tool actions are <task>.{{{','.join(TOOL_VERBS)}}}")
        if self.tool_manager is None:
            return _error("disabled", "tool_manager actuator is disabled")
        task, verb = match.groups()
        if simulate and verb != "run":
            return _error("not_simulable", f"Only '{task}.run' can be simulated")
        params: dict[str, Any] = {"tool": tool, "task": task}
        if verb == "logs" and lines is not None:
            params["lines"] = lines
        result = self.tool_manager.execute("simulate" if simulate else verb, params)
        # tool_manager answers with its own "action" (run, simulate, logs...): keep it as tool_action.
        tool_action = result.get("action", "simulate" if simulate else verb)
        return {
            **result,
            "action": "invoke",
            "plugin": tool,
            "plugin_action": target,
            "tool_action": tool_action,
            "simulated": simulate,
        }
