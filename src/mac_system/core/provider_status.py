"""Last-known usability registry for execution backends (provider x DS channel x model).

A backend instance is *unusable* while a quota/concurrency failure was recorded,
until a success on the same instance or an explicit user choice clears it again.
Availability is deduced only from observations (failed attempts, completed
turns, manual switches) — never from time passing or from error-message hints.
The registry records observations; it never decides on its own.
"""

from __future__ import annotations

from datetime import datetime

from sqlalchemy.dialects.sqlite import insert
from sqlmodel import Session, select, update

from mac_system.models import BackendStatus


_DEFAULT_ROUTE = "<default>"


def backend_key(provider: str, channel: str | None = None, model: str | None = None) -> str:
    """Registry key for one backend; model scopes the vendor x account x instance."""

    key = f"{provider}:{channel}" if channel else provider
    if model:
        key = f"{key}:{model}"
    return key


def record_backend_status(
    session: Session, provider: str, channel: str | None,
    status: str, detail: str = "", *, model: str | None = None, commit: bool = True,
    manual: bool = False, observed_at: datetime | None = None,
) -> None:
    """Allow one transaction with the worker result that produced the observation."""

    if status not in {"ok", "quota_exhausted"}:
        raise ValueError(f"未知后端状态：{status}")
    key = backend_key(provider, channel, model)
    observed_at = observed_at or datetime.utcnow()
    values = dict(status=status, detail=(detail or "")[:300], updated_at=observed_at)
    # A result may arrive before another one but finish cleanup after it.
    statement = insert(BackendStatus).values(id=key, **values)
    written = session.execute(statement.on_conflict_do_update(
        index_elements=["id"], set_=values, where=BackendStatus.updated_at <= observed_at,
    ))
    if written.rowcount and status == "ok" and not manual:
        # A successful call also disproves older, less specific observations.
        parents = {provider, backend_key(provider, channel)} - {key}
        if parents:
            session.exec(update(BackendStatus).where(
                BackendStatus.id.in_(parents), BackendStatus.status != "ok",
                BackendStatus.updated_at <= observed_at,
            ).values(status="ok", detail="", updated_at=observed_at))
    if commit:
        session.commit()


def unusable_backend(
    session: Session, provider: str, channel: str | None,
    model: str | None = None,
) -> BackendStatus | None:
    """Most specific quota mark for the backend instance, or None when usable.

    A quota mark never expires on its own: a backend is unusable until a
    successful run on the same instance records ``ok`` or the user explicitly
    chooses it. Lookup narrows to the model when known and widens to the
    channel/provider namespace otherwise, so an instance-level failure blocks
    only that instance.
    """

    # A manual choice of the CLI's unnamed default is narrower than a
    # provider/channel refusal, even when both lack an advertised model id.
    exact = backend_key(provider, channel, model or _DEFAULT_ROUTE)
    # Only an exact choice can override a broader rejection. A newer
    # provider/channel rejection still supersedes that choice.
    row = session.exec(
        select(BackendStatus).where(
            BackendStatus.id.in_({exact, backend_key(provider, channel), provider}),
            (BackendStatus.status == "quota_exhausted") | (BackendStatus.id == exact),
        ).order_by(BackendStatus.updated_at.desc(), BackendStatus.id.desc())
        .limit(1).execution_options(populate_existing=True)
    ).first()
    return row if row and row.status == "quota_exhausted" else None


def clear_backend_marks(session: Session, provider: str, channel: str | None,
                        model: str | None, *, commit: bool = True) -> None:
    """A manual choice reopens that route without clearing unrelated instances."""
    # An earlier rejection may still be in flight when the user chooses this route.
    record_backend_status(session, provider, channel, "ok", model=model or _DEFAULT_ROUTE,
                          commit=commit, manual=True)


def status_overview(session: Session) -> dict[str, BackendStatus]:
    return {row.id: row for row in session.exec(select(BackendStatus)).all()}


def status_lines(session: Session, settings) -> list[str]:
    """One human-readable line per configured backend, for the ``/agent`` card."""

    from mac_system.agents.adapters import session_commands, short_display
    from mac_system.agents.ds_models import DS_PROVIDERS, official_ds_key
    from mac_system.agents.openrouter import read_key

    rows = status_overview(session)
    now = datetime.utcnow()
    channels = {"deepseek": "官方", "volcengine": "火山", "openrouter": "OpenRouter"}

    def label(provider: str, channel: str | None, model: str | None = None) -> str:
        parts = [part for part in (channels.get(channel or ""), model) if part]
        if not parts:
            return short_display(provider)
        return f"{short_display(provider)}（{' · '.join(parts)}）"

    def marked_rows(provider: str, channel: str | None):
        base = backend_key(provider, channel)
        return [row for row in rows.values() if row.status == "quota_exhausted"
                and (row.id == base or row.id.startswith(base + ":"))]

    def line(provider: str, channel: str | None) -> list[str]:
        marked = marked_rows(provider, channel)
        if not marked:
            return [f"- {label(provider, channel)}：正常"]
        return [
            f"- {label(provider, channel, row.id[len(backend_key(provider, channel)) + 1:] or None)}："
            f"额度受限，暂不可用（{int((now - row.updated_at).total_seconds() // 60)} 分钟前记录）"
            for row in sorted(marked, key=lambda row: row.id)
        ]

    providers = session_commands().values()
    lines = [item for key in providers if key not in DS_PROVIDERS for item in line(key, None)]
    try:
        official_configured = bool(official_ds_key(settings))
    except RuntimeError:
        official_configured = None
    for provider in sorted(DS_PROVIDERS.intersection(providers)):
        if official_configured is None:
            lines.append(f"- {label(provider, 'deepseek')}：未配置独立的官方凭据，暂不可用")
        elif official_configured or provider == "dsh":
            lines.extend(line(provider, "deepseek"))
        if settings.volcengine_api_key:
            lines.extend(line(provider, "volcengine"))
    if "claude_code" in providers and read_key(settings):
        lines.extend(line("claude_code", "openrouter"))
    return lines
