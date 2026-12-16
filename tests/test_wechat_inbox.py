"""Offline receive contract checks; no account files or external requests."""
import json
import stat
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from mac_system.core import wechat_inbox as inbox
from mac_system.core import wechat_notifications as notifications


@pytest.fixture
def setup(tmp_path, monkeypatch):
    service = SimpleNamespace(settings=SimpleNamespace(wechat_credentials_dir=tmp_path))
    account = {"botId": "bot", "userId": "user", "baseUrl": "https://example.invalid/"}
    monkeypatch.setattr(notifications, "_account", lambda _: account)
    monkeypatch.setattr(notifications, "ilink_headers", lambda _: {}, raising=False)
    return service, account


def message(**changes):
    result = {
        "from_user_id": "user", "to_user_id": "bot", "message_type": 1,
        "message_state": 2, "message_id": 18446744073709551615,
        "create_time_ms": 100, "item_list": [{"type": 1, "text_item": {"text": "hello"}}],
    }
    result.update(changes)
    return result


def api(monkeypatch, body, status=200, failure=None):
    requests = []
    real_client = httpx.AsyncClient

    def respond(request):
        requests.append(request)
        if failure:
            raise failure("offline", request=request)
        return httpx.Response(status, json=body)

    def client(**kwargs):
        assert kwargs["timeout"] == 35
        return real_client(transport=httpx.MockTransport(respond), **kwargs)

    monkeypatch.setattr(inbox.httpx, "AsyncClient", client)
    return requests


@pytest.mark.asyncio
async def test_poll_cursor_context_and_isolation(setup, monkeypatch):
    service, account = setup
    shared = service.settings.wechat_credentials_dir / "state.json"
    shared.write_text(json.dumps({"updatesBuf": "start"}))
    original = shared.read_bytes()
    rows = [message(context_token="first"), message(message_id="2", create_time_ms=90,
                                                       context_token="older")]
    requests = api(monkeypatch, {"ret": 0, "msgs": rows, "get_updates_buf": "next"})
    callback = AsyncMock()
    assert inbox.latest_context(service, account) is None
    await inbox.receive_choices(service, callback)
    assert callback.await_args_list[0].args == ("18446744073709551615", 100, "hello")
    assert len(requests) == 1
    assert requests[0].url.path == "/ilink/bot/getupdates"
    assert json.loads(requests[0].content) == {
        "get_updates_buf": "start", "base_info": {"channel_version": "2.4.10"}}
    assert inbox.latest_context(service, account) == "first"
    assert inbox.latest_context(service, {**account, "userId": "other"}) is None
    path = inbox._path(service, account)
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert json.loads(path.read_text())["cursor"] == "next"
    assert shared.read_bytes() == original
    await inbox.receive_choices(service, callback)
    assert json.loads(requests[1].content)["get_updates_buf"] == "next"


@pytest.mark.parametrize("changes", [
    {"group_id": "group"}, {"from_user_id": "other"}, {"to_user_id": "other"},
    {"message_type": 2}, {"message_type": True}, {"message_state": 1},
    {"message_state": None}, {"delete_time_ms": 1}, {"message_id": None},
    {"message_id": True}, {"message_id": "abc"}, {"message_id": 2**64},
    {"message_id": 0}, {"create_time_ms": None}, {"create_time_ms": True},
    {"create_time_ms": 0}, {"item_list": []},
    {"item_list": [{"type": 2, "text_item": {"text": "hello"}}]},
    {"item_list": [{"type": 1, "is_completed": False, "text_item": {"text": "hello"}}]},
    {"item_list": [{"type": 1, "text_item": {"text": "hello"}, "image_item": {}}]},
    {"item_list": [{"type": 1, "text_item": {"text": 1}}]},
    {"item_list": [{"type": 1, "text_item": {"text": "hello"}}] * 2},
])
@pytest.mark.asyncio
async def test_filter(setup, monkeypatch, changes):
    service, account = setup
    api(monkeypatch, {"msgs": [message(**changes)], "get_updates_buf": "next"})
    callback = AsyncMock()
    await inbox.receive_choices(service, callback)
    callback.assert_not_awaited()
    assert inbox.latest_context(service, account) is None


@pytest.mark.asyncio
async def test_omitted_finish_and_decimal_id(setup, monkeypatch):
    service, _ = setup
    row = message(message_id="123")
    del row["message_state"]
    api(monkeypatch, {"msgs": [row]})
    callback = AsyncMock()
    await inbox.receive_choices(service, callback)
    callback.assert_awaited_once_with("123", 100, "hello")


@pytest.mark.parametrize("ref,expected", [
    ({"svr_id": 18446744073709551615, "partial_text": {}}, "18446744073709551615"),
    ({"message_item": {"msg_id": "123", "text_item": {"text": "private"}}}, "123"),
    ({"svr_id": "123", "message_item": {"msg_id": 123}}, "123"),
    ({"svr_id": " 123 ", "message_item": {"msg_id": ""}}, "123"),
    ({"svr_id": "", "message_item": {"msg_id": "123"}}, "123"),
    ({"svr_id": "123", "message_item": {"msg_id": "bad"}}, ""),
    ({"svr_id": "123", "message_item": {"msg_id": "456"}}, ""),
    ({"title": "MAC · project #ABCDEF"}, ""), ({"svr_id": True}, ""),
    ({"svr_id": 2**64}, ""), (None, ""),
])
def test_quoted_number_keeps_only_the_reference_id(setup, ref, expected):
    _, account = setup
    row = message(message_id=7, item_list=[{"type": 1, "text_item": {"text": "2"}, "ref_msg": ref}])
    assert inbox._text(row, account) == ("7", 100, "2", expected)


@pytest.mark.asyncio
async def test_callback_failure_replays_batch(setup, monkeypatch):
    service, account = setup
    api(monkeypatch, {"ret": 0, "msgs": [message(context_token="new")],
                      "get_updates_buf": "next"})
    callback = AsyncMock(side_effect=RuntimeError("callback failed"))
    with pytest.raises(RuntimeError, match="callback failed"):
        await inbox.receive_choices(service, callback)
    assert not inbox._path(service, account).exists()
    callback.side_effect = None
    await inbox.receive_choices(service, callback)
    assert callback.await_count == 2


@pytest.mark.parametrize("body,status,failure,error", [
    ({"ret": -14}, 200, None, inbox.StaleLoginError),
    ({"ret": 0, "errcode": -14}, 200, None, inbox.StaleLoginError),
    ({"ret": 1}, 200, None, inbox.InboxError),
    ({"ret": False}, 200, None, inbox.InboxError),
    ([], 200, None, inbox.InboxError),
    ({"msgs": {}}, 200, None, inbox.InboxError),
    ({"get_updates_buf": None}, 200, None, inbox.InboxError),
    ({}, 500, None, inbox.InboxError),
    ({}, 200, httpx.ReadTimeout, inbox.InboxError),
])
@pytest.mark.asyncio
async def test_failures_preserve_state(setup, monkeypatch, body, status, failure, error):
    service, account = setup
    path = inbox._path(service, account)
    inbox._write(path, {"cursor": "previous"})
    before = path.read_bytes()
    api(monkeypatch, body, status, failure)
    callback = AsyncMock()
    with pytest.raises(error):
        await inbox.receive_choices(service, callback)
    assert path.read_bytes() == before
    callback.assert_not_awaited()
