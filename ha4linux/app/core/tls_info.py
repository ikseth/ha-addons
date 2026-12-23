"""Expiry and fingerprint of the agent's own TLS certificate."""

from __future__ import annotations

import hashlib
import logging
import ssl
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

LOGGER = logging.getLogger(__name__)

WARNING_DAYS = 30
_WARNING_EVERY_SECONDS = 86400


def _decode(certfile: Path) -> dict[str, Any]:
    pem = certfile.read_text(encoding="ascii", errors="replace")
    der = ssl.PEM_cert_to_DER_cert(pem[pem.index("-----BEGIN CERTIFICATE-----"):])
    digest = hashlib.sha256(der).hexdigest().upper()
    fingerprint = ":".join(digest[i:i + 2] for i in range(0, len(digest), 2))
    decoded = ssl._ssl._test_decode_cert(str(certfile))  # type: ignore[attr-defined]
    not_after = datetime.fromtimestamp(ssl.cert_time_to_seconds(decoded["notAfter"]), tz=timezone.utc)
    subject = {key: value for rdn in decoded.get("subject", ()) for key, value in rdn}
    return {
        "subject_cn": subject.get("commonName"),
        "not_after": not_after,
        "sha256": fingerprint,
        "san": [value for kind, value in decoded.get("subjectAltName", ()) if kind in {"DNS", "IP Address"}],
    }


class CertificateInfo:
    """Reads the certificate when it changes and logs a warning near expiry (at most daily)."""

    def __init__(self, enabled: bool, certfile: str, warning_days: int = WARNING_DAYS) -> None:
        self.enabled = enabled
        self.certfile = Path(certfile) if certfile else None
        self.warning_days = warning_days
        self._lock = threading.Lock()
        self._mtime: float | None = None
        self._cached: dict[str, Any] | None = None
        self._error: str | None = None
        self._last_warning = 0.0

    def describe(self) -> dict[str, Any]:
        if not self.enabled or self.certfile is None:
            return {"enabled": False}
        with self._lock:
            self._reload_if_changed()
            if self._cached is None:
                return {"enabled": True, "available": False, "reason": self._error}
            cert = self._cached
            remaining = cert["not_after"] - datetime.now(timezone.utc)
            days = int(remaining.total_seconds() // 86400)
            expiring = days < self.warning_days
            if expiring and time.monotonic() - self._last_warning > _WARNING_EVERY_SECONDS:
                self._last_warning = time.monotonic()
                LOGGER.warning(
                    "TLS certificate %s expires on %s (%d days); renewing it changes its fingerprint",
                    self.certfile, cert["not_after"].isoformat(), days,
                )
            return {
                "enabled": True,
                "available": True,
                "subject_cn": cert["subject_cn"],
                "san": cert["san"],
                "not_after": cert["not_after"].isoformat(),
                "days_remaining": days,
                "expiring": expiring,
                "warning_days": self.warning_days,
                "sha256": cert["sha256"],
            }

    def _reload_if_changed(self) -> None:
        try:
            mtime = self.certfile.stat().st_mtime
        except OSError as exc:
            self._cached, self._error, self._mtime = None, f"cannot read certificate: {exc}", None
            return
        if mtime == self._mtime and (self._cached is not None or self._error is not None):
            return
        self._mtime = mtime
        try:
            self._cached, self._error = _decode(self.certfile), None
        except (OSError, ValueError, KeyError, ssl.SSLError) as exc:
            self._cached, self._error = None, f"cannot decode certificate: {exc}"
