"""Separate billing and project limits shared by MAC processes and event loops."""
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager, contextmanager
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import tempfile
from time import monotonic, monotonic_ns
from uuid import uuid4

from mac_system.agents.billing import CLOUDS, billing_cloud

DEFAULT_PROJECT_LIMIT = 4
MAX_PROJECT_LIMIT = 16
PROJECT_LIMIT_KEY = "delegation_concurrency"


def project_limit(project) -> int:
    value = (project.context or {}).get(PROJECT_LIMIT_KEY)
    if type(value) is int and 1 <= value <= MAX_PROJECT_LIMIT:
        return value
    return DEFAULT_PROJECT_LIMIT


class CapacityBusy(RuntimeError):
    """Local contention must never be treated as provider quota exhaustion."""


class LimitCommandError(ValueError):
    """Public feedback for a rejected administration command."""


class QueueStopped(RuntimeError):
    """The user or host stopped a lead before its native turn started."""


def _valid_name(value):
    return isinstance(value, str) and re.fullmatch("[a-z0-9][a-z0-9_-]{0,63}", value)


def config_path(settings) -> Path:
    return Path(settings.agent_config_path).resolve().parent / ".mac" / "cloud-limits.json"


def _read(path):
    try:
        data = json.loads(path.read_bytes())
    except FileNotFoundError:
        return {}
    except ValueError as exc:
        raise RuntimeError("云厂商并发配置无法读取") from exc
    if not isinstance(data, dict) or not isinstance(data.get("limits"), dict):
        raise RuntimeError("云厂商并发配置格式不正确")
    bindings = data.get("accounts", {})
    if not isinstance(bindings, dict) or not all(
        _valid_name(name) for name in (*data["limits"], *bindings.values())
    ):
        raise RuntimeError("计费账号别名不正确")
    for value in data["limits"].values():
        if value is not None and (type(value) is not int or value < 1):
            raise RuntimeError("并发上限必须是正整数或 null")
    return data


def account(settings, provider, *, project_context=None, profile=None):
    config = _read(config_path(settings))
    if not config:
        return None  # Hosts without this setting retain the original execution path.
    cloud = billing_cloud(settings, provider, project_context=project_context, profile=profile)
    bindings = config.get("accounts", {})
    # Optional operator-defined aliases distinguish independent subscriptions
    # or group different clients that bill the same account.
    name = bindings.get(f"{provider}:{cloud}", bindings.get(provider, cloud))
    if name is None:
        return None
    if not _valid_name(name):
        raise RuntimeError("计费账号别名不正确")
    return name


@contextmanager
def _locked(path, *, project=False):
    directory = path.parent / ("project-slots" if project else "cloud-slots")
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    # No await, network calls or session access inside this short critical section.
    with (directory / ".lock").open("a") as guard:
        fcntl.flock(guard, fcntl.LOCK_EX)
        yield directory


def _usage(directory, name):
    running, waiting = 0, []
    for ticket in sorted(directory.glob(name + ".*")):
        # A ticket's owner holds a separate lock for the entire attempt. Even
        # after SIGKILL, the kernel releases it without a PID/TTL heuristic.
        with ticket.open("rb") as handle:
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                if handle.read(1) == b"1":
                    running += 1
                else:
                    waiting.append(ticket)
            else:
                ticket.unlink()
    return running, waiting


def _status(directory, config, name):
    running, waiting = _usage(directory, name)
    limit = config.get("limits", {}).get(name)
    return {"account": name, "limit": limit, "running": running, "waiting": len(waiting),
            "busy": limit is not None and running + len(waiting) >= limit}


def capacity(settings, name):
    if not name:
        return {}
    path = config_path(settings)
    with _locked(path) as directory:
        return _status(directory, _read(path), name)


def _project_key(project):
    return hashlib.sha256(project.id.encode()).hexdigest()


def project_capacity(settings, project):
    with _locked(config_path(settings), project=True) as directory:
        used, waiting = _usage(directory, _project_key(project))
    return {"limit": project_limit(project), "running": used, "waiting": len(waiting)}


@asynccontextmanager
async def project_slot(settings, project, *, nested, deadline, on_wait):
    # Never queue a child behind its own parent. The parent can be waiting
    # for the child to finish before it releases its slot.
    queued_at = None

    async def queued():
        nonlocal queued_at
        queued_at = monotonic()
        if on_wait:
            await on_wait()

    async with slot(settings, _project_key(project), project_cap=project_limit(project),
                    wait=not nested, deadline=deadline, on_wait=queued):
        # Exclude startup and subsequent billing-account waits.
        yield 0 if queued_at is None else round(1000 * (monotonic() - queued_at))


def limit_command(service, open_id: str, argument: str) -> str:
    """A private operator command. Never derive global authority from project membership."""
    path = config_path(service.settings)
    human_id = service.get_human_id(open_id)
    args = argument.casefold().split()
    with _locked(path) as directory:
        config = _read(path)
        if not open_id or not human_id or config.get("admin_human_id") != human_id:
            raise LimitCommandError("仅主机配置的管理员可在私聊中查看或修改全局并发。")
        limits = config["limits"]
        names = list(dict.fromkeys([*CLOUDS, *limits, *config.get("accounts", {}).values()]))
        if args:
            if len(args) != 2 or args[0] not in names or (
                    args[1] != "off" and not re.fullmatch(r"[1-9][0-9]{0,8}", args[1])):
                raise LimitCommandError("请用 /limit 查看计费账号，再发送 /limit kimi 1 或 /limit kimi off。")
            key, value = args
            limits[key] = None if value == "off" else int(value)
            tmp = tempfile.NamedTemporaryFile("w", dir=path.parent, delete=False)
            try:
                with tmp:
                    json.dump(config, tmp, ensure_ascii=False, indent=2)
                    tmp.flush()
                    os.fsync(tmp.fileno())
                os.replace(tmp.name, path)
            finally:
                Path(tmp.name).unlink(missing_ok=True)
        lines = ["设置已全局生效，运行中的任务会继续。" if args else "所有项目和助手共享同一计费账号的名额。"]
        for name in names:
            status = _status(directory, config, name)
            label = CLOUDS.get(name, name)
            lines.append(f"- {label} `{name}` · 使用 {status['running']} · 上限 "
                         f"{status['limit'] or '不限'} · 排队 {status['waiting']}")
    return "\n".join(lines + ["\n升级后发送 `/limit kimi 5` 调整上限，`/limit kimi off` 解除本地限制。"])


@asynccontextmanager
async def slot(settings, name, *, ancestors=(), deadline=None, on_wait=None, wait=True, stop=None,
               project_cap=None):
    """Acquire in arrival order. Keep counting active clients even while unlimited."""
    if not name:
        yield
        return
    path = config_path(settings)
    ticket = handle = None
    try:
        while True:
            if stop is not None and stop.is_set():
                raise QueueStopped
            if deadline is not None and monotonic() >= deadline:
                raise asyncio.TimeoutError
            with _locked(path, project=project_cap is not None) as directory:
                limit = project_cap if project_cap is not None else _read(path).get("limits", {}).get(name)
                if handle is None:
                    ticket = directory / f"{name}.{monotonic_ns():022d}-{uuid4().hex}"
                    handle = ticket.open("xb", buffering=0)
                    fcntl.flock(handle, fcntl.LOCK_EX)
                running, waiting = _usage(directory, name)
                if limit is None or running + waiting.index(ticket) < limit:
                    handle.write(b"1")
                    break
                if not wait or name in ancestors:
                    if project_cap is not None:
                        raise CapacityBusy("项目并发名额已占满，为避免子任务与父任务互相等待，本次未启动。")
                    raise CapacityBusy(f"{name} 并发名额已占满，为避免互相等待，本次未启动。")
            if on_wait:
                await on_wait()
                on_wait = None
            await asyncio.sleep(0.2 if deadline is None else min(0.2, max(0, deadline - monotonic())))
        yield
    finally:
        if handle is not None:
            # Closing always releases the kernel lease, even when cleanup fails.
            with handle:
                with _locked(path, project=project_cap is not None):
                    ticket.unlink(missing_ok=True)
