import hashlib
import json
import os
import plistlib
import subprocess
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from mac_system.agents import codex_computer
from mac_system.agents.codex_runtime import _verified_computer_bridge


@pytest.fixture
def desktop(tmp_path, monkeypatch):
    root = tmp_path.resolve()
    home = root / ".codex"
    app = root / "ChatGPT.app"
    resources = app / "Contents/Resources"
    binary = resources / "cua_node/bin/node_repl"
    binary.parent.mkdir(parents=True)
    binary.write_bytes(b"updated executable")
    helper = home / "computer-use/Codex Computer Use.app"
    helper.mkdir(parents=True)
    cache = home / "plugins/cache/openai-bundled/unified-computer-use"
    bundled = resources / "plugins/openai-bundled/plugins/unified-computer-use"
    version = "26.10.100"
    installed = cache / version
    pin = cache / "26.9.999/.mcp.json"
    for directory in (installed, bundled):
        (directory / ".codex-plugin").mkdir(parents=True)
        (directory / ".codex-plugin/plugin.json").write_text(json.dumps({
            "name": "unified-computer-use", "mcpServers": "./.mcp.json", "version": version,
        }))
    (app / "Contents/Info.plist").write_bytes(plistlib.dumps({"CFBundleShortVersionString": version}))
    template = {"command": "node", "enabled": False, "args": [], "enabled_tools": ["js"]}
    (bundled / ".mcp.json").write_text(json.dumps({"mcpServers": {"cua_repl": template}}))
    env = {
        "CODEX_HOME": str(home), "BROWSER_USE_CODEX_APP_VERSION": version,
        "NODE_REPL_TRUSTED_CODE_PATHS": f"{home}:{resources}/cua_node/lib/node_modules",
        "SKY_CUA_SERVICE_PATH": str(helper),
    }
    spec = {
        **template, "command": str(binary), "args": ["--require-browser-access"], "enabled": True,
        "env": env, "env_vars": ["BROWSER_USE_ACCESS_EXECUTOR_ID", "BROWSER_USE_ACCESS_PIPE_PATH",
                                  "BROWSER_USE_ACCESS_VERIFYING_IDENTITY"],
    }
    config = installed / ".mcp.json"
    config.write_text(json.dumps({"mcpServers": {"cua_repl": spec}}))
    monkeypatch.setenv("HOME", str(root))
    monkeypatch.setenv("MAC_CUA_CONFIG", str(pin))
    monkeypatch.setenv("MAC_CUA_SHA256", ":".join(["a" * 64] * 3))
    monkeypatch.setattr(codex_computer, "_APP", app)
    monkeypatch.setattr(codex_computer, "_STATIC_ENV_SHA256", hashlib.sha256(b"{}").hexdigest())
    verify = Mock()
    monkeypatch.setattr(codex_computer, "subprocess", SimpleNamespace(
        run=verify, DEVNULL=subprocess.DEVNULL, SubprocessError=subprocess.SubprocessError,
    ))
    child = Mock()
    child.exe.return_value = str(binary)
    child.cmdline.return_value = [str(binary), *spec["args"]]
    child.create_time.return_value = config.stat().st_ctime + 60
    child.environ.return_value = dict(env)
    parent = Mock()
    parent.children.return_value = [child]
    monkeypatch.setattr("mac_system.agents.codex_runtime.psutil.Process", lambda pid: parent)
    return SimpleNamespace(app=app, binary=binary, helper=helper, pin=pin, config=config,
                           child=child, parent=parent, spec=spec, verify=verify,
                           identify=lambda: _verified_computer_bridge(42, child.create_time.return_value + 1))


def test_signed_upgrade_follows_bundle_without_repinning(desktop):
    d = desktop
    (d.pin.parent.parent / "99.99.99").mkdir()
    assert not d.pin.exists()
    assert d.identify() is d.child
    assert not d.pin.exists() and os.environ["MAC_CUA_CONFIG"] == str(d.pin)
    assert d.verify.call_count == 3
    for call, path, identifier in zip(d.verify.call_args_list, (d.app, d.binary, d.helper),
                                      ("com.openai.codex", "node_repl", "com.openai.sky.CUAService")):
        command = call.args[0]
        assert command[:4] == ["/usr/bin/codesign", "--verify", "--strict", "-R"]
        assert command[-1] == str(path) and call.kwargs["check"] and call.kwargs["timeout"] > 0
        assert f'anchor apple generic and identifier "{identifier}"' in command[4]
        assert 'certificate leaf[subject.OU] = "2DC432GLL2"' in command[4]
    # The old release can also remain on disk alongside the active version.
    d.pin.parent.mkdir()
    d.pin.write_text("{}")
    assert d.identify() is d.child
    d.parent.children.return_value = [d.child, d.child]
    assert d.identify() is None


@pytest.mark.parametrize("position", [0, 1, 2])
def test_each_signature_is_required_even_after_success(desktop, position):
    assert desktop.identify() is desktop.child
    desktop.verify.side_effect = [None] * position + [subprocess.CalledProcessError(1, "codesign")]
    assert desktop.identify() is None


@pytest.mark.parametrize("change", [
    "missing-pin", "malformed-pin", "custom-path", "same-version", "downgrade",
    "timeout", "unavailable", "symlink", "manifest", "during-verification", "old-process",
    "app-version", "child-env", "injected-env", "duplicate-key",
])
def test_unverified_upgrade_requires_manual_approval(desktop, monkeypatch, change):
    d = desktop
    if change == "missing-pin":
        monkeypatch.delenv("MAC_CUA_CONFIG")
    elif change == "malformed-pin":
        monkeypatch.setenv("MAC_CUA_SHA256", "bad:bad:bad")
    elif change == "custom-path":
        monkeypatch.setenv("MAC_CUA_CONFIG", str(d.app / "26.9.999/.mcp.json"))
    elif change == "same-version":
        monkeypatch.setenv("MAC_CUA_CONFIG", str(d.config))
    elif change == "downgrade":
        monkeypatch.setenv("MAC_CUA_CONFIG", str(d.pin.parent.parent / "27.1.1/.mcp.json"))
    elif change == "timeout":
        d.verify.side_effect = subprocess.TimeoutExpired("codesign", 10)
    elif change == "unavailable":
        d.verify.side_effect = FileNotFoundError()
    elif change == "symlink":
        moved = d.config.rename(d.config.with_name("redirected"))
        d.config.symlink_to(moved)
    elif change == "manifest":
        manifest = d.config.parent / ".codex-plugin/plugin.json"
        manifest.write_bytes(manifest.read_bytes() + b" ")
    elif change == "during-verification":
        d.verify.side_effect = lambda *args, **kwargs: d.binary.write_bytes(b"replaced")
    elif change == "old-process":
        d.child.create_time.return_value -= 120
    elif change == "app-version":
        (d.app / "Contents/Info.plist").write_bytes(plistlib.dumps({"CFBundleShortVersionString": "27.1.1"}))
    elif change == "child-env":
        d.child.environ.return_value["CODEX_HOME"] = "other"
    elif change == "injected-env":
        d.child.environ.return_value["NODE_OPTIONS"] = "--require other.js"
    elif change == "duplicate-key":
        d.config.write_text('{"mcpServers":{},' + d.config.read_text()[1:])
    assert d.identify() is None


@pytest.mark.parametrize("field,value", [
    ("command", "/tmp/node_repl"), ("args", ["--other"]), ("enabled_tools", ["other"]),
    ("env_vars", ["NODE_OPTIONS"]), ("enabled", 1), ("extra", True),
    ("env", {"CUA_REPL_CONFIRMATION_POLICY_CONFIG": "changed"}),
    ("env", {"BROWSER_USE_CODEX_APP_VERSION": "26.9.999"}),
    ("env", {"SKY_CUA_SERVICE_PATH": "/tmp/other.app"}),
    ("env", {"NODE_REPL_TRUSTED_CODE_PATHS": "/tmp"}),
])
def test_matching_child_cannot_legitimize_changed_registration(desktop, field, value):
    d = desktop
    if field == "env":
        d.spec["env"].update(value)
    else:
        d.spec[field] = value
    d.child.exe.return_value = d.spec["command"]
    d.child.cmdline.return_value = [d.spec["command"], *d.spec["args"]]
    d.child.environ.return_value = d.spec["env"]
    d.config.write_text(json.dumps({"mcpServers": {"cua_repl": d.spec}}))
    assert d.identify() is None
