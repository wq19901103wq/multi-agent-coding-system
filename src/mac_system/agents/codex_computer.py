"""Resolve the reviewed Computer Use registration or a signed desktop upgrade."""

from __future__ import annotations

import hashlib
import json
import os
import plistlib
import re
import subprocess
from pathlib import Path
from typing import Any
from xml.parsers.expat import ExpatError

_APP = Path("/Applications/ChatGPT.app")
_PLUGIN = "unified-computer-use"
_MANIFEST = ".codex-plugin/plugin.json"
# Desktop generates these values outside the signed template. Pin the static
# environment, including policy, tool overrides, code and service entry points.
# Only the four fields checked individually below vary with user or release.
_STATIC_ENV_SHA256 = "eb5664aaf5b34c92c7c66a9e20dba22d4ddbe45a0dece6c9a38de76e5135b8ab"


def _version(value: str) -> tuple[int, ...]:
    if not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", value):
        raise ValueError("Invalid desktop version")
    return tuple(map(int, value.split(".")))


def _verify_signature(path: Path, identifier: str) -> None:
    requirement = (
        f'=anchor apple generic and identifier "{identifier}" '
        'and certificate leaf[subject.OU] = "2DC432GLL2"'
    )
    subprocess.run(
        ["/usr/bin/codesign", "--verify", "--strict", "-R", requirement, str(path)],
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        check=True, timeout=10,
    )


def _unique_fields(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("Ambiguous registration")
    return result


def _check_environment(env: dict[str, str], home: Path, version: str) -> None:
    if not isinstance(env, dict):
        raise ValueError("Invalid desktop environment")
    modules = _APP / "Contents/Resources/cua_node/lib/node_modules"
    expected = {
        "BROWSER_USE_CODEX_APP_VERSION": version,
        "CODEX_HOME": str(home),
        "NODE_REPL_TRUSTED_CODE_PATHS": f"{home}:{modules}",
        "SKY_CUA_SERVICE_PATH": str(home / "computer-use/Codex Computer Use.app"),
    }
    static = env.copy()
    for key, value in expected.items():
        if static.pop(key) != value:
            raise ValueError("Unexpected desktop binding")
    raw = json.dumps(static, sort_keys=True, separators=(",", ":")).encode()
    if hashlib.sha256(raw).hexdigest() != _STATIC_ENV_SHA256:
        raise ValueError("Unreviewed desktop environment")


def _signed_upgrade(home: Path, cache: Path, bundled: Path, version: str) -> tuple[dict, float]:
    binary = _APP / "Contents/Resources/cua_node/bin/node_repl"
    helper = home / "computer-use/Codex Computer Use.app"
    installed = cache / version
    config = installed / ".mcp.json"
    manifest = installed / _MANIFEST
    info = _APP / "Contents/Info.plist"
    files = (config, manifest, binary, helper, info, bundled / _MANIFEST, bundled / ".mcp.json")

    def snapshot() -> list[tuple[int, int, int, int]]:
        stamps = []
        for path in files:
            if path.resolve(strict=True) != path:
                raise ValueError("Redirected desktop plugin")
            stat = path.stat()
            stamps.append((stat.st_dev, stat.st_ino, stat.st_ctime_ns, stat.st_mtime_ns))
        return stamps

    before = snapshot()
    _verify_signature(_APP, "com.openai.codex")
    _verify_signature(binary, "node_repl")
    _verify_signature(helper, "com.openai.sky.CUAService")
    raw = manifest.read_bytes()
    plugin = json.loads(raw)
    if (raw != (bundled / _MANIFEST).read_bytes()
            or plugin["name"] != _PLUGIN or plugin["version"] != version
            or plugin["mcpServers"] != "./.mcp.json"
            or plistlib.loads(info.read_bytes())["CFBundleShortVersionString"] != version):
        raise ValueError("Mismatched desktop plugin")

    # The signed template is disabled. Desktop specializes only these fields
    # when registering it. Match the entire remainder, including tool limits.
    actual = json.loads(config.read_bytes(), object_pairs_hook=_unique_fields)
    spec = actual["mcpServers"]["cua_repl"]
    _check_environment(spec["env"], home, version)
    expected = json.loads((bundled / ".mcp.json").read_bytes())
    expected["mcpServers"]["cua_repl"].update(
        command=str(binary), args=["--require-browser-access"], enabled=True,
        env_vars=["BROWSER_USE_ACCESS_EXECUTOR_ID", "BROWSER_USE_ACCESS_PIPE_PATH",
                  "BROWSER_USE_ACCESS_VERIFYING_IDENTITY"],
        env=spec["env"],
    )
    if json.dumps(actual, sort_keys=True) != json.dumps(expected, sort_keys=True):
        raise ValueError("Unexpected desktop registration")
    if snapshot() != before:
        raise ValueError("Desktop plugin changed during verification")
    # An installer can preserve old modification times when replacing a file.
    return spec, max(max(ctime, mtime) for _, _, ctime, mtime in before) / 1e9


def _resolve_registration() -> tuple[dict, float]:
    config = Path(os.environ["MAC_CUA_CONFIG"])
    hashes = os.environ["MAC_CUA_SHA256"]
    if not re.fullmatch(r"[0-9a-f]{64}(:[0-9a-f]{64}){2}", hashes):
        raise ValueError("Invalid Computer Use pin")
    home = Path.home() / ".codex"
    cache = home / "plugins/cache/openai-bundled" / _PLUGIN
    bundled = _APP / "Contents/Resources/plugins/openai-bundled/plugins" / _PLUGIN
    # A custom installation never opts into following the desktop app.
    if config.parent.parent == cache and config.name == ".mcp.json" and bundled.is_dir():
        version = json.loads((bundled / _MANIFEST).read_bytes())["version"]
        if _version(version) > _version(config.parent.name):
            return _signed_upgrade(home, cache, bundled, version)

    plugin_hash, config_hash, binary_hash = hashes.split(":")
    plugin = config.parent / _MANIFEST
    raw = config.read_bytes()
    if (hashlib.sha256(raw).hexdigest() != config_hash
            or hashlib.sha256(plugin.read_bytes()).hexdigest() != plugin_hash):
        raise ValueError("Unrecognized Computer Use registration")
    spec = json.loads(raw)["mcpServers"]["cua_repl"]
    binary = Path(spec["command"])
    if hashlib.sha256(binary.read_bytes()).hexdigest() != binary_hash:
        raise ValueError("Unrecognized Computer Use executable")
    return spec, max(path.stat().st_mtime for path in (config, plugin, binary))


def computer_registration() -> tuple[dict, float] | None:
    """Return the launch spec and latest modification time, or require manual approval."""
    try:
        return _resolve_registration()
    except (OSError, ValueError, TypeError, KeyError, AttributeError, RuntimeError,
            subprocess.SubprocessError, plistlib.InvalidFileException, ExpatError):
        return None
