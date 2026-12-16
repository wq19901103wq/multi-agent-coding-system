"""Offline routing and guidance checks; no provider requests."""
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock

import pytest
from sqlmodel import select

from tests.test_wechat_notifications import service  # noqa: F401
from mac_system.core import wechat_choices as choices
from mac_system.core.wechat_notifications import _account, retry_wechat_reminder
from mac_system.models import NotificationOutbox


def setup_choices(service, monkeypatch):
    account = _account(service)
    service.settings.wechat_choice_binding = "bound"
    now = datetime.utcnow()
    rows = []
    for n, project in enumerate(("p", "other"), 1):
        row = service.enqueue_notification(
            channel="wechat", dedupe_key=f"choice-{n}", project_id=project,
            recipient_id=account["userId"], recipient_type="ilink_user_id",
            intent_type="reminder", payload={"choice": str(n) * 64},
        )
        row.status = "sent"
        row.provider_message_id = str(100 + n)
        row.updated_at = now - timedelta(minutes=3-n)
        service.session.add(row)
        rows.append(row)
    service.session.commit()
    valid = {row.id for row in rows}

    def rebuild(service, account, row):
        if row.id not in valid or service.settings.wechat_choice_binding != "bound":
            return None
        return choices.Choice(row.payload["choice"], "PRIVATE prompt and answer",
                              "owner", "card", ("a", "b"), "q")
    monkeypatch.setattr(choices, "choice_for", rebuild)
    return account, now, rows, valid


def hints(service):
    return service.session.exec(select(NotificationOutbox).where(
        NotificationOutbox.dedupe_key.startswith("wechat:guidance:"))).all()


@pytest.mark.asyncio
async def test_quote_picks_older_project_and_never_falls_back_to_newer(service, monkeypatch):
    account, now, rows, valid = setup_choices(service, monkeypatch)
    created = int(now.replace(tzinfo=timezone.utc).timestamp() * 1000)
    dispatch = AsyncMock()
    await choices.route_reply(service, account, dispatch, "first", created, "2", "101")
    await choices.route_reply(service, account, dispatch, "first", created, "2", "101")
    dispatch.assert_awaited_once()
    _, project, data = dispatch.await_args.args
    assert project == "p" and data["notice_id"] == rows[0].id and data["quoted_id"] == "101"
    assert not hints(service)
    valid.remove(rows[0].id)
    assert choices.match_reply(service, account, created, "2", now=now)[0].id == rows[1].id
    for i, ref in enumerate(("101", "999", "")):
        await choices.route_reply(service, account, dispatch, str(i), created, "2", ref)
    await choices.route_reply(service, account, dispatch, "conflict", created, "#222222 1", "101")
    dispatch.assert_awaited_once()
    assert "引用" in choices.guidance_text(service, account, hints(service)[0].payload["guidance"], now=now)


@pytest.mark.asyncio
async def test_ambiguous_exact_invalid_and_dedupe(service, monkeypatch):
    account, now, rows, valid = setup_choices(service, monkeypatch)
    created = int(now.replace(tzinfo=timezone.utc).timestamp() * 1000)
    dispatch = AsyncMock()
    await choices.route_reply(service, account, dispatch, "one", created, "1")
    await choices.route_reply(service, account, dispatch, "one", created, "1")
    dispatch.assert_not_awaited()
    assert len(hints(service)) == 1
    payload = hints(service)[0].payload["guidance"]
    text = choices.guidance_text(service, account, payload, now=now)
    assert "#111111 1" in text and "#222222 2" in text
    assert "PRIVATE" not in text and "owner" not in text
    assert "PRIVATE" not in str(hints(service)[0].payload)
    await choices.route_reply(service, account, dispatch, "bad", created, "#111111 9")
    await choices.route_reply(service, account, dispatch, "zero", created, "0")
    assert len(hints(service)) == 1
    await choices.route_reply(service, account, dispatch, "exact", created, "#111111 2")
    assert dispatch.await_count == 1
    assert dispatch.call_args.args[2]["notice_id"] == rows[0].id
    # Latest resolved does not make the older question eligible for bare digits.
    valid.remove(rows[1].id)
    assert choices.match_reply(service, account, created, "1", now=now) is None
    await choices.route_reply(service, account, dispatch, "one", created, "1")
    assert dispatch.await_count == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["expired", "early", "chat", "unbound", "recipient"])
async def test_silent_inputs(service, monkeypatch, mode):
    account, now, rows, valid = setup_choices(service, monkeypatch)
    created = int(now.replace(tzinfo=timezone.utc).timestamp() * 1000)
    text = "1"
    if mode == "expired":
        created -= 25 * 3600 * 1000
    elif mode == "early":
        created -= 3600 * 1000
    elif mode == "chat":
        text = "普通聊天"
    elif mode == "unbound":
        service.settings.wechat_choice_binding = ""
    else:
        account = {**account, "userId": "someone-else"}
    dispatch = AsyncMock()
    await choices.route_reply(service, account, dispatch, mode, created, text)
    dispatch.assert_not_awaited()
    assert not hints(service)


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["resolved", "binding", "account"])
async def test_delayed_hint_revalidated_without_send(service, monkeypatch, change):
    account, now, rows, valid = setup_choices(service, monkeypatch)
    await choices.route_reply(service, account, AsyncMock(), "inbound",
                              int(now.replace(tzinfo=timezone.utc).timestamp() * 1000), "1")
    hint = hints(service)[0]
    if change == "resolved":
        valid.clear()
    elif change == "binding":
        service.settings.wechat_choice_binding = "changed"
    else:
        monkeypatch.setattr("mac_system.core.wechat_notifications._account",
                            lambda _: {**account, "botId": "changed"})
    await retry_wechat_reminder(service, hint)
    assert hint.status == "terminal_failed"


@pytest.mark.asyncio
async def test_inbox_retries_unacknowledged_dispatch(service, monkeypatch):
    account, now, rows, valid = setup_choices(service, monkeypatch)
    valid.remove(rows[0].id)
    created = int(now.replace(tzinfo=timezone.utc).timestamp() * 1000)
    dispatch = AsyncMock(side_effect=[ConnectionError(), None])
    with pytest.raises(ConnectionError):
        await choices.route_reply(service, account, dispatch, "retry", created, "2")
    await choices.route_reply(service, account, dispatch, "retry", created, "2")
    await choices.route_reply(service, account, dispatch, "retry", created, "2")
    assert dispatch.await_count == 2 and not hints(service)
