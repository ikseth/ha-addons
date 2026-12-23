#!/usr/bin/env python3
"""Manage scoped API tokens of ha4linux (run as root).

    ha4linux-token.py add <name> <read|action|admin>   prints the new token once
    ha4linux-token.py list
    ha4linux-token.py remove <name>

Only the SHA-256 of each token is stored, in ``api.tokens`` of
``/etc/ha4linux/config.json``. The legacy ``api.token`` is never touched and
keeps full access. Restart ``ha4linux.service`` to apply the changes.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import secrets
import sys
import tempfile
from pathlib import Path

CONFIG_FILE = Path("/etc/ha4linux/config.json")
SCOPES = ("read", "action", "admin")
NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")


def load(path: Path) -> dict:
    payload = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(payload, dict):
        raise SystemExit(f"{path} must contain a JSON object")
    return payload


def save(path: Path, payload: dict) -> None:
    """Atomic write that keeps owner and mode of the original file."""
    st = path.stat()
    fd, tmp = tempfile.mkstemp(prefix=".config.", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, indent=2, ensure_ascii=False)
            handle.write("\n")
        os.chmod(tmp, st.st_mode & 0o777)
        if os.geteuid() == 0:
            os.chown(tmp, st.st_uid, st.st_gid)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def tokens_of(payload: dict) -> list:
    api = payload.setdefault("api", {})
    if not isinstance(api, dict):
        raise SystemExit("'api' in the configuration is not an object")
    tokens = api.setdefault("tokens", [])
    if not isinstance(tokens, list):
        raise SystemExit("'api.tokens' in the configuration is not a list")
    return tokens


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description="Scoped API tokens of ha4linux")
    parser.add_argument("--config", type=Path, default=CONFIG_FILE)
    sub = parser.add_subparsers(dest="command", required=True)
    add = sub.add_parser("add")
    add.add_argument("name")
    add.add_argument("scope", choices=SCOPES)
    sub.add_parser("list")
    remove = sub.add_parser("remove")
    remove.add_argument("name")
    args = parser.parse_args(argv)

    payload = load(args.config)
    tokens = tokens_of(payload)
    if args.command == "list":
        for entry in tokens:
            if isinstance(entry, dict):
                print(f"{entry.get('name')}\t{entry.get('scope')}")
        return 0
    if args.command == "add":
        if not NAME_RE.match(args.name) or args.name == "legacy":
            raise SystemExit("invalid name (letters, digits, '_', '.', '-'; not 'legacy')")
        if any(isinstance(e, dict) and e.get("name") == args.name for e in tokens):
            raise SystemExit(f"a token named {args.name!r} already exists")
        token = secrets.token_urlsafe(32)
        tokens.append(
            {"name": args.name, "sha256": hashlib.sha256(token.encode()).hexdigest(), "scope": args.scope}
        )
        save(args.config, payload)
        print(token)
        print(f"Token {args.name!r} ({args.scope}) added; it is not stored in clear. "
              "Restart ha4linux.service to apply.", file=sys.stderr)
        return 0
    before = len(tokens)
    tokens[:] = [e for e in tokens if not (isinstance(e, dict) and e.get("name") == args.name)]
    if len(tokens) == before:
        raise SystemExit(f"no token named {args.name!r}")
    save(args.config, payload)
    print(f"Token {args.name!r} removed. Restart ha4linux.service to apply.", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
