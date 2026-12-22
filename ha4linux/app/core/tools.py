"""Client for the root helper of the tools module, with a shared inventory cache."""

from __future__ import annotations

import json
import logging
import os
import shutil
import subprocess
import threading
import time
from pathlib import Path
from typing import Any

LOGGER = logging.getLogger(__name__)

HELPER_PATH = Path("/opt/ha4linux/ha4linux-tools-root.py")
_HELPER_TIMEOUT_SECONDS = 60


class ToolsHelperUnavailable(RuntimeError):
    pass


class ToolsClient:
    """Runs the root helper and keeps a cached inventory refreshed in background."""

    def __init__(
        self,
        cache_sec: int,
        helper_path: Path = HELPER_PATH,
        timeout_sec: int = _HELPER_TIMEOUT_SECONDS,
    ) -> None:
        self.helper_path = helper_path
        self.cache_sec = max(int(cache_sec), 5)
        self.timeout_sec = timeout_sec
        self._lock = threading.Lock()
        self._inventory: dict[str, Any] | None = None
        self._inventory_monotonic = 0.0
        self._last_error: dict[str, Any] | None = None
        self._refresh_in_progress = False
        if not self.helper_available():
            raise ToolsHelperUnavailable(
                f"tools helper {self.helper_path} not executable or sudo not available"
            )

    # ------------------------------------------------------------------ helper

    def helper_available(self) -> bool:
        if not self.helper_path.is_file() or not os.access(self.helper_path, os.X_OK):
            return False
        return os.geteuid() == 0 or shutil.which("sudo") is not None

    def run_helper(self, *args: str) -> dict[str, Any]:
        command = [str(self.helper_path), *args]
        if os.geteuid() != 0:
            command = ["sudo", "-n", *command]
        try:
            process = subprocess.run(
                command,
                check=False,
                capture_output=True,
                text=True,
                errors="replace",
                timeout=self.timeout_sec,
                stdin=subprocess.DEVNULL,
            )
        except subprocess.TimeoutExpired:
            return {
                "ok": False,
                "code": "helper_timeout",
                "error": f"tools helper timed out after {self.timeout_sec} s",
            }
        except OSError as exc:
            return {"ok": False, "code": "helper_failed", "error": f"cannot run tools helper: {exc}"}

        stdout = process.stdout.strip()
        try:
            payload = json.loads(stdout.splitlines()[-1]) if stdout else None
        except json.JSONDecodeError:
            payload = None
        if not isinstance(payload, dict):
            detail = process.stderr.strip() or stdout or f"exit status {process.returncode}"
            return {"ok": False, "code": "helper_failed", "error": f"tools helper failed: {detail}"}
        payload["ok"] = bool(payload.get("ok"))
        return payload

    # --------------------------------------------------------------- inventory

    def fresh_inventory(self, tool: str | None = None) -> dict[str, Any]:
        payload = self.run_helper("inventory", *([tool] if tool else []))
        if tool is None:
            self._store(payload)
        return payload

    def cached_inventory(self) -> dict[str, Any]:
        """Return the last inventory and schedule a refresh when it is stale.

        Never blocks on the helper: until the first refresh finishes, the
        payload has ``status: loading``.
        """
        self._schedule_refresh_if_needed()
        with self._lock:
            refreshing = self._refresh_in_progress
            if self._inventory is None:
                if self._last_error is not None:
                    raise RuntimeError(self._last_error.get("error") or "tools helper failed")
                return {
                    "status": "loading",
                    "refresh_in_progress": refreshing,
                    "tools_total": 0,
                    "tasks_total": 0,
                    "tasks_running": 0,
                    "tasks_failed": 0,
                    "tools": [],
                    "invalid": [],
                }
            payload = dict(self._inventory)
            payload["status"] = "ok" if self._last_error is None else "stale"
            payload["refresh_in_progress"] = refreshing
            if self._last_error is not None:
                payload["error"] = self._last_error.get("error")
                payload["error_code"] = self._last_error.get("code")
            return payload

    def invalidate(self) -> None:
        with self._lock:
            self._inventory_monotonic = 0.0

    def _store(self, payload: dict[str, Any]) -> None:
        with self._lock:
            self._inventory_monotonic = time.monotonic()
            if payload.get("ok"):
                inventory = dict(payload)
                inventory.pop("ok", None)
                self._inventory = inventory
                self._last_error = None
            else:
                self._last_error = {"code": payload.get("code"), "error": payload.get("error")}
                LOGGER.warning("Tools inventory failed: %s", payload.get("error"))

    def _schedule_refresh_if_needed(self) -> None:
        with self._lock:
            if self._refresh_in_progress:
                return
            elapsed = time.monotonic() - self._inventory_monotonic
            if self._inventory_monotonic > 0 and elapsed < self.cache_sec:
                return
            self._refresh_in_progress = True
        worker = threading.Thread(target=self._refresh, name="ha4linux-tools", daemon=True)
        worker.start()

    def _refresh(self) -> None:
        try:
            payload = self.run_helper("inventory")
        except Exception as exc:  # noqa: BLE001 - keep the sensor alive
            payload = {"ok": False, "code": "helper_failed", "error": str(exc)}
        self._store(payload)
        with self._lock:
            self._refresh_in_progress = False
