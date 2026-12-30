"""Scoped tokens on the HTTP API, schema 1.1, certificate info and the token tool."""

from __future__ import annotations

import hashlib
import importlib
import importlib.util
import json
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
HA4LINUX = REPO / "ha4linux"
sys.path.insert(0, str(HA4LINUX))

from app.core.auth import Principal, TokenStore, hash_token, parse_token_entries  # noqa: E402

LEGACY = "legacy-secret-token"
READ = "read-secret-token"
ACTION = "action-secret-token"


# ---------------------------------------------------------------- token store


def test_parse_token_entries_skips_invalid():
    entries = parse_token_entries([
        {"name": "ok", "sha256": "a" * 64, "scope": "read"},
        {"name": "ok", "sha256": "b" * 64, "scope": "read"},
        {"name": "legacy", "sha256": "c" * 64, "scope": "read"},
        {"name": "short", "sha256": "abc", "scope": "read"},
        {"name": "scope", "sha256": "d" * 64, "scope": "root"},
        "nope",
    ])
    assert entries == [{"name": "ok", "sha256": "a" * 64, "scope": "read"}]
    assert parse_token_entries({"x": 1}) == []


def test_token_store():
    store = TokenStore(LEGACY, [{"name": "r", "sha256": hash_token(READ), "scope": "read"}])
    assert store.authenticate(f"Bearer {LEGACY}") == Principal("legacy", "admin")
    assert store.authenticate(f"Bearer {READ}") == Principal("r", "read")
    for header in (None, "", "Bearer ", f"Basic {LEGACY}", f"Bearer {LEGACY}x", LEGACY):
        assert store.authenticate(header) is None
    assert TokenStore("", []).authenticate("Bearer ") is None


def test_scope_ranking():
    assert Principal("x", "admin").allows("action") and Principal("x", "action").allows("read")
    assert not Principal("x", "read").allows("action") and not Principal("x", "action").allows("admin")


# ------------------------------------------------------------------------ API


@pytest.fixture
def api(tmp_path, monkeypatch):
    pytest.importorskip("fastapi")
    pytest.importorskip("httpx")
    from fastapi.testclient import TestClient

    cert, key = tmp_path / "server.crt", tmp_path / "server.key"
    subprocess.run(
        ["openssl", "req", "-x509", "-nodes", "-newkey", "rsa:2048", "-days", "10",
         "-keyout", str(key), "-out", str(cert), "-subj", "/CN=agent-test"],
        check=True, capture_output=True,
    )
    config = {
        "api": {"token": LEGACY, "tokens": [
            {"name": "reader", "sha256": hash_token(READ), "scope": "read"},
            {"name": "actor", "sha256": hash_token(ACTION), "scope": "action"},
        ]},
        "tls": {"enabled": True, "certfile": str(cert), "keyfile": str(key)},
        "modules": {name: {"enabled": False} for name in (
            "network", "raid", "virtualbox", "services", "filesystem", "system_info", "app_policies")},
        "actuators": {"session": {"enabled": False}, "app_policy": {"enabled": False},
                      "message": {"enabled": False}, "virtualbox": {"enabled": False}},
    }
    config["modules"].update(cpu={"enabled": True}, memory={"enabled": True})
    path = tmp_path / "config.json"
    path.write_text(json.dumps(config), encoding="utf-8")
    monkeypatch.setenv("HA4LINUX_CONFIG_FILE", str(path))
    monkeypatch.setenv("HA4LINUX_RUNTIME_STATE_FILE", str(tmp_path / "state.json"))
    sys.modules.pop("app.main", None)
    main = importlib.import_module("app.main")

    class Echo:
        id = "echo"

        def describe(self):
            return {}

        def required_scope(self, action, params):
            return "read" if action == "status" else "action"

        def execute(self, action, params):
            return {"ok": True, "action": action}

    main.registry.actuators["echo"] = Echo()
    monkeypatch.setattr("app.core.runtime_state.record_authenticated_client", lambda **kw: None)
    monkeypatch.setattr(main, "record_authenticated_client", lambda **kw: None)
    client = TestClient(main.app)
    yield client, main, cert
    sys.modules.pop("app.main", None)


def get(client, path, token):
    return client.get(path, headers={"Authorization": f"Bearer {token}"} if token else {})


def post(client, path, token, body=None):
    return client.post(path, json=body or {}, headers={"Authorization": f"Bearer {token}"})


def test_reads_with_every_token(api):
    client, _, _ = api
    for token in (LEGACY, READ, ACTION):
        for path in ("/v1/version", "/v1/capabilities", "/v1/sensors", "/v1/plugins", "/v1/update/status"):
            assert get(client, path, token).status_code == 200, (token, path)
    assert get(client, "/v1/sensors", None).status_code == 401
    assert get(client, "/v1/sensors", "wrong").status_code == 401
    assert client.get("/health").status_code == 200


def test_read_token_gets_403_on_actions(api):
    client, _, _ = api
    response = post(client, "/v1/actuators/echo/run", READ)
    assert response.status_code == 403
    assert response.json() == {
        "ok": False, "code": "forbidden_scope", "required_scope": "action",
        "error": "token 'reader' has scope 'read'; 'action' required",
    }
    assert post(client, "/v1/actuators/echo/status", READ).json() == {"ok": True, "action": "status"}
    assert post(client, "/v1/actuators/missing/status", READ).status_code == 403
    for path in ("/v1/update/check", "/v1/update/apply", "/v1/update/rollback"):
        assert post(client, path, READ).status_code == 403


def test_action_token(api):
    client, _, _ = api
    assert post(client, "/v1/actuators/echo/run", ACTION).json() == {"ok": True, "action": "run"}
    for path in ("/v1/update/check", "/v1/update/apply", "/v1/update/rollback"):
        assert post(client, path, ACTION).json()["required_scope"] == "admin"


def test_legacy_token_keeps_full_access(api):
    client, _, _ = api
    assert post(client, "/v1/actuators/echo/run", LEGACY).json()["ok"]
    assert post(client, "/v1/update/check", LEGACY).status_code == 200


def test_version_and_capabilities(api):
    client, _, cert = api
    version = get(client, "/v1/version", READ).json()
    assert version["api_version"] == "0.7.0" and version["schema_version"] == "1.2"
    assert version["platform"] == "linux"
    caps = get(client, "/v1/capabilities", READ).json()
    assert caps["api_version"] == "0.7.0" and caps["schema_version"] == "1.2"
    assert caps["auth"] == {"token": "reader", "scope": "read"}
    assert caps["platform"] == "linux" and caps["plugins"] == {"contract": 1, "enabled": False}
    tls = caps["tls"]
    expected = subprocess.run(["openssl", "x509", "-in", str(cert), "-noout", "-fingerprint", "-sha256"],
                              check=True, capture_output=True, text=True).stdout.strip().split("=", 1)[1]
    assert tls["sha256"] == expected and tls["subject_cn"] == "agent-test"
    assert tls["days_remaining"] in (9, 10) and tls["expiring"] is True
    plugins = get(client, "/v1/plugins", READ).json()
    assert plugins == {"enabled": False, "contract": 1, "plugins": [], "invalid": []}


class FakeToolsClient:
    def run_helper(self, verb, tool, name, *pairs):
        if verb == "view":
            return {"ok": True, "view": name, "data": {"formato": 1, "filas": []}}
        if pairs != ("batch=2026-01-31",):
            return {"ok": False, "code": "argument_not_allowed", "error": "x"}
        return {"ok": True, "unit": "u", "arguments": {"batch": "2026-01-31"}}

    def invalidate(self):
        pass


def test_views_need_read_and_orders_need_action(api, monkeypatch):
    from app.actuators.plugin_manager import PluginManagerActuator
    from app.actuators.tool_manager import ToolManagerActuator

    client, main, _ = api

    class NoExecPlugins:
        def is_exec_plugin(self, name):
            return False

    tool_manager = ToolManagerActuator(FakeToolsClient(), [], 200, 65536)
    monkeypatch.setitem(main.registry.actuators, "tool_manager", tool_manager)
    monkeypatch.setitem(main.registry.actuators, "plugin_manager", PluginManagerActuator(NoExecPlugins(), tool_manager))
    lines = []
    monkeypatch.setattr(main.AUDIT_LOGGER, "info", lambda text, *args: lines.append(text % args))
    invoke, direct = "/v1/actuators/plugin_manager/invoke", "/v1/actuators/tool_manager"
    view = {"plugin": "demo", "action": "batches.view"}
    order = {"plugin": "demo", "action": "undo.order", "arguments": {"batch": "2026-01-31"}}
    named = {"tool": "demo", "order": "undo", "arguments": {"batch": "2026-01-31"}}

    assert post(client, invoke, READ, view).json()["data"] == {"formato": 1, "filas": []}
    assert post(client, f"{direct}/view", READ, {"tool": "demo", "view": "batches"}).json()["ok"]
    for body in (order, {**order, "simulate": True}):
        assert post(client, invoke, READ, body).status_code == 403
        assert post(client, invoke, ACTION, body).json()["ok"]
    for action in ("order", "simulate_order"):
        assert post(client, f"{direct}/{action}", READ, named).status_code == 403
        assert post(client, f"{direct}/{action}", ACTION, named).json()["ok"]
    assert sum("arguments={'batch': '2026-01-31'}" in line for line in lines) == 4
    assert any("tool='demo' order='undo'" in line for line in lines)

    lines.clear()
    bad = {**order, "arguments": {"batch": "secret-text"}}
    assert post(client, invoke, ACTION, bad).json()["code"] == "argument_not_allowed"
    assert "secret-text" not in "".join(lines) and "ok=False" in lines[-1]


def test_audit_names_the_token(api):
    import logging

    client, main, _ = api
    records = []

    class Collect(logging.Handler):
        def emit(self, record):
            records.append(record.getMessage())

    collector = Collect()
    main.AUDIT_LOGGER.addHandler(collector)
    try:
        post(client, "/v1/actuators/echo/run", ACTION)
        post(client, "/v1/actuators/echo/run", READ)
    finally:
        main.AUDIT_LOGGER.removeHandler(collector)
    assert any("token=actor" in r and "ok=True" in r for r in records)
    assert any("token=reader denied scope=read required=action" in r for r in records)


# ------------------------------------------------------------------ cert info


def test_certificate_info_missing_and_disabled(tmp_path):
    from app.core.tls_info import CertificateInfo

    assert CertificateInfo(False, "x").describe() == {"enabled": False}
    info = CertificateInfo(True, str(tmp_path / "none.crt")).describe()
    assert info["enabled"] and info["available"] is False


# ------------------------------------------------------------------ token tool


def load_token_tool():
    spec = importlib.util.spec_from_file_location("token_tool", HA4LINUX / "packaging/assets/ha4linux-token.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_token_tool(tmp_path, capsys):
    tool = load_token_tool()
    path = tmp_path / "config.json"
    path.write_text(json.dumps({"api": {"token": LEGACY}}))
    path.chmod(0o640)
    assert tool.main(["--config", str(path), "add", "monitor-read", "read"]) == 0
    token = capsys.readouterr().out.strip()
    data = json.loads(path.read_text())
    assert data["api"]["token"] == LEGACY
    assert data["api"]["tokens"] == [
        {"name": "monitor-read", "sha256": hashlib.sha256(token.encode()).hexdigest(), "scope": "read"}
    ]
    assert token not in path.read_text()
    assert path.stat().st_mode & 0o777 == 0o640
    with pytest.raises(SystemExit):
        tool.main(["--config", str(path), "add", "monitor-read", "action"])
    with pytest.raises(SystemExit):
        tool.main(["--config", str(path), "add", "legacy", "read"])
    tool.main(["--config", str(path), "list"])
    assert capsys.readouterr().out == "monitor-read\tread\n"
    assert tool.main(["--config", str(path), "remove", "monitor-read"]) == 0
    assert json.loads(path.read_text())["api"]["tokens"] == []
    assert parse_token_entries([{"name": "x", "sha256": hash_token(token), "scope": "read"}])
