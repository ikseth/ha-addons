import json
import os
import subprocess
import time
from fnmatch import fnmatchcase
from pathlib import Path
from typing import Any, Callable, Optional

from app.sensors.base import Sensor

IP_ADDR_COMMAND = ("ip", "-json", "address", "show")


def parse_ip_addresses(output: str) -> dict[str, dict[str, Any]]:
    """`ip -json address show` → {interface: {"mac", "state", "addresses": [...]}}."""
    links: dict[str, dict[str, Any]] = {}
    for item in json.loads(output):
        if not isinstance(item, dict) or not item.get("ifname"):
            continue
        addresses = [
            {
                "family": info.get("family"),
                "address": info.get("local"),
                "prefix": info.get("prefixlen"),
                "scope": info.get("scope"),
            }
            for info in item.get("addr_info") or []
            if isinstance(info, dict) and info.get("local")
        ]
        links[str(item["ifname"])] = {
            "mac": item.get("address") if item.get("link_type") not in {"none", "loopback"} else None,
            "state": str(item.get("operstate", "")).lower() or None,
            "addresses": addresses,
        }
    return links


def read_ip_addresses(timeout_sec: float = 3.0) -> dict[str, dict[str, Any]]:
    env = dict(os.environ, LC_ALL="C", LANG="C")
    completed = subprocess.run(IP_ADDR_COMMAND, check=False, capture_output=True, text=True, timeout=timeout_sec,
                               env=env)
    if completed.returncode != 0:
        raise RuntimeError((completed.stderr or "ip failed").strip())
    return parse_ip_addresses(completed.stdout)


def _read_sysfs(path: Path) -> Optional[str]:
    try:
        return path.read_text(encoding="utf-8").strip() or None
    except OSError:
        return None


class NetworkSensor(Sensor):
    id = "network"
    _BYTES_PER_KIB = 1024
    _WINDOW_PRECISION = 2

    def __init__(
        self,
        *,
        include_interfaces: Optional[list[str]] = None,
        exclude_interfaces: Optional[list[str]] = None,
        aggregate_mode: str = "selected",
        address_reader: Optional[Callable[[], dict[str, dict[str, Any]]]] = None,
        sys_class_net: str = "/sys/class/net",
        proc_net_dev: str = "/proc/net/dev",
    ) -> None:
        self._proc_net_dev = proc_net_dev
        self._address_reader = address_reader or read_ip_addresses
        self._sys_class_net = Path(sys_class_net)
        self._include_interfaces = [item for item in (include_interfaces or []) if item]
        self._exclude_interfaces = [item for item in (exclude_interfaces or []) if item]
        self._aggregate_mode = aggregate_mode if aggregate_mode in {"selected", "all"} else "selected"
        self._last_interface_totals: dict[str, tuple[int, int]] = {}
        self._last_aggregate_totals: Optional[tuple[int, int]] = None
        self._last_sample_ts: Optional[float] = None

    def collect(self) -> dict[str, Any]:
        discovered_interfaces: dict[str, dict[str, int]] = {}

        with open(self._proc_net_dev, "r", encoding="utf-8") as handle:
            lines = handle.readlines()[2:]

        for line in lines:
            name_raw, data_raw = line.split(":", 1)
            name = name_raw.strip()
            if not name or name == "lo":
                continue

            fields = data_raw.split()
            rx_bytes = int(fields[0])
            tx_bytes = int(fields[8])

            discovered_interfaces[name] = {
                "rx_bytes": rx_bytes,
                "tx_bytes": tx_bytes,
            }

        available_interfaces = self._filter_interfaces(
            discovered_interfaces,
            include_patterns=self._exclude_interfaces,
            negate=True,
        )
        selected_interfaces = self._filter_interfaces(
            available_interfaces,
            include_patterns=self._include_interfaces,
            negate=False,
        )
        aggregate_interfaces = (
            available_interfaces if self._aggregate_mode == "all" else selected_interfaces
        )
        totals_rx = sum(item["rx_bytes"] for item in aggregate_interfaces.values())
        totals_tx = sum(item["tx_bytes"] for item in aggregate_interfaces.values())

        now_ts = time.monotonic()
        delta_rx = 0
        delta_tx = 0
        window_seconds = 0.0

        if self._last_aggregate_totals is not None and self._last_sample_ts is not None:
            prev_rx, prev_tx = self._last_aggregate_totals
            raw_delta_rx = totals_rx - prev_rx
            raw_delta_tx = totals_tx - prev_tx

            # If counters reset (reboot/interface reset), keep the sample usable.
            delta_rx = raw_delta_rx if raw_delta_rx >= 0 else totals_rx
            delta_tx = raw_delta_tx if raw_delta_tx >= 0 else totals_tx
            window_seconds = max(now_ts - self._last_sample_ts, 0.0)

        interfaces: dict[str, dict[str, Any]] = {}
        for name, counters in selected_interfaces.items():
            rx_bytes = counters["rx_bytes"]
            tx_bytes = counters["tx_bytes"]
            prev_totals = self._last_interface_totals.get(name)
            iface_delta_rx = 0
            iface_delta_tx = 0

            if prev_totals is not None and self._last_sample_ts is not None:
                prev_rx, prev_tx = prev_totals
                raw_delta_rx = rx_bytes - prev_rx
                raw_delta_tx = tx_bytes - prev_tx
                iface_delta_rx = raw_delta_rx if raw_delta_rx >= 0 else rx_bytes
                iface_delta_tx = raw_delta_tx if raw_delta_tx >= 0 else tx_bytes

            interfaces[name] = {
                "rx_bytes": rx_bytes,
                "tx_bytes": tx_bytes,
                "rx_kib_window": round(iface_delta_rx / self._BYTES_PER_KIB, self._WINDOW_PRECISION),
                "tx_kib_window": round(iface_delta_tx / self._BYTES_PER_KIB, self._WINDOW_PRECISION),
            }

        self._add_link_details(interfaces)

        self._last_interface_totals = {
            name: (item["rx_bytes"], item["tx_bytes"])
            for name, item in selected_interfaces.items()
        }
        self._last_aggregate_totals = (totals_rx, totals_tx)
        self._last_sample_ts = now_ts

        return {
            "total_rx_bytes": totals_rx,
            "total_tx_bytes": totals_tx,
            "rx_kib_window": round(delta_rx / self._BYTES_PER_KIB, self._WINDOW_PRECISION),
            "tx_kib_window": round(delta_tx / self._BYTES_PER_KIB, self._WINDOW_PRECISION),
            "window_seconds": round(window_seconds, 3),
            "aggregate_mode": self._aggregate_mode,
            "selected_interfaces": sorted(selected_interfaces.keys()),
            "interfaces": interfaces,
        }

    def _add_link_details(self, interfaces: dict[str, dict[str, Any]]) -> None:
        """MAC, operational state and addresses per interface (0.6.1, for inventories). Only added: the counters
        stay as they were. Without `ip`, MAC and state come from sysfs and `addresses` is left out."""
        try:
            links: Optional[dict[str, dict[str, Any]]] = self._address_reader()
        except (OSError, ValueError, RuntimeError, subprocess.TimeoutExpired):
            links = None
        for name, item in interfaces.items():
            link = (links or {}).get(name)
            if link is not None:
                item["mac"] = link.get("mac")
                item["state"] = link.get("state")
                item["addresses"] = link.get("addresses") or []
                continue
            base = self._sys_class_net / name
            item["mac"] = _read_sysfs(base / "address")
            item["state"] = _read_sysfs(base / "operstate")
            if links is not None:  # ip answered but does not know it (it went away in between)
                item["addresses"] = []

    @staticmethod
    def _matches_patterns(interface_name: str, patterns: list[str]) -> bool:
        return any(fnmatchcase(interface_name, pattern) for pattern in patterns)

    def _filter_interfaces(
        self,
        interfaces: dict[str, dict[str, int]],
        *,
        include_patterns: list[str],
        negate: bool,
    ) -> dict[str, dict[str, int]]:
        if not include_patterns:
            return dict(interfaces)

        filtered: dict[str, dict[str, int]] = {}
        for name, counters in interfaces.items():
            matches = self._matches_patterns(name, include_patterns)
            if negate:
                if not matches:
                    filtered[name] = counters
                continue
            if matches:
                filtered[name] = counters
        return filtered
