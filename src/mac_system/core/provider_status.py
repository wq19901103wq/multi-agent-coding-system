"""Last-known usability registry for execution backends (provider x DS channel).

A backend is *unusable* while a quota/concurrency failure is fresh (TTL);
the next successful turn on that backend clears the mark immediately. The
registry drives automatic switching target selection and the user-visible
``/agent`` status card. It records observations; it never decides on its own.
"""

from __future__ import annotations

from datetime import datetime, timedelta

from sqlmodel import Session, select

from mac_system.models import BackendStatus

# Quota/concurrency failures retry on their own after the TTL; a shorter mark
# would re-hit the same limit, a longer one would lag behind a recharge.
QUOTA_STATUS_TTL_SECONDS = 30 * 60


def backend_key(provider: str, channel: str | None = None) -> str:
    return f"{provider}:{channel}" if channel else provider


def record_backend_status(
    session: Session, provider: str, channel: str | None,
    status: str, detail: str = "",
) -> None:
    """Persist one observation; commits immediately (short transaction)."""

    if status not in {"ok", "quota_exhausted"}:
        raise ValueError(f"未知后端状态：{status}")
    key = backend_key(provider, channel)
    row = session.get(BackendStatus, key)
    detail = (detail or "")[:300]
    if row is not None and row.status == status and row.detail == detail:
        row.updated_at = datetime.utcnow()
        session.add(row)
        session.commit()
        return
    if row is None:
        row = BackendStatus(id=key, status=status, detail=detail)
    else:
        row.status = status
        row.detail = detail
        row.updated_at = datetime.utcnow()
    session.add(row)
    session.commit()


def unusable_backend(
    session: Session, provider: str, channel: str | None,
) -> BackendStatus | None:
    """Fresh quota mark for the backend, or None when it is usable/unknown."""

    row = session.get(BackendStatus, backend_key(provider, channel))
    if row is None or row.status != "quota_exhausted":
        return None
    age = datetime.utcnow() - row.updated_at
    if age > timedelta(seconds=QUOTA_STATUS_TTL_SECONDS):
        return None
    return row


def status_overview(session: Session) -> dict[str, BackendStatus]:
    return {row.id: row for row in session.exec(select(BackendStatus)).all()}


def status_lines(session: Session, settings) -> list[str]:
    """One human-readable line per configured backend, for the ``/agent`` card."""

    from mac_system.agents.ds_models import DS_PROVIDERS

    rows = status_overview(session)
    now = datetime.utcnow()

    def line(provider: str, channel: str | None) -> str:
        name = {"codex": "Codex", "kimi_code": "Kimi",
                "claude_code": "Claude Code", "dsh": "DSH"}.get(provider, provider)
        channel_label = {"deepseek": "官方", "volcengine": "火山"}.get(channel)
        label = f"{name}（{channel_label}）" if channel_label else name
        row = rows.get(backend_key(provider, channel))
        if row is None or row.status != "quota_exhausted":
            return f"- {label}：正常"
        age = now - row.updated_at
        if age > timedelta(seconds=QUOTA_STATUS_TTL_SECONDS):
            return f"- {label}：正常"
        minutes = int(age.total_seconds() // 60)
        return (f"- {label}：额度受限（{minutes} 分钟前记录，"
                f"约 {QUOTA_STATUS_TTL_SECONDS // 60} 分钟后自动重试，成功即恢复）")

    lines = [line("codex", None), line("kimi_code", None)]
    official_configured = bool(settings.deepseek_api_key) or bool(
        settings.anthropic_base_url and "deepseek.com" in settings.anthropic_base_url)
    for provider in sorted(DS_PROVIDERS):
        if official_configured or provider == "dsh":
            lines.append(line(provider, "deepseek"))
        if settings.volcengine_api_key:
            lines.append(line(provider, "volcengine"))
    return lines
