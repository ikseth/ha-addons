"""Root helper of ha4 plugins: policy, security checks, manifests, execution and actions."""

from __future__ import annotations

import importlib.util
import json
import os
import shutil
import stat
import textwrap
from pathlib import Path

import pytest

pytest.importorskip("yaml")

REPO = Path(__file__).resolve().parents[2]
ASSETS = REPO / "ha4linux/packaging/assets"
EXAMPLE = REPO / "ha4linux/plugin-examples/heartbeat-file"


def load_helper():
    spec = importlib.util.spec_from_file_location("plugins_root", ASSETS / "ha4linux-plugins-root.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def h(tmp_path, monkeypatch):
    helper = load_helper()
    plugins = tmp_path / "plugins.d"
    conf = tmp_path / "plugins.conf.d"
    plugins.mkdir()
    conf.mkdir()
    for directory in (tmp_path, plugins, conf):
        directory.chmod(0o755)
    monkeypatch.setattr(helper, "PLUGINS_DIR", plugins)
    monkeypatch.setattr(helper, "PLUGINS_CONF_DIR", conf)
    monkeypatch.setattr(helper, "TRUSTED_UID", os.getuid())
    monkeypatch.setattr(helper, "PARENTS_STOP", tmp_path)
    return helper


def policy(h, **overrides):
    config = {
        "modules": {"plugins": {"enabled": True, "allowed": ["*"]}},
        "actuators": {"plugins": {"enabled": True, "allowed_actions": {}}},
    }
    for key, value in overrides.items():
        section, name = key.split("__")
        config[section]["plugins"][name] = value
    return h.Policy(config)


def make_plugin(h, name, manifest, scripts=None):
    root = h.PLUGINS_DIR / name
    (root / "bin").mkdir(parents=True)
    root.chmod(0o755)
    (root / "bin").chmod(0o755)
    (root / "ha4-plugin.yaml").write_text(textwrap.dedent(manifest), encoding="utf-8")
    (root / "ha4-plugin.yaml").chmod(0o644)
    for script, body in (scripts or {}).items():
        path = root / "bin" / script
        path.write_text("#!/bin/sh\n" + textwrap.dedent(body), encoding="utf-8")
        path.chmod(0o755)
    return root


SIMPLE = """\
contract: 1
name: {name}
version: 0.1.0
collect: {{command: [bin/collect], timeout: 2s}}
sensors:
  - {{name: thing, unit: "%"}}
actions:
  - {{name: poke, command: [bin/act], simulable: true, timeout: 2s}}
  - {{name: stay, command: [bin/act], simulable: false}}
"""


def simple(h, name="demo", collect='echo \'{"contract":1,"readings":[{"sensor":"thing","status":"ok","value":5}]}\'\n',
           act='echo "{\\"ok\\": true, \\"summary\\": \\"$HA4_PLUGIN_SIMULATE${1:+ $1}\\"}"\n'):
    return make_plugin(h, name, SIMPLE.format(name=name), {"collect": collect, "act": act})


def install_example(h):
    target = h.PLUGINS_DIR / "heartbeat-file"
    shutil.copytree(EXAMPLE, target)
    for path in [target, *target.rglob("*")]:
        path.chmod(0o755 if path.is_dir() or path.parent.name == "bin" else 0o644)
    return target


# --------------------------------------------------------------------- policy


def test_policy_defaults_are_closed(h):
    p = h.Policy({})
    assert not p.module_enabled and not p.actuator_enabled
    assert p.allowed == [] and not p.allow_all and p.user == "ha4plugin"
    assert not p.action_allowed("demo", "poke")


def test_policy_readonly_disables_actions(h):
    p = h.Policy({"readonly_mode": True, "actuators": {"plugins": {"enabled": True, "allowed_actions": {"demo": ["poke"]}}}})
    assert not p.actuator_enabled and not p.action_allowed("demo", "poke")


def test_policy_filters_invalid_names(h):
    p = h.Policy({"modules": {"plugins": {"allowed": ["ok-name", "../x", "Bad"], "user": "root!"}}})
    assert p.allowed == ["ok-name"] and p.user == "ha4plugin"


# ------------------------------------------------------------------ inventory


def test_inventory_lists_valid_and_invalid(h):
    simple(h, "demo")
    make_plugin(h, "wrong-name", SIMPLE.format(name="other"))
    bad = simple(h, "writable")
    (bad / "bin" / "collect").chmod(0o775)
    result = h.inventory(policy(h, actuators__allowed_actions={"demo": ["poke"]}))
    assert result["ok"] and result["contract"] == 1
    names = {p["name"]: p for p in result["plugins"]}
    assert list(names) == ["demo"]
    demo = names["demo"]
    assert demo["collect"] == {"interval": 60, "timeout": 2}
    assert "command" not in demo["actions"][0]
    assert [a["allowed"] for a in demo["actions"]] == [True, False]
    invalid = {i["name"]: i["code"] for i in result["invalid"]}
    assert invalid == {"wrong-name": "manifest_invalid", "writable": "insecure"}


def test_inventory_explicit_allowlist(h):
    simple(h, "demo")
    simple(h, "hidden")
    result = h.inventory(policy(h, modules__allowed=["demo", "absent"]))
    assert [p["name"] for p in result["plugins"]] == ["demo"]
    assert result["invalid"] == [{"name": "absent", "code": "not_found", "reason": result["invalid"][0]["reason"]}]


def test_inventory_disabled(h):
    with pytest.raises(h.HelperError) as exc:
        h.inventory(h.Policy({}))
    assert exc.value.code == "disabled"


# -------------------------------------------------------------------- security


def test_symlink_is_insecure(h):
    root = simple(h, "demo")
    (root / "bin" / "link").symlink_to("/bin/sh")
    with pytest.raises(h.PluginError) as exc:
        h.load_plugin("demo")
    assert exc.value.code == "insecure" and "symbolic link" in exc.value.message


def test_wrong_owner_is_insecure(h, monkeypatch):
    simple(h, "demo")
    monkeypatch.setattr(h, "TRUSTED_UID", os.getuid() + 1)
    with pytest.raises(h.PluginError) as exc:
        h.load_plugin("demo")
    assert exc.value.code == "insecure" and "not owned by root" in exc.value.message


def test_writable_parent_is_insecure(h):
    simple(h, "demo")
    h.PLUGINS_DIR.chmod(0o775)
    with pytest.raises(h.PluginError) as exc:
        h.load_plugin("demo")
    assert exc.value.code == "insecure"


def test_setuid_is_insecure(h):
    root = simple(h, "demo")
    (root / "bin" / "collect").chmod(0o4755)
    if not (root / "bin" / "collect").stat().st_mode & stat.S_ISUID:
        pytest.skip("filesystem ignores setuid")
    with pytest.raises(h.PluginError) as exc:
        h.load_plugin("demo")
    assert exc.value.code == "insecure"


def test_plugin_directory_symlink_is_insecure(h, tmp_path):
    real = tmp_path / "elsewhere"
    real.mkdir()
    (h.PLUGINS_DIR / "demo").symlink_to(real)
    with pytest.raises(h.PluginError) as exc:
        h.load_plugin("demo")
    assert exc.value.code == "insecure"


def test_writable_plugin_config_is_insecure(h):
    simple(h, "demo")
    conf = h.PLUGINS_CONF_DIR / "demo.json"
    conf.write_text("{}")
    conf.chmod(0o666)
    result = h.collect(policy(h), "demo")
    assert result["plugin"]["error"]["code"] == "insecure"


# ------------------------------------------------------------------- manifests


@pytest.mark.parametrize(
    "manifest, fragment",
    [
        ("contract: 2\nname: demo\n", "unsupported contract"),
        ("contract: 1\nname: demo\nplatforms: [windows]\n", "platform"),
        ("contract: 1\nname: demo\ncollect: {command: [/bin/sh]}\nsensors: [{name: a}]\n", "relative"),
        ("contract: 1\nname: demo\ncollect: {command: [../../x]}\nsensors: [{name: a}]\n", "outside"),
        ("contract: 1\nname: demo\ncollect: {command: bin/x}\nsensors: [{name: a}]\n", "non-empty list"),
        ("contract: 1\nname: demo\nsensors: [{name: a}]\n", "no collect"),
        ("contract: 1\nname: demo\ncollect: {command: [bin/x], interval: 2s}\n", "below"),
        ("contract: 1\nname: demo\nactions: [{name: a, command: [bin/x], params: [x]}]\n", "parameters"),
        ("contract: 1\nname: demo\nactions: [{name: a, command: [bin/x]}, {name: a, command: [bin/x]}]\n", "duplicated"),
        ("contract: 1\nname: demo\ntarget: {kind: cloud}\n", "target.kind"),
        ("- not a mapping\n", "mapping"),
    ],
)
def test_manifest_rejections(h, manifest, fragment):
    make_plugin(h, "demo", manifest)
    with pytest.raises(h.PluginError) as exc:
        h.load_plugin("demo")
    assert exc.value.code == "manifest_invalid" and fragment in exc.value.message


def test_manifest_caps_timeouts_and_device_target(h):
    make_plugin(h, "demo", """\
        contract: 1
        name: demo
        target: {kind: device, device_type: ups}
        collect: {command: [bin/c], timeout: 5m, interval: 2d}
        sensors: [{name: battery}]
        actions: [{name: test, command: [bin/a], timeout: 1h}]
    """)
    manifest = h.load_plugin("demo")
    assert manifest["collect"]["timeout"] == h.SENSOR_TIMEOUT_MAX
    assert manifest["collect"]["interval"] == h.INTERVAL_MAX
    assert manifest["actions"][0]["timeout"] == h.ACTION_TIMEOUT_MAX
    assert manifest["actions"][0]["modifies"] is True
    assert manifest["target"] == {"kind": "device", "device_type": "ups"}


# --------------------------------------------------------------------- collect


def test_collect_ok(h):
    simple(h, "demo")
    result = h.collect(policy(h), "demo")
    plugin = result["plugin"]
    assert result["ok"] and plugin["status"] == "ok" and plugin["error"] is None
    assert plugin["readings"] == [
        {"sensor": "thing", "instance": None, "status": "ok", "value": 5, "unit": "%", "summary": None, "metrics": {}}
    ]


@pytest.mark.parametrize(
    "body, code",
    [
        ("sleep 5\n", "timeout"),
        ("head -c 70000 /dev/zero | tr '\\0' 'x'\n", "output_too_large"),
        ("echo not json\n", "invalid_output"),
        ("echo '{\"readings\": []}'\n", "invalid_output"),
        ("echo boom >&2; exit 3\n", "plugin_failed"),
    ],
)
def test_collect_failures_are_plugin_errors(h, body, code):
    simple(h, "demo", collect=body)
    result = h.collect(policy(h), "demo")
    assert result["ok"] is True
    assert result["plugin"]["status"] == "error" and result["plugin"]["error"]["code"] == code


def test_collect_timeout_kills_the_process_group(h, tmp_path):
    marker = tmp_path / "survived"
    simple(h, "demo", collect=f"(sleep 3; touch {marker}) &\nsleep 5\n")
    result = h.collect(policy(h), "demo")
    assert result["plugin"]["error"]["code"] == "timeout"
    import time
    time.sleep(3.5)
    assert not marker.exists()


def test_collect_reports_bad_readings_and_keeps_good_ones(h):
    payload = {
        "contract": 1,
        "readings": [
            {"sensor": "thing", "status": "ok", "value": 1, "instance": "a", "metrics": {"x": 1, "bad key": 2, "y": [1]}},
            {"sensor": "thing", "status": "weird", "instance": "b"},
            {"sensor": "ghost", "status": "ok"},
            {"sensor": "thing", "status": "ok", "instance": "a"},
            {"sensor": "thing", "status": "ok", "instance": "bad instance"},
            {"sensor": "thing", "status": "ok", "instance": "c", "value": {"x": 1}},
            "nope",
        ],
    }
    simple(h, "demo", collect=f"cat <<'JSON'\n{json.dumps(payload)}\nJSON\n")
    plugin = h.collect(policy(h), "demo")["plugin"]
    assert plugin["status"] == "ok"
    readings = {r["instance"]: r for r in plugin["readings"]}
    assert readings["a"]["metrics"] == {"x": 1}
    assert readings["b"]["status"] == "error"
    assert readings["c"]["value"] is None
    assert len(plugin["problems"]) == 6


def test_collect_environment_is_clean(h, monkeypatch):
    monkeypatch.setenv("SECRET_FROM_CALLER", "leak")
    simple(h, "demo", collect="""\
        printf '{"contract":1,"readings":[{"sensor":"thing","status":"ok","summary":"%s|%s|%s|%s"}]}' \\
          "$SECRET_FROM_CALLER" "$HA4_PLUGIN_NAME" "$HA4_PLUGIN_CONFIG" "$(pwd)"
    """)
    (h.PLUGINS_CONF_DIR / "demo.json").write_text("{}")
    (h.PLUGINS_CONF_DIR / "demo.json").chmod(0o640)
    summary = h.collect(policy(h), "demo")["plugin"]["readings"][0]["summary"]
    assert summary == f"|demo|{h.PLUGINS_CONF_DIR / 'demo.json'}|{h.PLUGINS_DIR / 'demo'}"


def test_collect_not_allowed_or_disabled(h):
    simple(h, "demo")
    with pytest.raises(h.HelperError) as exc:
        h.collect(policy(h, modules__allowed=["other"]), "demo")
    assert exc.value.code == "plugin_not_allowed"
    with pytest.raises(h.HelperError) as exc:
        h.collect(h.Policy({}), "demo")
    assert exc.value.code == "disabled"


def test_privileged_needs_the_policy(h):
    make_plugin(h, "demo", SIMPLE.format(name="demo") + "privileged: true\n", {"collect": "exit 0\n", "act": "exit 0\n"})
    plugin = h.collect(policy(h), "demo")["plugin"]
    assert plugin["error"]["code"] == "privileged_not_allowed"
    manifest = h.load_plugin("demo")
    assert h.sensor_user(policy(h, modules__privileged=["demo"]), manifest) is None
    assert h.sensor_user(policy(h), dict(manifest, privileged=False)) == "ha4plugin"


def test_run_limited_refuses_root_or_missing_user(h, tmp_path):
    with pytest.raises(h.PluginError) as exc:
        h.run_limited(["/bin/true"], tmp_path, {}, 1, 100, user="root")
    assert exc.value.code == "insecure"
    with pytest.raises(h.PluginError) as exc:
        h.run_limited(["/bin/true"], tmp_path, {}, 1, 100, user="no-such-user-ha4")
    assert exc.value.code == "user_missing"


# ---------------------------------------------------------------------- invoke


def test_invoke_ok_and_simulated(h):
    simple(h, "demo")
    p = policy(h, actuators__allowed_actions={"demo": ["poke"]})
    result = h.invoke(p, "demo", "poke", simulate=False)
    assert result["ok"] and result["summary"] == "0" and result["simulated"] is False
    result = h.invoke(p, "demo", "poke", simulate=True)
    assert result["ok"] and result["summary"] == "1 --simulate" and result["simulated"] is True


def test_invoke_rejections(h):
    simple(h, "demo")
    p = policy(h, actuators__allowed_actions={"demo": ["poke", "stay", "ghost"]})
    with pytest.raises(h.HelperError) as exc:
        h.invoke(policy(h), "demo", "poke", False)
    assert exc.value.code == "action_not_allowed"
    with pytest.raises(h.HelperError) as exc:
        h.invoke(h.Policy({"readonly_mode": True}), "demo", "poke", False)
    assert exc.value.code == "disabled"
    assert h.invoke(p, "demo", "stay", True)["code"] == "not_simulable"
    assert h.invoke(p, "demo", "ghost", False)["code"] == "action_not_found"


def test_invoke_reports_action_failure_and_bad_output(h):
    simple(h, "demo", act='echo \'{"ok": false, "summary": "nope"}\'\n')
    p = policy(h, actuators__allowed_actions={"demo": ["poke"]})
    result = h.invoke(p, "demo", "poke", False)
    assert result["ok"] is False and result["code"] == "action_failed" and result["error"] == "nope"
    simple(h, "other", act="echo '[]'\n")
    p = policy(h, actuators__allowed_actions={"other": ["poke"]})
    assert h.invoke(p, "other", "poke", False)["code"] == "invalid_output"


# -------------------------------------------------------------------- dispatch


@pytest.mark.parametrize(
    "argv",
    [[], ["bogus"], ["collect"], ["collect", "a", "b"], ["invoke", "a"], ["invoke", "a", "b", "--force"], ["inventory", "x"]],
)
def test_dispatch_usage(h, argv):
    with pytest.raises(h.HelperError) as exc:
        h.dispatch(argv, policy(h))
    assert exc.value.code == "invalid_argument"


def test_dispatch_rejects_path_names(h):
    with pytest.raises(h.HelperError) as exc:
        h.dispatch(["collect", "../etc"], policy(h))
    assert exc.value.code == "invalid_argument"


def test_main_requires_root(h, capsys):
    if os.geteuid() == 0:
        pytest.skip("running as root")
    assert h.main(["inventory"]) == 1
    assert json.loads(capsys.readouterr().out)["code"] == "not_root"


# --------------------------------------------------------------- example plugin


def test_example_plugin(h, tmp_path):
    install_example(h)
    fresh, old, gone = tmp_path / "fresh", tmp_path / "old", tmp_path / "gone"
    fresh.write_text("")
    old.write_text("")
    os.utime(old, (0, 0))
    conf = h.PLUGINS_CONF_DIR / "heartbeat-file.json"
    conf.write_text(json.dumps({"files": [
        {"name": "fresh", "path": str(fresh), "warn_after": "1h", "fail_after": "2h"},
        {"name": "old", "path": str(old), "warn_after": "1h", "fail_after": "2h"},
        {"name": "gone", "path": str(gone)},
    ]}))
    conf.chmod(0o640)
    p = policy(h, actuators__allowed_actions={"heartbeat-file": ["selftest"]})
    plugin = h.collect(p, "heartbeat-file")["plugin"]
    assert plugin["status"] == "ok", plugin
    statuses = {r["instance"]: r["status"] for r in plugin["readings"]}
    assert statuses == {"fresh": "ok", "old": "fail", "gone": "down"}
    assert {r["unit"] for r in plugin["readings"]} == {"s"}
    simulated = h.invoke(p, "heartbeat-file", "selftest", simulate=True)
    assert simulated["ok"] and simulated["data"]["files"] == ["fresh", "old", "gone"]
    real = h.invoke(p, "heartbeat-file", "selftest", simulate=False)
    assert real["ok"] is False and real["data"]["missing"] == ["gone"]


def test_example_plugin_without_config(h):
    install_example(h)
    plugin = h.collect(policy(h), "heartbeat-file")["plugin"]
    assert plugin["status"] == "ok" and plugin["readings"] == []
