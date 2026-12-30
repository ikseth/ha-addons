from __future__ import annotations

import re
from collections.abc import Iterable
from typing import Any

from app.actuators.base import Actuator
from app.core.tools import ToolsClient

ALL_ACTIONS = ("run", "simulate", "enable_schedule", "disable_schedule", "logs")
_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,62}$")
_HELPER_VERBS = {
    "run": "run",
    "simulate": "simulate",
    "enable_schedule": "enable-schedule",
    "disable_schedule": "disable-schedule",
    "logs": "logs",
}
# Views are read-only and orders have their own allowlist (``allowed_orders``), so neither is in ``allowed_actions``.
_ORDER_VERBS = {"order": "order", "simulate_order": "simulate-order"}
_READ_ACTIONS = {"status", "logs", "view"}
_VALUE_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:@+-]{0,127}")
MAX_ARGUMENTS = 3
DEFAULT_LOG_LINES = 50


def _error(code: str, message: str) -> dict[str, Any]:
    return {"ok": False, "code": code, "error": message}


class ToolManagerActuator(Actuator):
    """Controls tools through the root helper.

    The agent never builds a unit name or a command: it forwards a validated
    tool and task name and the helper resolves everything from the manifest of
    an allowed tool. The checks here are a first filter; the helper enforces
    the policy again from the root-owned configuration.
    """

    id = "tool_manager"

    def __init__(
        self,
        client: ToolsClient,
        allowed_actions: Iterable[str],
        logs_max_lines: int,
        logs_max_bytes: int,
    ) -> None:
        self.client = client
        actions = [str(action).strip().lower() for action in allowed_actions if str(action).strip()]
        invalid = sorted(set(actions) - set(ALL_ACTIONS))
        if invalid:
            raise ValueError(f"Unsupported tools actions configured: {', '.join(invalid)}")
        self.allowed_actions = [action for action in ALL_ACTIONS if action in actions]
        self.logs_max_lines = logs_max_lines
        self.logs_max_bytes = logs_max_bytes

    def describe(self) -> dict[str, Any]:
        return {
            "actions": ["status", "view", *_ORDER_VERBS, *self.allowed_actions],
            "allowed_actions": list(self.allowed_actions),
            "logs_max_lines": self.logs_max_lines,
            "logs_max_bytes": self.logs_max_bytes,
            "params": {
                "tool": "tool name",
                "task": "task name",
                "lines": "logs only",
                "view": "view only",
                "order": "order and simulate_order only",
                "arguments": "order and simulate_order only: {name: value}",
            },
        }

    def required_scope(self, action: str, params: dict[str, Any]) -> str:
        return "read" if str(action).strip().lower() in _READ_ACTIONS else "action"

    def execute(self, action: str, params: dict[str, Any]) -> dict[str, Any]:
        action_key = str(action).strip().lower()
        if action_key == "status":
            return self._status(params)
        if action_key == "view":
            return self._view(params)
        if action_key in _ORDER_VERBS:
            return self._order(action_key, params)
        if action_key not in ALL_ACTIONS:
            return _error("unknown_action", f"Unknown action '{action}'")
        if action_key not in self.allowed_actions:
            return _error("action_not_allowed", f"Action '{action_key}' not allowed")

        tool = self._name(params, "tool")
        task = self._name(params, "task")
        if tool is None or task is None:
            return _error(
                "invalid_argument",
                "Parameters 'tool' and 'task' are required (lowercase letters, digits and '-')",
            )

        args = [_HELPER_VERBS[action_key], tool, task]
        if action_key == "logs":
            lines = self._lines(params.get("lines"))
            if lines is None:
                return _error("invalid_argument", "Parameter 'lines' must be a positive integer")
            args.append(str(lines))

        result = self.client.run_helper(*args)
        result = {"action": action_key, "tool": tool, "task": task, **result}
        if action_key != "logs" and result.get("ok"):
            self.client.invalidate()
        return result

    def _status(self, params: dict[str, Any]) -> dict[str, Any]:
        tool: str | None = None
        if params.get("tool") not in (None, ""):
            tool = self._name(params, "tool")
            if tool is None:
                return _error("invalid_argument", "Invalid tool name")
        return {"action": "status", **self.client.fresh_inventory(tool)}

    def _view(self, params: dict[str, Any]) -> dict[str, Any]:
        tool = self._name(params, "tool")
        view = self._name(params, "view")
        if tool is None or view is None:
            return _error("invalid_argument", "Parameters 'tool' and 'view' are required")
        return {"action": "view", "tool": tool, "view": view, **self.client.run_helper("view", tool, view)}

    def _order(self, action: str, params: dict[str, Any]) -> dict[str, Any]:
        tool = self._name(params, "tool")
        order = self._name(params, "order")
        if tool is None or order is None:
            return _error("invalid_argument", "Parameters 'tool' and 'order' are required")
        pairs = self._arguments(params.get("arguments"))
        if pairs is None:
            return _error(
                "invalid_argument",
                f"Parameter 'arguments' must be an object with at most {MAX_ARGUMENTS} names and simple values",
            )
        result = self.client.run_helper(_ORDER_VERBS[action], tool, order, *pairs)
        if result.get("ok"):
            self.client.invalidate()
        return {"action": action, "tool": tool, "order": order, **result}

    @staticmethod
    def _arguments(raw: Any) -> list[str] | None:
        """``{"date": "2026-01-31"}`` -> ``["date=2026-01-31"]``; None if anything is not a simple value."""
        if raw is None:
            return []
        if not isinstance(raw, dict) or len(raw) > MAX_ARGUMENTS:
            return None
        pairs: list[str] = []
        for name, value in raw.items():
            if isinstance(value, int) and not isinstance(value, bool):
                value = str(value)
            if not _NAME_RE.fullmatch(name) or not isinstance(value, str) or not _VALUE_RE.fullmatch(value):
                return None
            pairs.append(f"{name}={value}")
        return pairs

    @staticmethod
    def _name(params: dict[str, Any], key: str) -> str | None:
        value = params.get(key)
        if not isinstance(value, str) or not _NAME_RE.fullmatch(value):
            return None
        return value

    @staticmethod
    def _lines(value: Any) -> int | None:
        if value is None:
            return DEFAULT_LOG_LINES
        if isinstance(value, bool):
            return None
        try:
            lines = int(value)
        except (TypeError, ValueError):
            return None
        return lines if lines >= 1 else None
