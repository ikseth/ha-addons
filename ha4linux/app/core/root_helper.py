"""Run a root helper of the agent through ``sudo -n`` and read its JSON answer."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path
from typing import Any


def helper_available(helper_path: Path) -> bool:
    if not helper_path.is_file() or not os.access(helper_path, os.X_OK):
        return False
    return os.geteuid() == 0 or shutil.which("sudo") is not None


def run_helper(helper_path: Path, args: list[str], timeout_sec: int, label: str) -> dict[str, Any]:
    """Return the helper's JSON object; failures become ``ok: false`` with a stable ``code``."""
    command = [str(helper_path), *args]
    if os.geteuid() != 0:
        command = ["sudo", "-n", *command]
    try:
        process = subprocess.run(
            command,
            check=False,
            capture_output=True,
            text=True,
            errors="replace",
            timeout=timeout_sec,
            stdin=subprocess.DEVNULL,
        )
    except subprocess.TimeoutExpired:
        return {"ok": False, "code": "helper_timeout", "error": f"{label} helper timed out after {timeout_sec} s"}
    except OSError as exc:
        return {"ok": False, "code": "helper_failed", "error": f"cannot run {label} helper: {exc}"}

    stdout = process.stdout.strip()
    try:
        payload = json.loads(stdout.splitlines()[-1]) if stdout else None
    except json.JSONDecodeError:
        payload = None
    if not isinstance(payload, dict):
        detail = process.stderr.strip() or stdout or f"exit status {process.returncode}"
        return {"ok": False, "code": "helper_failed", "error": f"{label} helper failed: {detail}"}
    payload["ok"] = bool(payload.get("ok"))
    return payload
