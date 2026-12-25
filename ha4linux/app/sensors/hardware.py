"""Static hardware facts for inventories: CPU model, machine (DMI), physical disks and boot time.

Runs as the unprivileged service user: it only reads world-readable files (/proc, /sys/class/dmi/id
without serial numbers) and `lsblk`. What needs root (memory modules, SMART) is out of scope.
"""
from __future__ import annotations

import json
import os
import subprocess
import threading
import time
from datetime import datetime, timezone
from fnmatch import fnmatchcase
from pathlib import Path
from typing import Any, Callable, Optional

from app.sensors.base import Sensor

LSBLK_COMMAND = ("lsblk", "--json", "--nodeps", "--bytes", "--output", "NAME,SIZE,MODEL,SERIAL,ROTA,TRAN,TYPE")
# Block devices that are not hardware: loop, RAM disks, zram, device-mapper and md show up as "disk" or
# their own type; only TYPE "disk" is kept and these names are dropped as well.
IGNORED_DISK_NAMES = ("loop*", "ram*", "zram*", "dm-*", "md*", "nbd*")
DMI_FIELDS = {
    "vendor": "sys_vendor",
    "product": "product_name",
    "board_vendor": "board_vendor",
    "board": "board_name",
    "bios_vendor": "bios_vendor",
    "bios_version": "bios_version",
    "bios_date": "bios_date",
}
# Placeholders some firmwares leave in DMI fields.
DMI_PLACEHOLDERS = {"", "to be filled by o.e.m.", "default string", "system product name", "system manufacturer",
                    "not specified", "none", "n/a", "0123456789"}


def _read(path: Path) -> Optional[str]:
    try:
        value = path.read_text(encoding="utf-8", errors="replace").strip().strip("\x00").strip()
    except OSError:
        return None
    return value or None


def _dmi_value(value: Optional[str]) -> Optional[str]:
    if value is None or value.lower() in DMI_PLACEHOLDERS:
        return None
    return value


def _as_bool(value: Any) -> Optional[bool]:
    if isinstance(value, bool):
        return value
    if value in ("1", 1):
        return True
    if value in ("0", 0):
        return False
    return None


def _as_int(value: Any) -> Optional[int]:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _text(value: Any) -> Optional[str]:
    if value is None:
        return None
    token = str(value).strip()
    return token or None


def parse_lsblk(output: str) -> list[dict[str, Any]]:
    payload = json.loads(output)
    disks: list[dict[str, Any]] = []
    for item in payload.get("blockdevices") or []:
        if not isinstance(item, dict):
            continue
        name = _text(item.get("name"))
        if not name or _text(item.get("type")) != "disk":
            continue
        if any(fnmatchcase(name, pattern) for pattern in IGNORED_DISK_NAMES):
            continue
        disks.append(
            {
                "name": name,
                "size_bytes": _as_int(item.get("size")),
                "model": _text(item.get("model")),
                "serial": _text(item.get("serial")),
                "rotational": _as_bool(item.get("rota")),
                "transport": _text(item.get("tran")),
                "type": "disk",
            }
        )
    return sorted(disks, key=lambda disk: disk["name"])


def read_disks(timeout_sec: float = 5.0) -> list[dict[str, Any]]:
    env = dict(os.environ, LC_ALL="C", LANG="C")
    completed = subprocess.run(LSBLK_COMMAND, check=False, capture_output=True, text=True, timeout=timeout_sec,
                               env=env)
    if completed.returncode != 0:
        raise RuntimeError((completed.stderr or completed.stdout or "lsblk failed").strip())
    return parse_lsblk(completed.stdout)


def cpu_model(cpuinfo: Optional[str]) -> Optional[str]:
    """`model name` on x86, `Model`/`Hardware` or `CPU part` on ARM boards."""
    if not cpuinfo:
        return None
    fields: dict[str, str] = {}
    for line in cpuinfo.splitlines():
        if ":" not in line:
            continue
        key, value = line.split(":", 1)
        key, value = key.strip().lower(), value.strip()
        if value and key not in fields:
            fields[key] = value
    for key in ("model name", "cpu model", "model", "hardware", "processor"):
        value = fields.get(key)
        if value and not value.isdigit():
            return " ".join(value.split())
    return None


def boot_time(stat: Optional[str]) -> Optional[str]:
    for line in (stat or "").splitlines():
        if line.startswith("btime "):
            seconds = _as_int(line.split()[1])
            if seconds:
                return datetime.fromtimestamp(seconds, timezone.utc).isoformat()
    return None


class HardwareSensor(Sensor):
    id = "hardware"

    def __init__(
        self,
        *,
        cache_ttl_sec: int = 300,
        proc_dir: str = "/proc",
        dmi_dir: str = "/sys/class/dmi/id",
        disk_reader: Optional[Callable[[], list[dict[str, Any]]]] = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._cache_ttl_sec = max(int(cache_ttl_sec), 0)
        self._proc = Path(proc_dir)
        self._dmi = Path(dmi_dir)
        self._disk_reader = disk_reader or read_disks
        self._clock = clock
        self._lock = threading.Lock()
        self._cached: Optional[dict[str, Any]] = None
        self._cached_at = 0.0

    def collect(self) -> dict[str, Any]:
        with self._lock:
            now = self._clock()
            if self._cached is None or now - self._cached_at >= self._cache_ttl_sec:
                self._cached = self._read_static()
                self._cached_at = now
            payload = dict(self._cached)
        payload["cpu_count"] = os.cpu_count()
        payload["boot_time"] = boot_time(_read(self._proc / "stat"))
        return payload

    def _read_static(self) -> dict[str, Any]:
        payload: dict[str, Any] = {"cpu_model": cpu_model(_read(self._proc / "cpuinfo"))}
        for key, filename in DMI_FIELDS.items():
            payload[key] = _dmi_value(_read(self._dmi / filename))
        if payload["product"] is None:  # ARM boards (Raspberry Pi...) have no DMI, but a device-tree model
            payload["product"] = _read(self._proc / "device-tree" / "model")
        try:
            payload["disks"] = self._disk_reader()
            payload["disks_error"] = None
        except (OSError, ValueError, RuntimeError, subprocess.TimeoutExpired) as exc:
            payload["disks"] = None
            payload["disks_error"] = str(exc) or exc.__class__.__name__
        payload["read_at"] = datetime.now(timezone.utc).isoformat()
        return payload
