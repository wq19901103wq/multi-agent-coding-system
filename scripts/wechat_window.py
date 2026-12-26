"""Check the private iLink deadline, leaving the inbox to MAC when enabled."""
from __future__ import annotations

import asyncio
import subprocess
import sys
from time import time

from sqlmodel import select

from mac_system.core.project_service import ProjectService
from mac_system.core.wechat_choices import HOUR, binding_for, queue_window_warning
from mac_system.core.wechat_inbox import (
    InboxError, StaleLoginError, inbox_lock, last_contact_ms, receive_choices,
)
from mac_system.core.wechat_notifications import _account, retry_wechat_reminder
from mac_system.database import session_scope
from mac_system.models import NotificationOutbox


def local_warning(service, account, reason: str) -> str:
    """Use Notification Center once if the private channel is unavailable."""
    last = last_contact_ms(service, account)
    if (not last or not 23 * HOUR <= int(time() * 1000) - last < 24 * HOUR
            or binding_for(_account(service), "") != binding_for(account, "")):
        return reason
    sent = service.session.exec(select(NotificationOutbox.id).where(
        NotificationOutbox.dedupe_key == f"wechat:renew:{binding_for(account, '')}:{last}",
        NotificationOutbox.status == "sent",
    )).first()
    if sent:
        return "sent"
    message = "微信提醒未确认送达。请在微信中给 MAC 回复“续”，预计回复窗口将在一小时内到期。"
    row = service.enqueue_notification(
        channel="desktop", dedupe_key=f"desktop:renew:{binding_for(account, '')}:{last}",
        recipient_id="local", recipient_type="desktop", intent_type="reminder",
        payload={"text": message}, commit=False,
    )
    if row.status == "pending" and service.claim_notification(row.id):
        try:
            subprocess.run(
                ["/usr/bin/osascript", "-e", f'display notification "{message}" with title "MAC"'],
                check=True, timeout=10,
            )
        except (OSError, subprocess.SubprocessError):
            service.finish_notification(row.id, error="Desktop reminder failed", retryable=False)
        else:
            service.finish_notification(row.id, provider_message_id="local")
    return f"{reason}:desktop_{row.status}"


async def check(service, expected: str) -> str:
    if not service.settings.wechat_notifications_enabled:
        return "disabled"
    account = _account(service)
    if not expected or binding_for(account, "") != expected:
        return "recipient_changed"
    if service.settings.wechat_choice_binding:
        # The system daemon owns getupdates and sends the WeChat reminder.
        # Only the logged-in user's LaunchAgent can show a desktop fallback.
        last = last_contact_ms(service, account)
        age = int(time() * 1000) - last
        if not last or not 23 * HOUR <= age < 24 * HOUR:
            return "not_due"
        status = service.session.exec(select(NotificationOutbox.status).where(
            NotificationOutbox.dedupe_key == f"wechat:renew:{expected}:{last}",
        )).first()
        if status == "sent":
            return "sent"
        if status == "terminal_failed" or age >= 23.5 * HOUR:
            return local_warning(service, account, "unconfirmed")
        return "managed_by_mac"
    try:
        with inbox_lock(service.settings):
            state = service.settings.wechat_credentials_dir.expanduser() / ".mac-window-login-backoff"
            if state.exists() and time() - state.stat().st_mtime < 3600:
                return local_warning(service, account, "login_backoff")
            last = last_contact_ms(service, account)
            if last and int(time() * 1000) - last < 23 * HOUR:
                return "not_due"

            async def ignore_content(*_):
                pass

            # Refresh immediately before notifying. A more recent user message
            # postpones the deadline. Never execute chat commands in this job.
            try:
                await receive_choices(service, ignore_content)
            except StaleLoginError:
                state.touch(mode=0o600)
                return local_warning(service, account, "login_expired")
            except InboxError:
                if int(time() * 1000) - last >= 23.5 * HOUR:
                    return local_warning(service, account, "unavailable")
                return "unavailable"
            if binding_for(_account(service), "") != expected:
                return "recipient_changed"
            now = int(time() * 1000)
            if (last and last == last_contact_ms(service, account) and service.session.exec(
                select(NotificationOutbox.id).where(
                    NotificationOutbox.dedupe_key == f"desktop:renew:{expected}:{last}",
                    NotificationOutbox.status == "sent",
                )
            ).first()):
                return "desktop_sent"
            # Insert and claim together so an older MAC cannot drain the job.
            row = queue_window_warning(service, account, now_ms=now, commit=False)
            if row and row.status == "pending":
                await retry_wechat_reminder(service, row, allow_retry=False)
            if row:
                if row.status == "terminal_failed":
                    return local_warning(service, account, "unconfirmed")
                return row.status
            return "refreshed" if 0 <= now - last_contact_ms(service, account) < 24 * HOUR else "expired"
    except BlockingIOError:
        return "managed_by_mac"


if __name__ == "__main__":
    try:
        with session_scope() as session:
            print(asyncio.run(check(ProjectService(session), sys.argv[1])))
    except Exception as exc:
        print("WeChat window check failed", type(exc).__name__)
        raise SystemExit(1)
