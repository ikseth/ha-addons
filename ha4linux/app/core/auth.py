"""API tokens with scopes (read < action < admin).

- The legacy ``api_token`` keeps full access (``admin``) so existing Home
  Assistant installations do not change.
- Extra tokens live in ``api.tokens`` of the configuration as SHA-256 hashes:
  ``[{"name": "cyclops-read", "sha256": "<hex>", "scope": "read"}]``.
- Every comparison runs in constant time.
"""

from __future__ import annotations

import hashlib
import hmac
import logging
import re
from dataclasses import dataclass
from typing import Any, Iterable, Optional

LOGGER = logging.getLogger(__name__)

SCOPES = ("read", "action", "admin")
_RANK = {scope: index for index, scope in enumerate(SCOPES)}
_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
LEGACY_TOKEN_NAME = "legacy"


@dataclass(frozen=True)
class Principal:
    name: str
    scope: str

    def allows(self, required: str) -> bool:
        return _RANK[self.scope] >= _RANK[required]


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def parse_token_entries(raw: Any) -> list[dict[str, str]]:
    """Validate ``api.tokens``; invalid entries are skipped and logged."""
    if not isinstance(raw, list):
        return []
    entries: list[dict[str, str]] = []
    names: set[str] = set()
    for item in raw:
        if not isinstance(item, dict):
            LOGGER.warning("Ignoring API token entry that is not an object")
            continue
        name = str(item.get("name") or "").strip()
        digest = str(item.get("sha256") or "").strip().lower()
        scope = str(item.get("scope") or "").strip().lower()
        if not _NAME_RE.match(name) or name == LEGACY_TOKEN_NAME or name in names:
            LOGGER.warning("Ignoring API token with invalid or duplicated name %r", name)
            continue
        if not _SHA256_RE.match(digest):
            LOGGER.warning("Ignoring API token %r: sha256 must be 64 hex characters", name)
            continue
        if scope not in SCOPES:
            LOGGER.warning("Ignoring API token %r: scope must be one of %s", name, ", ".join(SCOPES))
            continue
        names.add(name)
        entries.append({"name": name, "sha256": digest, "scope": scope})
    return entries


class TokenStore:
    def __init__(self, legacy_token: str, entries: Iterable[dict[str, str]]) -> None:
        self._legacy = legacy_token.encode("utf-8") if legacy_token else b""
        self._entries = list(entries)

    @property
    def names(self) -> list[str]:
        return [entry["name"] for entry in self._entries]

    def authenticate(self, authorization: Optional[str]) -> Optional[Principal]:
        if not authorization or not authorization.startswith("Bearer "):
            return None
        presented = authorization[len("Bearer "):]
        if not presented:
            return None
        principal: Optional[Principal] = None
        # Compare against every candidate so timing does not reveal which one matched.
        if self._legacy and hmac.compare_digest(presented.encode("utf-8"), self._legacy):
            principal = Principal(LEGACY_TOKEN_NAME, "admin")
        digest = hash_token(presented)
        for entry in self._entries:
            if hmac.compare_digest(digest, entry["sha256"]) and principal is None:
                principal = Principal(entry["name"], entry["scope"])
        return principal
