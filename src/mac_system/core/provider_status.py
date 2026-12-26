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

from mac_system.agents.ds_models import DS_PROVIDERS, backend_failure_kind, shared_backend_limit
from mac_system.models import AgentSession, BackendStatus
from mac_system.utils.redaction import redact_text


_DEFAULT_ROUTE = "<default>"
_CHANNELS = {"deepseek": "官方", "volcengine": "火山", "openrouter": "OpenRouter"}
_REASONS = {"balance": "余额不足", "concurrency": "并发受限", "quota": "额度受限",
            "plan_quota": "套餐额度受限", "model_quota": "模型额度受限",
            "billing": "计费受限", "access": "访问已终止"}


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
    if status == "quota_exhausted":
        if shared_backend_limit(provider, channel, detail):
            model = None
        detail = redact_text(detail or "")
    else:
        detail = "manual" if manual else "success"
    key = backend_key(provider, channel, model)
    observed_at = observed_at or datetime.utcnow()
    values = dict(status=status, detail=(detail or "")[:300], updated_at=observed_at)
    def write(target, observation):
        # A result may arrive before another one but finish cleanup after it.
        statement = insert(BackendStatus).values(id=target, **observation)
        return session.execute(statement.on_conflict_do_update(
            index_elements=["id"], set_=observation,
            where=BackendStatus.updated_at <= observation["updated_at"],
        ))

    # Save account evidence separately. A later manual selection of the same
    # model must neither erase a shared refusal nor certify account recovery.
    if provider == "codex" and not channel and model:
        if status == "ok" and not manual:
            write(provider, values)
        else:
            previous = session.get(BackendStatus, key, populate_existing=True)
            if previous and previous.status == "quota_exhausted" and shared_backend_limit(
                provider, channel, previous.detail
            ):
                write(provider, dict(status=previous.status, detail=previous.detail, updated_at=previous.updated_at))
    written = write(key, values)
    if written.rowcount and status == "ok" and not manual:
        # A successful call also disproves older, less specific observations.
        parents = {provider, backend_key(provider, channel)} - {key}
        if provider == "codex" and channel:
            parents.discard(provider)
        if parents:
            session.exec(update(BackendStatus).where(
                BackendStatus.id.in_(parents), BackendStatus.status != "ok",
                BackendStatus.updated_at <= observed_at,
            ).values(status="ok", detail="success", updated_at=observed_at))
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
    keys = {exact, backend_key(provider, channel), provider}
    if provider == "codex" and channel:
        # Separate billing endpoints must not inherit the native login's limit.
        keys.discard(provider)
    rows = status_overview(session, provider=provider)
    row = max((row for key, row in rows.items() if key in keys and (
        row.status == "quota_exhausted" or key == exact
    )), key=lambda row: (row.updated_at, row.id), default=None)
    return row if row and row.status == "quota_exhausted" else None


def _route_parts(key: str):
    provider, _, suffix = key.partition(":")
    channel, _, model = suffix.partition(":")
    if (provider in DS_PROVIDERS and channel in _CHANNELS) or (provider == "codex" and model):
        return provider, channel, model or None
    return provider, None, suffix or None


def _label(provider, channel, model=None):
    from mac_system.agents.adapters import short_display

    name = short_display(provider)
    model = "默认模型" if model == _DEFAULT_ROUTE else model
    parts = [part for part in (_CHANNELS.get(channel), model) if part]
    return f"{name}（{' · '.join(parts)}）" if parts else name


def describe_backend_block(blocked: BackendStatus) -> str:
    """Report the stored scope, never an untrusted provider error body."""
    provider, channel, model = _route_parts(blocked.id)
    scope = "模型级" if model else "渠道级" if channel else "助手级"
    kind = backend_failure_kind(blocked.detail)
    if not model and not channel and shared_backend_limit(provider, channel, blocked.detail):
        scope = "账户级"
    reason = _REASONS.get(kind, "额度受限")
    if provider == "kimi_code" and kind == "concurrency":
        reason = "并发受限（账户风控）"
    return f"{_label(provider, channel, model)}：{reason}（{scope}，历史记录）"


def clear_backend_marks(session: Session, provider: str, channel: str | None,
                        model: str | None, *, commit: bool = True) -> None:
    """A manual choice reopens that route without clearing unrelated instances."""
    # An earlier rejection may still be in flight when the user chooses this route.
    record_backend_status(session, provider, channel, "ok", model=model or _DEFAULT_ROUTE,
                          commit=commit, manual=True)


def status_overview(session: Session, *, provider: str | None = None) -> dict[str, BackendStatus]:
    """Fold pre-upgrade model-keyed account denials without rewriting audit data."""
    query = select(BackendStatus).execution_options(populate_existing=True)
    if provider:
        query = query.where((BackendStatus.id == provider) | BackendStatus.id.startswith(provider + ":"))
    rows = {row.id: row for row in session.exec(query)}
    for key, row in list(rows.items()):
        name, channel, model = _route_parts(key)
        if not model or row.status != "quota_exhausted" or not shared_backend_limit(name, channel, row.detail):
            continue
        del rows[key]
        account = backend_key(name, channel)
        if account in rows and rows[account].updated_at >= row.updated_at:
            continue
        rows[account] = BackendStatus(id=account, status=row.status, detail=row.detail, updated_at=row.updated_at)
    # Old versions wrote the same empty detail for a selection and a real call.
    # Only a completed native worker receipt after the refusal can corroborate
    # such an ambiguous signal. Never load the task text or result body.
    account = rows.get("codex")
    if account and account.status == "quota_exhausted" and shared_backend_limit("codex", None, account.detail):
        candidates = [row for row in rows.values() if row.status == "ok" and not row.detail
                      and row.updated_at > account.updated_at and row.id.startswith("codex:")
                      and row.id.count(":") == 1]
        for row in sorted(candidates, key=lambda r: r.updated_at, reverse=True):
            receipt = session.exec(select(AgentSession.id).where(
                AgentSession.provider == "codex", AgentSession.status == "completed",
                AgentSession.created_at > account.updated_at, AgentSession.created_at <= row.updated_at,
                AgentSession.result["cloud"].as_string() == "openai",
                AgentSession.result["model"].as_string() == _route_parts(row.id)[2],
                AgentSession.result["success"].as_boolean().is_(True),
            ).limit(1)).first()
            if receipt:
                rows["codex"] = BackendStatus(id="codex", status="ok", detail="success", updated_at=row.updated_at)
                break
    return rows


def status_lines(session: Session, settings) -> list[str]:
    """One human-readable line per configured backend, for the ``/agent`` card."""

    from mac_system.agents.adapters import session_commands
    from mac_system.agents.ds_models import official_ds_key
    from mac_system.agents.openrouter import read_key

    rows = status_overview(session)
    now = datetime.utcnow()

    def line(provider: str, channel: str | None) -> list[str]:
        observed = [row for row in rows.values() if _route_parts(row.id)[:2] == (provider, channel)]
        result = []
        for row in sorted(observed, key=lambda item: item.id):
            _, _, model = _route_parts(row.id)
            if row.status == "quota_exhausted":
                message = describe_backend_block(row)
            else:
                # A parent cleared by one successful model does not certify its siblings.
                if not model and len(observed) > 1 and provider != "codex":
                    continue
                if any(parent and parent.status == "quota_exhausted" and parent.updated_at > row.updated_at
                       for parent in (rows.get(provider), rows.get(backend_key(provider, channel)))):
                    continue
                state = {"manual": "已手动选择，待调用确认", "success": "可用，最近调用成功"}
                if provider == "codex" and not channel and not model:
                    state["success"] = "共享额度可用"
                message = f"{_label(provider, channel, model)}：{state.get(row.detail, '可用记录，来源未区分')}"
            minutes = max(0, int((now - row.updated_at).total_seconds() // 60))
            result.append(f"- {message} · {minutes} 分钟前")
        return result or [f"- {_label(provider, channel)}：未确认"]

    providers = session_commands().values()
    lines = [item for key in providers if key not in DS_PROVIDERS for item in line(key, None)]
    try:
        official_configured = bool(official_ds_key(settings))
    except RuntimeError:
        official_configured = None
    for provider in sorted(DS_PROVIDERS.intersection(providers)):
        if provider in rows and rows[provider].status == "quota_exhausted":
            lines.extend(line(provider, None))
        if official_configured is None:
            lines.append(f"- {_label(provider, 'deepseek')}：未配置独立的官方凭据，暂不可用")
        elif official_configured or provider == "dsh":
            lines.extend(line(provider, "deepseek"))
        if settings.volcengine_api_key:
            lines.extend(line(provider, "volcengine"))
    if "claude_code" in providers and read_key(settings):
        lines.extend(line("claude_code", "openrouter"))
    return lines
