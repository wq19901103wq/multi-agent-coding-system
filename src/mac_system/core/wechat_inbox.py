"""Single bounded iLink receive operation; callers own retries and deduplication."""

from __future__ import annotations

import hashlib
import fcntl
import json
import os
from contextlib import contextmanager
from pathlib import Path
import tempfile
from typing import TYPE_CHECKING

import httpx

if TYPE_CHECKING:
    from mac_system.core.project_service import ProjectService


class InboxError(RuntimeError):
    """Receive failed without exposing provider response content."""


class StaleLoginError(InboxError):
    """The provider returned -14; the caller must apply login backoff."""


@contextmanager
def inbox_lock(settings):
    """Only one MAC process may consume the private account's update cursor."""
    path = settings.wechat_credentials_dir.expanduser() / ".mac-inbox.lock"
    with path.open("a") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield


def _path(service, account: dict) -> Path:
    identity = json.dumps([account["botId"], account["userId"]], ensure_ascii=True)
    name = hashlib.sha256(identity.encode()).hexdigest()
    return service.settings.wechat_credentials_dir.expanduser() / f"mac-inbox-{name}.json"


def _read(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise ValueError
        return data
    except FileNotFoundError:
        return {}
    except (OSError, ValueError):
        raise InboxError("Cannot read inbox state") from None


def _write(path: Path, data: dict) -> None:
    temporary = None
    try:
        fd, temporary = tempfile.mkstemp(prefix=".mac-inbox-", dir=path.parent)
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            os.fchmod(stream.fileno(), 0o600)
            json.dump(data, stream)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    except OSError:
        raise InboxError("Cannot save inbox state") from None
    finally:
        if temporary is not None:
            try:
                os.unlink(temporary)
            except FileNotFoundError:
                pass


def latest_context(service, account: dict) -> str | None:
    """Return only MAC's context for this exact account pair."""
    value = _read(_path(service, account)).get("context")
    return value if isinstance(value, str) and value else None


def last_contact_ms(service, account: dict) -> int:
    return int(_read(_path(service, account)).get("context_time") or 0)


def _message_id(value) -> str:
    """Keep iLink's uint64 IDs lossless. An empty ID cannot identify a message."""
    if type(value) is int:
        number = value
    elif isinstance(value, str) and len(value) <= 20 and value.isascii() and value.isdecimal():
        number = int(value)
    else:
        return ""
    return str(number) if 0 < number < 2**64 else ""


def _quoted_id(ref) -> str:
    # New clients send only svr_id. Older clients can include the original
    # message item. Never infer the target from a preview or quoted prose.
    if not isinstance(ref, dict):
        return ""
    original = ref.get("message_item")
    ids = set()
    for obj, key in ((ref, "svr_id"), (original, "msg_id")):
        value = obj.get(key) if isinstance(obj, dict) else None
        if isinstance(value, str):
            value = value.strip()
        # An unused optional field may be empty alongside a valid ID.
        # A malformed non-empty ID or two different IDs remain ambiguous.
        if value is not None and value != "":
            ids.add(_message_id(value))
    return ids.pop() if len(ids) == 1 else ""


def _text(message, account):
    if not isinstance(message, dict):
        return None
    if (type(message.get("message_type")) is not int or message["message_type"] != 1
            or ("message_state" in message and (
                type(message["message_state"]) is not int or message["message_state"] != 2))
            or message.get("group_id") not in (None, "")
            or message.get("from_user_id") != account["userId"]
            or message.get("to_user_id") != account["botId"]
            or message.get("delete_time_ms") not in (None, 0)):
        return None
    identifier = _message_id(message.get("message_id"))
    created = message.get("create_time_ms")
    if not identifier or type(created) is not int or created <= 0:
        return None
    items = message.get("item_list")
    if not isinstance(items, list) or len(items) != 1 or not isinstance(items[0], dict):
        return None
    item = items[0]
    if (type(item.get("type")) is not int or item["type"] != 1
            or item.get("is_completed", True) is not True
            or any(key.endswith("_item") and key != "text_item" for key in item)):
        return None
    content = item.get("text_item")
    if not isinstance(content, dict) or not isinstance(content.get("text"), str):
        return None
    reply = (identifier, created, content["text"])
    # Preserve an unusable reference as "" so it can never become a bare digit.
    if "ref_msg" in item:
        return (*reply, _quoted_id(item["ref_msg"]))
    return reply


async def receive_choices(service: ProjectService, on_reply) -> None:
    """Poll once, acknowledge the batch only after every callback succeeds."""
    from mac_system.core.wechat_notifications import _account, ilink_headers

    account = _account(service)
    path = _path(service, account)
    state = _read(path)
    if not path.exists():
        state["cursor"] = _read(path.parent / "state.json").get("updatesBuf", "")
    cursor = state.get("cursor", "")
    if not isinstance(cursor, str):
        raise InboxError("Invalid inbox cursor")
    try:
        async with httpx.AsyncClient(timeout=35, trust_env=False) as client:
            response = await client.post(
                account["baseUrl"].rstrip("/") + "/ilink/bot/getupdates",
                headers=ilink_headers(account),
                json={"get_updates_buf": cursor,
                      "base_info": {"channel_version": "2.4.10"}},
            )
            response.raise_for_status()
            result = response.json()
    except (httpx.HTTPError, ValueError, TimeoutError):
        raise InboxError("WeChat receive request failed") from None
    if not isinstance(result, dict):
        raise InboxError("Invalid receive response")
    codes = [result[key] for key in ("ret", "errcode") if key in result]
    if any(type(code) is int and code == -14 for code in codes):
        raise StaleLoginError("WeChat login is stale")
    if any(type(code) is not int or code != 0 for code in codes):
        raise InboxError("WeChat receive rejected")
    messages = result.get("msgs", [])
    next_cursor = result.get("get_updates_buf", cursor)
    if not isinstance(messages, list) or not isinstance(next_cursor, str):
        raise InboxError("Invalid receive response")
    # Keep context and cursor together; failed callbacks leave the entire batch replayable.
    for message in messages:
        reply = _text(message, account)
        if reply is None:
            continue
        await on_reply(*reply)
        value = message.get("context_token")
        if (isinstance(value, str) and value
                and reply[1] >= state.get("context_time", 0)):
            state["context"] = value
            state["context_time"] = reply[1]
    state["cursor"] = next_cursor or cursor
    if messages or next_cursor != cursor:
        _write(path, state)
