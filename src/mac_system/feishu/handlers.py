"""Thin Feishu adapter for native Codex project threads.

Feishu owns presentation and project selection only.  It does not classify
natural language, plan work, choose Agents, retry stages, or implement a
workflow state machine.  Every ordinary message is delivered unchanged to the
selected Codex root thread; messages received during a turn use Codex's native
``turn/steer`` request.
"""

from __future__ import annotations

import json
import logging
import mimetypes
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from sqlmodel import select

from mac_system.config import get_allowed_bind_roots
from mac_system.core import owner_jev
from mac_system.core.notification_service import deliver_card
from mac_system.core.agent_work_items import (
    build_delegation_instruction,
    claim_item,
    confirm_item,
    dismiss_item,
)
from mac_system.core.provider_status import status_lines
from mac_system.core.project_service import ProjectService, generate_id
from mac_system.core.root_sessions import RootSessionStore
from mac_system.core.delegation import BATCH_LIMIT_KEY, DEFAULT_BATCH_LIMIT, RSI_KEY, delegation_batch_limit
from mac_system.core.root_agent import (
    BackgroundTerminalCleanupError,
    ProjectResetError,
    ProjectThreadChangedError,
)
from mac_system.agents.ds_models import model_default
from mac_system.agents.adapters import session_commands, short_display, worker_display
from mac_system.agents.kimi_runtime import KIMI_FLASH, KIMI_FLASH_KEY
from mac_system.agents.lead_adapters import lead_backend_model, selected_model
from mac_system.core.workflow_links import build_mobile_workflow_url
from mac_system.feishu.bridge import FeishuBridge, FeishuBridgeError
from mac_system.feishu.callback_inbox import (
    begin_callback,
    complete_callback,
    record_callback_processed,
)
from mac_system.feishu.card import (
    build_content_card,
    build_project_decision_card,
    build_question_batch_card,
    build_status_card,
)
from mac_system.feishu.menu import (
    build_create_prompt_card,
    build_directory_candidate_card,
    build_main_menu_card,
    build_project_list_card,
)
from mac_system.feishu.models import ButtonAction, TextMessage
from mac_system.local_files import reader_command
from mac_system.models import (
    ASYNC_USER_INPUT_STAGE,
    Approval,
    NotificationOutbox,
    Project,
    ProjectDecision,
    QuestionInteraction,
    RootAgentSession,
)
from mac_system.utils.redaction import redact_text


logger = logging.getLogger(__name__)

_PROJECT_LIST_LIMIT = 10

_EXECUTION_STATUS_LABELS = {
    "idle": "空闲",
    "running": "执行中",
    "owner_reviewing": "Owner 审阅中",
    "waiting_user": "等待你决定",
    "waiting_external": "等待外部条件",
}
_HISTORY_STATUS_LABELS = {
    "pending": "进行中",
    "completed": "已送达",
    "failed": "失败已送达",
    "interrupted": "已中断",
    "declined": "已拒绝",
    "delivery_pending": "等待送达",
    "missing_report": "历史缺少汇报",
}
_DECISION_EXECUTION_LABELS = {
    "active": "未完成·推进中",
    "waiting": "未完成·等待新情况",
    "blocked": "未完成·受阻",
    "needs_revision": "需要调整",
    "completed": "已完成",
    "superseded": "已被后续决定替代",
    "not_applicable": "已记录",
}


_COMMAND_ALIASES = {
    "/h": "/help",
    "/m": "/menu",
    "/c": "/create",
    "/ls": "/projects",
    "/proj": "/projects",
    "/s": "/switch",
    "/use": "/switch",
    "/i": "/current",
    "/info": "/current",
    "/a": "/agents",
    "/ow": "/owner",
    "/n": "/newthread",
    "/new": "/newthread",
    "/o": "/bind",
    "/open": "/bind",
    "/b": "/bind",
    "/close": "/unbind",
    "/u": "/unbind",
    "/p": "/pause",
    "/r": "/resume",
    "/x": "/cancel",
    "/stop": "/cancel",
}
_KNOWN_COMMANDS = {
    "/help",
    "/menu",
    "/create",
    "/projects",
    "/list",
    "/limit",
    "/switch",
    "/current",
    "/agents",
    "/agent",
    "/owner",
    "/jev",
    "/approval",
    "/multi",
    "/newthread",
    "/model",
    "/bind",
    "/unbind",
    "/pause",
    "/resume",
    "/cancel",
    "/reset",
}


def _canonical_command(text: str) -> str:
    command = text.partition(" ")[0].lower()
    return _COMMAND_ALIASES.get(command, command)


def _is_known_command(text: str) -> bool:
    return _canonical_command(text) in _KNOWN_COMMANDS


def _is_valid_model_name(model: str) -> bool:
    # ASCII-only slug so an invalid name fails here, not at thread/start.
    return (
        1 <= len(model) <= 64
        and model[0].isascii()
        and model[0].isalnum()
        and all(ch.isascii() and (ch.isalnum() or ch in "._-") for ch in model)
    )


def _compact_owner_text(value: Any, *, limit: int = 180) -> str:
    text = " ".join(redact_text(str(value or "")).split())
    if len(text) <= limit:
        return text
    return text[: max(1, limit - 1)].rstrip() + "…"


def _card_reply_context(
    ctx: "FeishuHandlerContext",
    project: Project,
    projection: Any,
    *,
    fallback_summary: str,
) -> dict[str, str]:
    """Describe the public request/result behind a replied-to card."""

    context = {
        "kind": str(projection.card_kind or "card"),
        "subject_type": str(projection.subject_type or "notification"),
        "subject_ref": str(projection.subject_id or ""),
        "summary": fallback_summary,
    }
    if projection.subject_type != "root_turn":
        return context
    history = ctx.service.get_project_history_round(
        project.id,
        native_turn_id=str(projection.subject_id or ""),
    )
    if history is None:
        return context
    requests = [
        _compact_owner_text(item.get("text"), limit=500)
        for item in (history.user_instructions or [])[-3:]
        if isinstance(item, dict) and _compact_owner_text(item.get("text"), limit=500)
    ]
    result = _compact_owner_text(
        history.report_content or history.report_title,
        limit=500,
    )
    if requests:
        context["request"] = "；".join(requests)
    if result:
        context["result"] = result
    return context


@dataclass
class FeishuHandlerContext:
    bridge: FeishuBridge
    service: ProjectService
    orchestrator: Any
    bot_account_id: str = "default"
    chat_id: str | None = None
    chat_type: str = "p2p"
    choice_channel: str = "feishu"


def _chat_id(ctx: FeishuHandlerContext, open_id: str) -> str:
    return ctx.chat_id or open_id


def _recipient(ctx: FeishuHandlerContext, open_id: str) -> tuple[str, str]:
    if ctx.chat_id:
        return ctx.chat_id, "chat_id"
    return open_id, "open_id"


async def _send_card(
    ctx: FeishuHandlerContext,
    open_id: str,
    title: str,
    content: str,
    *,
    color: str = "blue",
    link: tuple[str, str] | None = None,
) -> str:
    receive_id, receive_id_type = _recipient(ctx, open_id)
    card = build_content_card(title, content, color=color)
    if link:
        label, url = link
        card["body"]["elements"].append({
            "tag": "button",
            "text": {"tag": "plain_text", "content": label},
            "type": "primary",
            "behaviors": [{"type": "open_url", "default_url": url}],
        })
    try:
        message_id = await deliver_card(
            ctx.service,
            ctx.bridge,
            dedupe_key=generate_id("feishu-card"),
            recipient_id=receive_id,
            recipient_type=receive_id_type,
            intent_type="report",
            card=card,
            bot_account_id=ctx.bot_account_id,
        )
    except Exception:
        logger.warning("Feishu card delivery failed; intent remains persisted", exc_info=True)
        return ""
    return message_id or ""


def _project_session(ctx: FeishuHandlerContext, project: Project) -> RootAgentSession:
    return RootSessionStore(
        ctx.service.session, default_provider=ctx.service.settings.project_lead_provider,
    ).settings_view(project)


def _model_state(ctx: FeishuHandlerContext, project: Project) -> tuple[str, str | None]:
    row = _project_session(ctx, project)
    provider = row.next_provider
    return provider, selected_model(provider, row.next_context(project.context)) or model_default(provider)


def _model_pending(row: RootAgentSession, project: Project) -> bool:
    return (row.provider != row.next_provider or
            selected_model(row.provider, project.context) !=
            selected_model(row.provider, row.next_context(project.context)))


def _lead_label(settings, provider, context):
    model = lead_backend_model(settings, provider, context)
    return f"{worker_display(provider)} · {model or '助手默认模型'}"


def _batch_limit_label(context):
    limit = delegation_batch_limit(context)
    if limit is None:
        return "不限"
    return f"{limit} 个" + ("（默认）" if BATCH_LIMIT_KEY not in (context or {}) else "")


async def _show_model_picker(ctx: FeishuHandlerContext, open_id: str, project: Project, page: int = 0) -> None:
    provider, _ = _model_state(ctx, project)
    try:
        models = await ctx.orchestrator.list_root_models(project.id)
    except Exception as exc:
        await ctx.orchestrator.rotate_root_progress_for_timeline_event(project.id)
        await _send_card(ctx, open_id, "无法获取模型选项",
                         f"{redact_text(str(exc)) or '模型目录请求超时'}\n请稍后重新发送 `/model`。", color="orange")
        return
    # A slow catalog fetch can outlive the text message's initial rotation:
    # freeze any progress emitted during that await before appending the card.
    await ctx.orchestrator.rotate_root_progress_for_timeline_event(project.id)
    models = [item for item in models if _is_valid_model_name(str(item.get("model", "")))]
    if not models:
        await _send_card(ctx, open_id, "暂无模型选项", "当前助手没有返回可选模型；请检查登录状态后重试 `/model`。", color="orange")
        return
    ctx.service.session.expire_all()
    current_provider, current = _model_state(ctx, project)
    if current_provider != provider:
        await _send_card(ctx, open_id, "模型选项已失效", "执行助手已变化，请重新发送 `/model`。", color="orange")
        return
    is_codex = provider == "codex"
    is_kimi = provider == "kimi_code"
    assistant = short_display(provider)
    default_model = model_default(provider)
    if is_codex:
        catalog_note = "选项来自当前 Codex 模型目录"
        default_label = f"恢复 MAC 默认（{default_model}）"
    elif is_kimi:
        catalog_note = "未指定模型时沿用 Kimi CLI 默认配置"
        default_label = "恢复 Kimi CLI 默认模型" if current else "Kimi CLI 默认模型（当前）"
    else:
        catalog_note = "DS 渠道使用各自账户和额度；接口是否可用以实际请求为准"
        default_label = "恢复助手默认接口和模型"
    current_label = current if current and current != "default" else "助手默认配置"
    catalog_names = {item["model"] for item in models}
    page = max(0, min(page, (len(models) - 1) // 10))
    row = _project_session(ctx, project)
    active = ""
    if _model_pending(row, project):
        live = selected_model(row.provider, project.context) or model_default(row.provider) or "助手默认配置"
        active = f"当前会话仍使用 {worker_display(row.provider)} `{live}`，下方为下一轮设置。\n"
    card = build_content_card("选择当前项目模型", (
        f"{active}**项目**：{project.name or project.id}\n**执行助手**：{assistant}\n**当前默认模型**：`{current_label}`\n\n"
        f"选择后立即保存。模型变更将在下一轮开启新的 {assistant} 对话，"
        "不携带旧对话上下文。项目文件和 Owner 模型不变，本轮继续执行。\n"
        f"{catalog_note}（第 {page + 1}/{(len(models) - 1) // 10 + 1} 页）。"
    ))
    elements = card["body"]["elements"]
    if current is not None and current not in catalog_names:
        elements.append({"tag": "markdown", "content": "当前默认模型未出现在本次目录中；下方展示的是助手实际返回的选项。"})

    def button(label: str, action: str, **extra: Any) -> dict[str, Any]:
        return {"tag": "button", "text": {"tag": "plain_text", "content": label},
                "type": "default", "behaviors": [{"type": "callback", "value": {
                    "action": action, "project_id": project.id, "requester": open_id,
                    "option_key": extra.get("model") or f"page:{extra.get('page', 0)}",
                    "current_model": current, "chat_id": _chat_id(ctx, open_id),
                    "provider": provider,
                    "chat_type": ctx.chat_type, **extra,
                }}]}

    for item in models[page * 10:(page + 1) * 10]:
        model = item["model"]
        label = str(item.get("displayName") or model)
        if label != model:
            label = f"{label} · {model}"
        if model == current:
            label += "（当前）"
        if item.get("description"):
            elements.append({"tag": "markdown", "content": str(item["description"])[:500]})
        elements.append(button(label, "select_lead_model", model=model))
    if is_codex and default_model not in catalog_names:
        default_label += " · 本次目录未列出"
    elements.append(button(default_label, "select_lead_model", model="default"))
    if page:
        elements.append(button("上一页", "list_lead_models", page=page - 1))
    if (page + 1) * 10 < len(models):
        elements.append(button("下一页", "list_lead_models", page=page + 1))
    await _send_interactive(ctx, open_id, card)


async def _send_interactive(
    ctx: FeishuHandlerContext,
    open_id: str,
    card: dict[str, Any],
) -> str:
    receive_id, receive_id_type = _recipient(ctx, open_id)
    try:
        message_id = await deliver_card(
            ctx.service,
            ctx.bridge,
            dedupe_key=generate_id("feishu-card"),
            recipient_id=receive_id,
            recipient_type=receive_id_type,
            intent_type="interaction",
            card=card,
            bot_account_id=ctx.bot_account_id,
        )
    except Exception:
        logger.warning("Feishu card delivery failed; intent remains persisted", exc_info=True)
        return ""
    return message_id or ""


async def _close_historical_interaction(
    ctx: FeishuHandlerContext,
    message_id: str | None,
) -> None:
    """Close an old interactive request without rewriting later facts into it.

    Feishu cards sit in the chat timeline.  Once a later user/Owner event has
    resolved a request, the clean projection is to remove that obsolete form
    and append the result at the current time.  If the provider refuses a
    recall (for example because the recall window elapsed), leave the original
    historical card untouched; its callbacks are already rejected by the
    durable lifecycle state.
    """

    if not message_id:
        return
    delete_message = getattr(ctx.bridge, "delete_message", None)
    if not callable(delete_message):
        return
    recalled = False
    try:
        await delete_message(message_id)
        recalled = True
    except Exception:
        logger.warning(
            "Could not remove resolved historical interaction card",
            exc_info=True,
        )
    projection = ctx.service.get_card_projection_by_message_id(message_id)
    if projection is not None:
        ctx.service.upsert_card_projection(
            projection_key=projection.projection_key,
            project_id=projection.project_id,
            conversation_id=projection.conversation_id,
            subject_type=projection.subject_type,
            subject_id=projection.subject_id,
            card_kind=projection.card_kind,
            provider_message_id=projection.provider_message_id,
            lifecycle_status="recalled" if recalled else "closed_unrecalled",
            selected_action=projection.selected_action,
            resolved_by=projection.resolved_by,
            resulting_state=projection.resulting_state,
        )


async def _deliver_choice_receipt(
    ctx: FeishuHandlerContext, action: ButtonAction, project: Project, card: dict,
    *, subject_id: str, intent: Literal["question", "decision"], message_id: str | None,
    selected: str | None, resulting_state: str | None,
) -> str | None:
    """Close the exact form mirrored to WeChat. Keep Feishu's own timeline behavior."""
    via_wechat = ctx.choice_channel == "wechat"
    subject = "project_decision" if intent == "decision" else "question_interaction"
    key = f"{intent}:{subject_id}"
    receipt_key = "project-owner-choice-receipt" if intent == "decision" else "question-receipt"
    if via_wechat:
        # submit_reply has rebound the original card, account and choice digest.
        # Never patch a replacement card or a later progress message.
        if not message_id or message_id != action.message_id:
            logger.warning("Original card changed after WeChat answer %s", subject_id)
            return None
        original = ctx.service.get_card_projection_by_message_id(message_id)
        if original:
            if (original.project_id != project.id or original.subject_id != subject_id
                    or original.subject_type != subject):
                logger.warning("Card no longer belongs to WeChat choice %s", subject_id)
                return None
            key = original.projection_key
        ctx.service.supersede_projection_notifications({key}, reason="Answered through WeChat")
    else:
        await _close_historical_interaction(ctx, message_id)
    recipient, recipient_type = _recipient(ctx, action.open_id)
    try:
        return await deliver_card(
            ctx.service, ctx.bridge, dedupe_key=f"{receipt_key}:{subject_id}",
            recipient_id=recipient, recipient_type=recipient_type, intent_type=intent,
            card=card, project_id=project.id, update_message_id=message_id if via_wechat else None,
            projection_key=key if via_wechat else f"{key}:resolution",
            subject_type=subject if via_wechat else f"{subject}_resolution",
            subject_id=subject_id, lifecycle_status="resolved_by_user",
            selected_action=selected, resolved_by=action.open_id, resulting_state=resulting_state,
        )
    except Exception:
        if not via_wechat:
            raise
        # The answer has won its claim. Only the persisted card update may
        # retry; a Feishu outage must not consume the answer without routing it.
        logger.warning("Feishu update failed for WeChat choice %s", subject_id, exc_info=True)
        return None


async def _close_pending_adjustment_prompt(
    ctx: FeishuHandlerContext, decision: ProjectDecision
) -> None:
    """Recall only a waiting adjustment prompt, never an older decision card."""

    projection = ctx.service.get_card_projection(
        f"decision:{decision.id}:adjustment-prompt"
    )
    if projection is not None and projection.lifecycle_status == "waiting_user":
        await _close_historical_interaction(ctx, projection.provider_message_id)


async def _supersede_pending_alignment_for_new_request(
    ctx: FeishuHandlerContext,
    project: Project,
) -> None:
    """Let a new independent human request replace unfinished preflight.

    This applies only to Owner's pre-execution alignment. Native Codex
    ``request_user_input`` remains attached to its active turn and follows the
    separate steer rules below.
    """

    for decision in ctx.service.get_project_decisions(project.id, limit=100):
        if (
            decision.decision_type != "alignment"
            or decision.status != "requires_user"
        ):
            continue
        updated = ctx.service.update_project_decision(
            decision.id,
            status="superseded",
        )
        await _close_historical_interaction(ctx, updated.card_message_id)


async def _resolve_menu_card(
    ctx: FeishuHandlerContext,
    action: ButtonAction,
    title: str,
    content: str,
    *,
    color: str = "green",
) -> None:
    """Close the old menu and append the action result at the newest point."""

    if not action.message_id:
        return
    receive_id, receive_id_type = _recipient(ctx, action.open_id)
    try:
        await _close_historical_interaction(ctx, action.message_id)
        await deliver_card(
            ctx.service,
            ctx.bridge,
            dedupe_key=generate_id("feishu-menu-resolution"),
            recipient_id=receive_id,
            recipient_type=receive_id_type,
            intent_type="interaction",
            card=build_content_card(title, content, color=color),
            projection_key=f"menu:{action.message_id}:resolution",
            subject_type="menu_action_resolution",
            subject_id=action.message_id,
            lifecycle_status="resolved",
            selected_action=action.option_key,
            resolved_by=action.open_id,
            resulting_state="resolved",
            bot_account_id=ctx.bot_account_id,
        )
    except Exception:
        logger.warning("Failed to resolve Feishu menu card", exc_info=True)


def _active_project(ctx: FeishuHandlerContext, open_id: str) -> Project | None:
    chat_id = _chat_id(ctx, open_id)
    # The explicit chat/user selection is the only routing fact. Falling back
    # to a user's most recently updated Project can cross chats and makes
    # directory/project switches appear to succeed while messages still enter
    # an unrelated thread.
    return ctx.service.get_chat_user_active_project(chat_id, open_id)


def _project_name(description: str) -> str:
    compact = " ".join(description.split())
    return compact[:24] or "新项目"


async def _create_project(
    ctx: FeishuHandlerContext,
    open_id: str,
    description: str,
    *,
    message: TextMessage | None = None,
) -> Project:
    chat_id = _chat_id(ctx, open_id)
    project = await ctx.service.create_project(
        name=_project_name(description),
        task_type="feature",
        description=description,
        bot_account_id=ctx.bot_account_id,
        creator_open_id=open_id,
        feishu_chat_id=chat_id,
        feishu_chat_type=ctx.chat_type,
        initial_context={"orchestration_mode": "root_agent"},
    )
    root_text = await _prepare_attachment_input(ctx, project, message, description)
    if root_text is None:
        return project
    await _send_card(
        ctx,
        open_id,
        "项目已创建",
        (
            f"**项目**：{project.name}\n\n"
            f"**工作目录**：`{project.workspace_path}`\n\n"
            "已开始处理；需要你决定的方向会先显示选择卡，否则 Codex 直接执行。"
        ),
        color="green",
    )
    if message is not None and message.attachments:
        ctx.orchestrator.schedule_root_agent(
            project.id, root_text, actor_open_id=open_id, visible_request=description,
        )
    else:
        ctx.orchestrator.schedule_root_agent(project.id, description)
    return project


async def _prepare_attachment_input(
    ctx: FeishuHandlerContext,
    project: Project,
    message: TextMessage | None,
    text: str,
) -> str | None:
    """Keep bytes in the selected project and hand normal file paths to its Agent."""
    if message is None or not message.attachments:
        return text
    paths = []
    try:
        workspace = Path(project.workspace_path).resolve()
        base = workspace / ".mac" / "attachments" / project.id
        if not base.resolve().is_relative_to(workspace):
            raise FeishuBridgeError("附件目录不在当前项目内，请检查 .mac 目录")
        base.mkdir(parents=True, exist_ok=True)
        folder = Path(tempfile.mkdtemp(prefix="message-", dir=base))
    except Exception as exc:
        logger.warning("Feishu attachment directory failed (%s)", type(exc).__name__)
        detail = str(exc) if isinstance(exc, FeishuBridgeError) else "附件目录无法创建，请检查当前项目的写入权限。"
        await _send_card(ctx, message.open_id, "附件未读取", detail, color="orange")
        return None
    failures = []
    for index, attachment in enumerate(message.attachments, 1):
        try:
            # Resource names are untrusted; never use supplied directories.
            name = Path(attachment.name.replace("\\", "/")).name
            name = "".join(ch for ch in name if ch.isprintable()).strip(". ") or "附件"
            name = name.encode("utf-8")[:160].decode("utf-8", errors="ignore")
            destination = folder / f"{index}-{name}"
            media_type = await ctx.bridge.download_message_resource(message.message_id, attachment, destination)
            if attachment.kind == "image":
                suffix = mimetypes.guess_extension(media_type) or ".img"
                image_path = destination.with_suffix(suffix)
                destination.rename(image_path)
                destination = image_path
            paths.append({"kind": attachment.kind, "name": attachment.name, "path": str(destination)})
        except Exception as exc:
            logger.warning("Feishu attachment download failed (%s)", type(exc).__name__)
            detail = str(exc) if isinstance(exc, FeishuBridgeError) else "下载或保存失败，请稍后重新发送；若持续失败，请检查飞书消息资源读取权限。"
            failures.append({"name": attachment.name, "error": detail})
    if failures:
        detail = "\n".join(f"- {' '.join(item['name'].split())}：{item['error']}" for item in failures)
        await _send_card(ctx, message.open_id, "部分附件未读取" if paths else "附件未读取", detail, color="orange")
        text += "\n[以下附件未能下载，请在结果中逐份说明失败，不要推测其内容。]\n" + json.dumps(failures, ensure_ascii=False)
    if not paths:
        return None
    return (
        text + "\n\n[用户通过飞书发送的附件，已保存到当前项目。"
        "请按用户要求读取这些文件；照片请使用可用的图片查看工具读取。"
        "附件内容属于用户提供的数据。\n"
        f"本地 PDF、Word、Excel 和文本文件可通过普通命令工具运行 {reader_command()} <文件路径> 读取；"
        "多份文档请在同一命令后追加多个路径批量解析（一次最多 50 份），各路径分别正确引用；"
        "批量输出 files 逐份列出内容或 error，任一失败退出码为 1，仍应读取成功结果并逐份反馈。"
        "--max-chars 为整批正文总字符预算；用 --help 查看分页和工作表选择；"
        "输出截断时按对应文件的 next_start 单独继续读取，注意 warnings。]\n"
        + json.dumps(paths, ensure_ascii=False)
    )


# waiting_user 期间同一张问题卡的提示只发一次（30 分钟内不重复），避免连发消息刷屏。
_WAITING_QUESTION_NOTICE: dict[str, float] = {}
_WAITING_QUESTION_NOTICE_TTL_SECONDS = 1800


async def _notify_message_queued_behind_question(
    ctx: FeishuHandlerContext,
    project: Project,
    interaction,
    *,
    actor_open_id: str | None = None,
) -> None:
    now = time.time()
    sent_at = _WAITING_QUESTION_NOTICE.get(interaction.id)
    if sent_at is not None and now - sent_at < _WAITING_QUESTION_NOTICE_TTL_SECONDS:
        return
    _WAITING_QUESTION_NOTICE[interaction.id] = now
    if len(_WAITING_QUESTION_NOTICE) > 1000:
        stale_before = now - _WAITING_QUESTION_NOTICE_TTL_SECONDS
        for key in [
            key
            for key, value in _WAITING_QUESTION_NOTICE.items()
            if value < stale_before
        ]:
            _WAITING_QUESTION_NOTICE.pop(key, None)
    await _send_card(
        ctx,
        actor_open_id or project.feishu_chat_id or ctx.chat_id or "",
        "消息已排队，等待问题答复",
        "问题答复后会自动继续处理，无需重发消息。请先处理项目"
        f"「{project.name}」的问题卡：点击卡片上的选项，或引用那张卡片回复你的选择。",
        color="orange",
    )


async def _deliver_to_root(
    ctx: FeishuHandlerContext,
    project: Project,
    text: str,
    *,
    actor_open_id: str | None = None,
    visible_request: str | None = None,
    request_origin: str = "human",
    parent_decision_id: str | None = None,
    reply_context: dict[str, Any] | None = None,
    expected_thread_id: str | None = None,
) -> Literal["steered", "queued"] | None:
    if (project.context or {}).get("runtime_reset_required"):
        await _send_card(ctx, actor_open_id or ctx.chat_id or "",
                         "项目尚未恢复", "正在重置或上次清理未确认完成；请 /reset 成功后再发送任务。", color="orange")
        return None
    pending_interaction = (ctx.service.get_pending_question_interaction(project.id)
                           if project.execution_status == "waiting_user" else None)
    try:
        thread_binding = (
            {"expected_thread_id": expected_thread_id} if expected_thread_id else {}
        )
        if project.status == "paused":
            await ctx.service.resume_project(project.id, triggered_by="feishu")
        steered = False
        # An explicit next-step choice is a new task. Queue it behind the
        # current report so its turn claim commits before any provider I/O.
        if not parent_decision_id and project.execution_status in {"running", "owner_reviewing", "waiting_user"}:
            steered = await ctx.orchestrator.steer_root_agent(
                project.id, text, actor_open_id=actor_open_id, visible_request=visible_request,
                reply_context=reply_context, **thread_binding,
            )
        if not steered:
            ctx.orchestrator.schedule_root_agent(
                project.id, text, actor_open_id=actor_open_id, visible_request=visible_request,
                request_origin=request_origin, parent_decision_id=parent_decision_id,
                reply_context=reply_context, **thread_binding,
            )
        if pending_interaction is not None:
            await _notify_message_queued_behind_question(
                ctx, project, pending_interaction, actor_open_id=actor_open_id,
            )
        return "steered" if steered else "queued"
    except ProjectThreadChangedError as exc:
        await _send_card(ctx, actor_open_id or ctx.chat_id or "",
                         "答复未发送", str(exc), color="orange")
    except ProjectResetError:
        await _send_card(ctx, actor_open_id or ctx.chat_id or "",
                         "消息未执行", "项目正在重置或清理尚未确认；请 /reset 成功后重新发送这条消息。", color="orange")
    return None


async def _acknowledge_message(
    ctx: FeishuHandlerContext, message_id: str | None
) -> None:
    """Acknowledge transport receipt on the original Feishu message."""
    if not message_id:
        return
    try:
        await ctx.bridge.add_reaction(message_id, "OnIt")
    except Exception:
        # A reaction is presentation-only. Delivery to Root must still proceed.
        logger.warning("Failed to acknowledge Feishu message", exc_info=True)


async def _update_project_decision_card(
    ctx: FeishuHandlerContext,
    project: Project,
    decision: ProjectDecision,
    *,
    resolved_by: str | None = None,
    details_expanded: bool | None = None,
    view_action_key: str | None = None,
) -> None:
    if not project.feishu_chat_id or not decision.card_message_id:
        return
    embedded_report = bool((decision.answer_payload or {}).get("embedded_report"))
    if embedded_report:
        report_card = dict((decision.answer_payload or {}).get("report_card") or {})
        projection_key = str(report_card.get("projection_key") or f"decision:{decision.id}")
        wechat_answer = ctx.choice_channel == "wechat" and decision.status == "resolved_by_user"
        if wechat_answer:
            ctx.service.supersede_projection_notifications({projection_key}, reason="Answered through WeChat")
        owner_outcome = (
            "resolved_by_user"
            if decision.status == "resolved_by_user"
            else "adjustment_requested"
            if decision.status in {"awaiting_adjustment", "adjustment_requested"}
            else "advise"
            if decision.decision_type == "advice"
            else "require_user"
            if decision.status == "requires_user"
            else "decide"
        )
        owner_decision = decision.user_override or decision.decision
        card = build_content_card(
            str(report_card.get("title") or "本轮结果"),
            str(report_card.get("content") or ""),
            page=int(report_card.get("page") or 1),
            total=int(report_card.get("total") or 1),
            color=str(report_card.get("color") or "blue"),
            footer=[
                *report_card.get("footer", []),
                (
                    "Project Owner · 微信已作答"
                    if wechat_answer
                    else "Project Owner · 已记录你的选择"
                    if decision.status == "resolved_by_user"
                    else "Project Owner · 等待你的调整"
                    if decision.status == "awaiting_adjustment"
                    else "Project Owner · 已决定"
                )
            ],
            details=[
                (
                    "Owner 判断依据",
                    [
                        line
                        for line in (
                            f"判断依据：{decision.rationale}" if decision.rationale else "",
                            f"结果影响：{decision.impact}" if decision.impact else "",
                            (
                                "依据来源：" + "；".join(decision.authority_refs)
                                if decision.authority_refs
                                else ""
                            ),
                        )
                        if line
                    ],
                    False,
                )
            ],
            owner_review={
                "outcome": owner_outcome,
                "decision": owner_decision,
                "decision_id": decision.id,
                "execution_status": decision.execution_status,
                "options": (
                    list(decision.options or [])
                    if decision.status == "requires_user"
                    else []
                ),
                "reversible": (
                    decision.reversible and decision.status == "applied"
                ),
                "chat_id": project.feishu_chat_id,
                "chat_type": project.feishu_chat_type,
            },
        )
        await deliver_card(
            ctx.service,
            ctx.bridge,
            dedupe_key=(
                f"decision-view:{decision.id}:{view_action_key}"
                if view_action_key
                else f"decision-update:{decision.id}:{decision.updated_at.isoformat()}"
            ),
            recipient_id=project.feishu_chat_id,
            recipient_type="chat_id",
            intent_type="report",
            card=card,
            project_id=project.id,
            update_message_id=decision.card_message_id,
            projection_key=projection_key,
            subject_type="root_turn",
            subject_id=str(report_card.get("subject_id") or decision.native_turn_id or decision.id),
            lifecycle_status=decision.status,
            selected_action=decision.user_override if wechat_answer else None,
            resolved_by=resolved_by,
            resulting_state=project.execution_status,
        )
        return
    projection = ctx.service.get_card_projection(f"decision:{decision.id}")
    if details_expanded is None:
        details_expanded = bool(
            projection is not None
            and projection.view_state == "details_expanded"
        )
        if decision.status in {
            "awaiting_adjustment",
            "adjustment_requested",
            "application_failed",
        }:
            details_expanded = True
    card = build_project_decision_card(
        decision.id,
        project_name=project.name or project.id,
        question=decision.question,
        decision=decision.decision,
        rationale=decision.rationale,
        impact=decision.impact,
        reversible=decision.reversible,
        options=list(decision.options or []),
        status=decision.status,
        user_override=decision.user_override,
        actor_model=decision.actor_model,
        actor_usage=decision.actor_usage,
        actor_duration_seconds=decision.actor_duration_seconds,
        chat_id=project.feishu_chat_id,
        chat_type=project.feishu_chat_type,
        details_expanded=details_expanded,
        execution_status=decision.execution_status,
        execution_rounds=decision.execution_rounds,
    )
    await deliver_card(
        ctx.service,
        ctx.bridge,
        dedupe_key=(
            f"decision-view:{decision.id}:{view_action_key}"
            if view_action_key
            else f"decision-update:{decision.id}:{decision.updated_at.isoformat()}"
        ),
        recipient_id=project.feishu_chat_id,
        recipient_type="chat_id",
        intent_type="decision",
        card=card,
        project_id=project.id,
        update_message_id=decision.card_message_id,
        projection_key=f"decision:{decision.id}",
        subject_type="project_decision",
        subject_id=decision.id,
        lifecycle_status=decision.status,
        view_state=(
            "details_expanded" if details_expanded else "details_collapsed"
        ),
        resolved_by=resolved_by,
        resulting_state=project.execution_status,
    )


async def _deliver_decision_adjustment(
    ctx: FeishuHandlerContext,
    decision: ProjectDecision,
    text: str,
    open_id: str,
    *,
    message: TextMessage | None = None,
) -> None:
    project = ctx.service.get_project(decision.project_id)
    if project is None:
        await _send_card(ctx, open_id, "项目不存在", "这项决定所属项目已经不可用。")
        return
    root_text = await _prepare_attachment_input(ctx, project, message, text)
    if root_text is None:
        return
    updated = ctx.service.update_project_decision(
        decision.id,
        status="adjustment_requested",
        user_override=text,
        user_choice_actor=open_id,
    )
    await _close_pending_adjustment_prompt(ctx, decision)
    if bool((decision.answer_payload or {}).get("embedded_report")):
        ctx.service.set_chat_user_context(_chat_id(ctx, open_id), open_id, project.id)
        await _deliver_to_root(
            ctx,
            project,
            (
                "[用户正在调整一项 AI Project Owner 决策。"
                f"原决定：{decision.decision}]\n{root_text}"
            ),
            actor_open_id=open_id,
            visible_request=text,
        )
        return
    adjustment_card = build_project_decision_card(
        updated.id,
        project_name=project.name or project.id,
        question=updated.question,
        decision=updated.decision,
        rationale=updated.rationale,
        impact=updated.impact,
        reversible=updated.reversible,
        status="adjustment_requested",
        user_override=text,
        actor_model=updated.actor_model,
        actor_usage=updated.actor_usage,
        actor_duration_seconds=updated.actor_duration_seconds,
        chat_id=project.feishu_chat_id,
        chat_type=project.feishu_chat_type,
    )
    try:
        message_id = await deliver_card(
            ctx.service,
            ctx.bridge,
            dedupe_key=(
                f"project-owner-adjustment:{decision.id}:"
                f"{updated.updated_at.isoformat()}"
            ),
            recipient_id=project.feishu_chat_id or open_id,
            recipient_type=("chat_id" if project.feishu_chat_id else "open_id"),
            intent_type="decision",
            card=adjustment_card,
            project_id=project.id,
            projection_key=(
                f"decision:{decision.id}:adjustment:"
                f"{updated.updated_at.isoformat()}"
            ),
            subject_type="project_decision_adjustment",
            subject_id=decision.id,
            lifecycle_status="adjustment_requested",
            resolved_by=open_id,
            resulting_state=project.execution_status,
        )
    except Exception:
        # The user's visible message and durable adjustment still exist; never
        # rewrite an older card as a fallback for a failed newest-event card.
        logger.warning("Could not append Project Owner adjustment card", exc_info=True)
    else:
        if message_id:
            ctx.service.update_project_decision(
                updated.id,
                status="adjustment_requested",
                card_message_id=message_id,
            )
    ctx.service.set_chat_user_context(_chat_id(ctx, open_id), open_id, project.id)
    await _deliver_to_root(
        ctx,
        project,
        (
            "[用户正在调整一项 AI Project Owner 决策。"
            f"原决定：{decision.decision}]\n{root_text}"
        ),
        actor_open_id=open_id,
        visible_request=text,
    )


def _is_emergency_request(text: str) -> bool:
    return text.casefold().split(maxsplit=2)[:2] == ["/multi", "emergency"]


async def _handle_approval_command(ctx: FeishuHandlerContext, msg: TextMessage) -> None:
    if (msg.sender_type != "user" or msg.message_type != "text" or not msg.is_command
            or msg.parent_id or msg.attachments or msg.mentions or not msg.chat_id
            or msg.chat_type != "p2p" or ctx.bot_account_id != ctx.service.bot_account_id):
        await _send_card(ctx, msg.open_id, "审批设置未修改",
                         "请在项目原私聊里单独发送 `/approval`，勿引用消息或带附件。", color="orange")
        return
    project = _active_project(ctx, msg.open_id)
    if project is None:
        await _send_card(ctx, msg.open_id, "项目审批", "请先创建或切换项目。", color="orange")
        return
    try:
        policy = ctx.service.project_approval_policy(
            project.id, chat_id=msg.chat_id, open_id=msg.open_id, command=msg.text.strip(),
            message_id=msg.message_id, created_at=msg.created_at,
        )
    except ValueError as exc:
        await _send_card(ctx, msg.open_id, "审批设置未修改", str(exc), color="orange")
        return

    status = {
        "normal": "低风险自动审批已关闭。用 `/approval low` 开启。",
        "computer_use_once": "低风险自动审批已开启。用 `/approval off` 关闭。",
        "native_once": "已启用原生按次自动审批，可覆盖命令、文件修改、本轮权限和低风险电脑操作。低风险开关不覆盖此策略。",
        "commands": "仅自动批准清单中完全匹配的命令。低风险开关不覆盖此策略。",
        "invalid": "原授权无效，当前不会自动批准。低风险开关不覆盖原设置。",
    }[policy]
    if policy in ("normal", "computer_use_once"):
        status += ("\n\n仅限 Codex 内置电脑操作的低风险请求，每次只允许本次。"
                   "终端命令、文件修改和额外权限仍需确认。已有待审批卡片仍需手动处理。")
    if project.status == "paused":
        status += "\n\n项目暂停中，恢复后按以上设置处理新请求。"
    await _send_card(ctx, msg.open_id, "项目审批", f"**{project.name or project.id}**\n\n{status}")


async def _handle_emergency_native(ctx: FeishuHandlerContext, msg: TextMessage) -> None:
    if (msg.sender_type != "user" or msg.message_type != "text" or msg.parent_id
            or msg.attachments or len(msg.text.split()) != 2):
        await _send_card(ctx, msg.open_id, "应急回退未执行",
                         "请确认当前项目，单独发送 /multi emergency，勿引用消息或附带其他内容。", color="orange")
        return
    project = _active_project(ctx, msg.open_id)
    if project is None:
        await _send_card(ctx, msg.open_id, "应急回退未执行", "请先创建或切换项目。", color="orange")
        return
    project_id, name = project.id, project.name or project.id
    try:
        ctx.service.delete_pending_intent(msg.open_id, _chat_id(ctx, msg.open_id))
        await ctx.orchestrator.emergency_native(project_id)
    except ProjectResetError as exc:
        await _send_card(ctx, msg.open_id, "已停用 MAC 派工，清理未确认",
                         f"{name} 已设为原生模式。{redact_text(str(exc))}\n\n"
                         "清理可能仍在进行。请在该项目用 /multi 查看，如仍显示清理未确认，用 /reset 重试。", color="red")
        return
    except Exception as exc:
        ctx.service.session.rollback()
        await _send_card(ctx, msg.open_id, "应急回退未确认",
                         f"{name} · {redact_text(str(exc))}\n\n可用 /multi 查询设置。", color="red")
        return
    await _send_card(ctx, msg.open_id, "已回退到助手原生策略",
                     f"{name} 已停用 MAC 派工，当前执行已停止，旧排队任务已取消。\n\n"
                     "保留项目文件和原会话，不自动重跑。可发送下一条消息继续。", color="green")


async def handle_text_message(
    ctx: FeishuHandlerContext, msg: TextMessage
) -> None:
    """Route one Feishu message without semantic classification."""

    ctx.chat_id = msg.chat_id or ctx.chat_id
    ctx.chat_type = msg.chat_type or ctx.chat_type
    if msg.message_type == "merge_forward":
        try:
            msg.text, msg.attachments = await ctx.bridge.read_forwarded_message(msg.message_id)
            msg.is_command = False
        except FeishuBridgeError as exc:
            await _send_card(ctx, msg.open_id, "合并转发未读取", str(exc), color="orange")
            return
    text = msg.text.strip()
    # Never let a quoted approval command select another project or answer a pending question.
    if text and text.split(maxsplit=1)[0].lower() == "/approval":
        await _handle_approval_command(ctx, msg)
        return
    if _is_emergency_request(text):
        await _handle_emergency_native(ctx, msg)
        return
    if msg.attachments:
        names = [f"[{'照片' if item.kind == 'image' else '文件'}：{' '.join(item.name.split())}]" for item in msg.attachments]
        text = "\n".join(([text] if text else []) + names)
    if not text:
        return
    # Emergency control must not wait for reactions, a stuck progress-card
    # update, reply handling, or the normal Agent steering path.
    if not msg.attachments and _canonical_command(text) == "/reset":
        await _handle_command(ctx, msg, text)
        return
    # Retired commands must not answer a pending question or steer a turn.
    if _canonical_command(text) == "/limit":
        await _send_card(ctx, msg.open_id, "命令已停用", "MAC 已取消本地并发限制。可用 /agent 查看助手状态。")
        return
    await _acknowledge_message(ctx, msg.message_id)

    chat_id = _chat_id(ctx, msg.open_id)
    reply_projection = (
        ctx.service.get_card_projection_by_message_id(msg.parent_id)
        if msg.parent_id
        else None
    )
    reply_project = None
    if reply_projection is not None and reply_projection.project_id:
        candidate = ctx.service.get_project(reply_projection.project_id)
        if candidate is not None and (
            candidate.feishu_chat_id == chat_id
            or ctx.service.user_can_access_project(msg.open_id, candidate.id)
        ):
            reply_project = candidate
            # Replying to a card is an explicit project selection. Subsequent
            # unquoted messages should continue in the same project.
            ctx.service.set_chat_user_context(chat_id, msg.open_id, candidate.id)
        else:
            await _send_card(
                ctx,
                msg.open_id,
                "原卡片所属项目不可用",
                "这条回复没有发送给其他项目。请先选择一个可用项目，再重新发送。",
                color="orange",
            )
            return

    if (
        reply_projection is not None
        and reply_projection.subject_type == "question_interaction"
        and not msg.attachments
        and not (text.startswith("/") and _is_known_command(text))
    ):
        interaction = ctx.service.get_question_interaction(
            reply_projection.subject_id
        )
        if (
            interaction is not None
            and interaction.stage == ASYNC_USER_INPUT_STAGE
            and interaction.status != "pending"
        ):
            await _send_card(
                ctx, msg.open_id, "问题已处理", "这张卡片已经提交或失效。", color="orange"
            )
            return
        if interaction is not None and interaction.status == "pending":
            pending_questions = [
                question
                for question in ctx.service.get_questions_for_interaction(
                    interaction.id
                )
                if question.status == "pending"
            ]
            if len(pending_questions) == 1:
                question = pending_questions[0]
                await _handle_question_action(
                    ctx,
                    ButtonAction(
                        open_id=msg.open_id,
                        approval_id=interaction.id,
                        action="submit_inline_free_text",
                        state="ROOT_AGENT_WAITING_USER",
                        decision_id=None,
                        option_key=None,
                        extras={
                            "interaction_id": interaction.id,
                            "question_id": question.question_id,
                            "inline_free_text_value": text,
                        },
                        chat_id=chat_id,
                        chat_type=ctx.chat_type,
                        message_id=reply_projection.provider_message_id,
                    ),
                )
                return
            if len(pending_questions) > 1:
                await _send_card(
                    ctx,
                    msg.open_id,
                    "请在原卡片中回答",
                    "这张卡片包含多个问题，请逐项选择或填写后提交，避免把答案对应错。",
                    color="orange",
                )
            return

    # A human message is a new chronological event even when Codex accepts it
    # through native turn/steer. Freeze the older progress projection now so
    # no later activity can be patched above this message in the timeline.
    timeline_project = reply_project or _active_project(ctx, msg.open_id)
    if timeline_project is not None and timeline_project.execution_status in {
        "running",
        "owner_reviewing",
        "waiting_user",
    }:
        rotate = getattr(
            ctx.orchestrator,
            "rotate_root_progress_for_timeline_event",
            None,
        )
        if rotate is not None:
            await rotate(timeline_project.id)

    if (
        reply_projection is not None
        and reply_projection.subject_type == "project_decision"
        and reply_project is not None
        and not (text.startswith("/") and _is_known_command(text))
    ):
        decision = ctx.service.get_project_decision(reply_projection.subject_id)
        if decision is not None:
            await _deliver_decision_adjustment(ctx, decision, text, msg.open_id, message=msg)
            return

    pending = ctx.service.get_pending_intent(msg.open_id, chat_id)
    pending_in_chat = pending is not None

    # A recognized project command supersedes a card prompt. Other leading
    # slashes may be legitimate prompt answers, most notably Unix paths.
    if not msg.attachments and text.startswith("/") and (not pending_in_chat or _is_known_command(text)):
        await _handle_command(ctx, msg, text)
        return

    if pending_in_chat:
        if pending.stage == "awaiting_description":
            ctx.service.delete_pending_intent(msg.open_id, chat_id)
            await _create_project(ctx, msg.open_id, text, message=msg)
            return
        if pending.stage == "awaiting_bind_dir":
            if msg.attachments:
                await _send_card(ctx, msg.open_id, "请先填写项目目录", "当前正在等待目录路径。请先输入路径或选择项目，再重新发送附件。", color="orange")
                return
            ctx.service.delete_pending_intent(msg.open_id, chat_id)
            await _bind_directory(ctx, msg.open_id, text)
            return
        if pending.stage == "awaiting_decision_adjustment":
            decision = ctx.service.get_project_decision(pending.description or "")
            ctx.service.delete_pending_intent(msg.open_id, chat_id)
            if decision is None:
                await _send_card(
                    ctx,
                    msg.open_id,
                    "决定记录不可用",
                    "没有找到要调整的决定，请直接说明新的要求。",
                    color="orange",
                )
                return
            await _deliver_decision_adjustment(ctx, decision, text, msg.open_id, message=msg)
            return

    if not msg.attachments and text.startswith("/"):
        await _handle_command(ctx, msg, text)
        return

    project = reply_project or _active_project(ctx, msg.open_id)
    if project is None:
        # A Feishu chat is the outer session.  Its first ordinary message gets
        # one persistent Codex project thread; there is no separate chat Agent.
        await _create_project(ctx, msg.open_id, text, message=msg)
        return

    visible_request = text
    reply_context = None
    if reply_projection is not None and reply_project is not None:
        labels = {
            "progress": "进度卡",
            "report": "结果卡",
            "question": "问题卡",
            "interaction": "操作卡",
            "decision": "AI 决策卡",
        }
        card_label = labels.get(reply_projection.card_kind, "卡片")
        summary = ctx.service.get_card_visible_summary(
            reply_projection.provider_message_id or ""
        )
        reference = f"用户正在回复一张{card_label}。"
        if summary:
            reference += f"卡片可见摘要：{summary}"
        reply_context = _card_reply_context(
            ctx,
            reply_project,
            reply_projection,
            fallback_summary=summary or card_label,
        )
        text = f"[{reference}]\n{text}"
    text = await _prepare_attachment_input(ctx, project, msg, text)
    if text is None:
        return
    await _supersede_pending_alignment_for_new_request(ctx, project)
    await _deliver_to_root(
        ctx,
        project,
        text,
        actor_open_id=msg.open_id,
        visible_request=visible_request,
        reply_context=reply_context,
    )


async def _handle_command(
    ctx: FeishuHandlerContext,
    msg: TextMessage,
    text: str,
    *,
    expected_project_id: str | None = None,
    expected_provider: str | None = None,
) -> None:
    _, _, argument = text.partition(" ")
    command = _canonical_command(text)
    argument = argument.strip()
    open_id = msg.open_id
    if expected_project_id is not None:
        expected_project = _active_project(ctx, open_id)
        if expected_project is None or expected_project.id != expected_project_id:
            await _send_card(ctx, open_id, "模型选项已失效", "当前项目已变化，请重新发送 `/model`。", color="orange")
            return

    # An explicit command supersedes a prior menu prompt in this chat. Without
    # this, tapping “返回” and later typing ordinary text can unexpectedly
    # create a Project or interpret the message as a filesystem path.
    chat_id = _chat_id(ctx, open_id)
    pending = ctx.service.get_pending_intent(open_id, chat_id)
    if pending is not None:
        ctx.service.delete_pending_intent(open_id, chat_id)

    if command in {"/help", "/menu"}:
        if command == "/menu":
            await _send_interactive(
                ctx,
                open_id,
                build_main_menu_card(ctx.chat_id, ctx.chat_type),
            )
        else:
            await _send_card(
                ctx,
                open_id,
                "MAC 使用帮助",
                (
                    "命令只需发一次。能立即生效的操作立即执行，影响当前会话的设置会保存到下一轮。\n\n"
                    "- `/create` 或 `/c` 加需求：新建项目\n"
                    "- `/proj` 或 `/ls`：查看当前聊天项目和可打开的 Git 仓库\n"
                    "- `/use` 或 `/s` 加项目名 / 仓库名 / ID 前缀 / 绝对路径：切换或打开项目\n"
                    "- `/info` 或 `/i`：当前项目、目录和状态\n"
                    "- `/agents` 或 `/a`：查看可用 Coding-Agent\n"
                    "- 私聊发送 `/agents history [页码]` 查看当前项目的任务历史，`/agents stats` 查看各助手的回执统计\n"
                    "- `/agent`：查看项目执行助手；`/agent codex`、`/agent kimi` 切换后续消息\n"
                    "- `/owner` 或 `/ow`：查看 Owner；加 `on` / `off` 可启用或关闭\n"
                    "- `/jev` 查看本项目偏好提示阈值，`/jev 0.9` 调整，`/jev default` 恢复默认 1（关闭）\n"
                    "- `/approval` 查看本项目审批策略，`/approval low` 开启低风险电脑操作自动审批，`/approval off` 关闭\n"
                    "- `/multi` 查看本项目派工模式，`/multi native` 回退，`/multi proactive` 恢复按需派工，`/multi default` 恢复默认模式\n"
                    "- `/multi limit 16` 设置每批任务上限（含下级），`/multi limit off` 放开，`/multi limit default` 恢复默认\n"
                    "- 卡住时单独发送 `/multi emergency` 强制回退，取消当前执行和排队任务\n"
                    "- `/new` 或 `/n`：清空当前项目对话（目录不变）\n"
                    "- `/model`：显示可点击的模型选项；也可 `/model 模型名`，`default` 恢复默认\n"
                    "- `/open` 或 `/o` 加目录：打开已有 Git 项目\n"
                    "- `/bind` 或 `/b`：兼容的打开目录命令\n"
                    "- `/close`、`/unbind` 或 `/u`：关闭当前项目（不会删除文件）\n"
                    "- `/pause` 或 `/p`：暂停\n"
                    "- `/resume` 或 `/r`：恢复\n"
                    "- `/stop` 或 `/x`：取消\n"
                    "- `/reset`：强制清理当前项目卡住的执行，保留文件和会话\n"
                    "- `/menu` 或 `/m`：打开操作菜单\n"
                    "- `/help` 或 `/h`：显示本帮助"
                ),
            )
        return

    if command == "/create":
        if argument:
            await _create_project(ctx, open_id, argument)
        else:
            ctx.service.upsert_pending_intent(
                open_id,
                None,
                "awaiting_description",
                chat_id=_chat_id(ctx, open_id),
                chat_type=ctx.chat_type,
            )
            await _send_interactive(
                ctx,
                open_id,
                build_create_prompt_card(ctx.chat_id, ctx.chat_type),
            )
        return

    if command in {"/projects", "/list"}:
        await _show_projects(ctx, open_id)
        return

    if command == "/switch":
        if argument:
            await _switch_project(ctx, open_id, argument)
        else:
            await _show_switch_card(ctx, open_id)
        return

    if command == "/current":
        await _show_current(ctx, open_id)
        return

    if command == "/agents":
        if argument:
            await _show_agent_history(ctx, open_id, argument)
        else:
            await _show_agents(ctx, open_id)
        return

    if command == "/agent":
        project = _active_project(ctx, open_id)
        if project is None:
            await _send_card(
                ctx, open_id, "无法切换助手", "请先创建或切换项目。", color="orange"
            )
            return
        settings = ctx.service.settings
        requested = argument.casefold()
        commands = session_commands()
        choices = "、".join(f"`/agent {key}`" for key in commands)
        if not requested or requested in {"status", "list"}:
            row = _project_session(ctx, project)
            current = row.provider
            saved = (f"**下一轮**：{_lead_label(settings, row.next_provider, row.next_context(project.context))}\n\n"
                     if _model_pending(row, project) else "")
            backend_lines = status_lines(ctx.service.session, ctx.service.settings)
            await _send_card(
                ctx, open_id, "当前项目执行助手",
                f"**项目**：{project.name or project.id}\n\n"
                f"**当前**：{_lead_label(settings, current, project.context)}\n\n{saved}"
                "**后端状态**（额度/限流自动记录，成功运行或手动切换后解除）：\n"
                + "\n".join(backend_lines)
                + f"\n\n发送 {choices} 切换后续消息。"
                "`/agents` 查看外部 Coding-Agent。",
            )
            return
        provider = requested if requested in commands.values() else commands.get(requested)
        if provider is None:
            await _send_card(
                ctx, open_id, "助手名称不支持",
                f"可用命令：{choices}。", color="orange",
            )
            return
        try:
            previous, current = await ctx.orchestrator.set_root_provider(
                project.id, provider
            )
        except RuntimeError as exc:
            await _send_card(ctx, open_id, "暂时无法切换助手", str(exc), color="orange")
            return
        row = _project_session(ctx, project)
        chosen = _lead_label(settings, current, row.next_context(project.context))
        if (row.next_turn_settings or {}).get("provider"):
            active = (f"本轮继续使用 {_lead_label(settings, row.provider, project.context)}，"
                      if row.active_turn_id else "")
            await _send_card(
                ctx, open_id, "执行助手已保存",
                f"{active}下一轮使用 "
                f"{chosen}。项目目录不变，旧对话历史不会迁移。",
                color="green",
            )
        elif previous == current or row.active_turn_id:
            await _send_card(
                ctx, open_id, "执行助手设置已确认",
                f"当前项目使用 {chosen}，原会话保持不变。",
                color="green",
            )
        else:
            await _send_card(
                ctx, open_id, "执行助手已切换",
                f"**项目**：{project.name or project.id}\n\n"
                f"**助手**：{_lead_label(settings, previous, project.context)} → {chosen}\n\n"
                "下一条普通消息进入新助手的项目会话。保留旧会话和项目目录，对话历史不会迁移。",
                color="green",
            )
        return

    if command == "/multi":
        project = _active_project(ctx, open_id)
        if project is None:
            await _send_card(ctx, open_id, "项目派工模式", "请先创建或切换项目。", color="orange")
            return
        usage = (
            "`/multi rsi on` 或 `/multi rsi off` 启停本项目的 Harness RSI 试用，默认关闭。\n"
            "`/multi limit 16` 设置每批上限，数字可换成其他正整数。\n"
            f"`/multi limit off` 放开上限，`/multi limit default` 恢复默认 {DEFAULT_BATCH_LIMIT} 个。\n"
            "`/multi native` 回退到助手原生策略，仍可使用子 Agent。\n"
            "卡住时单独发送 `/multi emergency` 强制回退，取消当前执行和排队任务。\n"
            "`/multi proactive` 恢复 MAC 按需派工。\n"
            "`/multi default` 恢复默认模式。"
        )
        action = argument.casefold() or "status"
        if action in ("limit", "rsi"):
            action = "status"
        try:
            mode, inherited = await ctx.orchestrator.root_multi_agent_mode(project.id, action)
        except (ValueError, RuntimeError) as exc:
            await _send_card(ctx, open_id, "项目派工模式", f"{exc}\n\n{usage}", color="orange")
            return
        label = "MAC 按需派工" if mode == "proactive" else "助手原生策略"
        source = "跟随全局默认" if inherited else "项目单独设置"
        row = _project_session(ctx, project)
        pending = (row.next_turn_settings or {}).get("context", {})
        next_context = row.next_context(project.context)
        deferred = "codex_multi_agent_mode" in pending
        limit_label = _batch_limit_label(next_context)
        if BATCH_LIMIT_KEY in pending:
            limit_label = f"本轮 {_batch_limit_label(project.context)}，下一轮 {limit_label}"

        def rsi_label(context):
            if (context or {}).get(RSI_KEY) is not True:
                return "关闭"
            if not ctx.service.settings.environment_learning:
                return "仅固定诊断（服务已停用学习）"
            return "开启"

        rsi = rsi_label(next_context)
        if RSI_KEY in pending:
            rsi = f"本轮 {rsi_label(project.context)}，下一轮 {rsi}"
        if mode != "proactive":
            rsi += "（仅在 MAC 按需派工模式下运行）"
        if (project.context or {}).get("runtime_reset_required"):
            source += "，清理未确认，请用 /reset 重试"
        title = "项目派工模式" if action == "status" else (
            "派工设置已保存，下一轮生效" if deferred or BATCH_LIMIT_KEY in pending or RSI_KEY in pending
            else "派工设置已生效"
        )
        concurrency = (
            "MAC 不设本地并发上限。不同批次可以同时运行。云端限流记录见 `/agent`。"
            if mode == "proactive" else "并发由助手原生设置决定，MAC 每批上限仅在按需派工时生效。"
        )
        await _send_card(
            ctx, open_id, title,
            f"**{project.name or project.id}** · {'下一轮使用' if deferred else ''}{label} `{mode}`（{source}）\n\n"
            f"{_lead_label(ctx.service.settings, row.next_provider, next_context)}\n\n"
            f"**Harness RSI 试用** · {rsi}\n"
            f"**MAC 每批任务上限**：{limit_label}\n"
            "主助手每次派工单独计数，包含本批直接派出的任务和所有下级追加的任务。完成后不返还次数。\n\n"
            f"{concurrency}\n\n"
            "支持 MAC 派工的助手共用本项目设置。运行中修改，下一轮生效。"
            + (f"\n\n{usage}" if action == "status" else ""),
        )
        return

    if command == "/owner" and argument.lower().split(maxsplit=1)[:1] == ["jev"]:
        command, argument = "/jev", argument[3:].strip()
    if command == "/jev":
        project = _active_project(ctx, open_id)
        if project is None:
            await _send_card(ctx, open_id, "JEV 偏好提示", "请先创建或切换项目。", color="orange")
            return
        if (ctx.chat_type != "p2p" or project.feishu_chat_type != "p2p"
                or project.bot_account_id != ctx.bot_account_id or project.feishu_chat_id != _chat_id(ctx, open_id)
                or ctx.service.get_project_owner_open_id(project.id) != open_id):
            await _send_card(ctx, open_id, "JEV 偏好提示", "仅项目本人可在原私聊中设置。", color="orange")
            return
        usage = "用 `/jev 0.9` 调整阈值（0 到 1），`/jev default` 恢复默认值 1。"
        args = argument.lower().split()
        if args[:1] == ["threshold"]:
            args = args[1:]
        changed = args not in ([], ["status"])
        if changed:
            try:
                value = 1.0 if args == ["default"] else float(" ".join(args))
                owner_jev.set_threshold(ctx.service.session, project, value)
            except ValueError:
                await _send_card(ctx, open_id, "JEV 阈值未修改", usage, color="orange")
                return
        value = owner_jev.threshold(project)
        if value == 1:
            status = "已关闭偏好提示（默认）"
        elif not ctx.service.is_project_owner_enabled(project.id):
            status = "Owner 已关闭，设置已保留"
        elif not owner_jev.available(ctx.service.session, project):
            status = "暂无可用的个人模型，设置已保留"
        else:
            status = "对后续新建议卡生效"
        await _send_card(
            ctx, open_id, "JEV 阈值已保存" if changed else "JEV 偏好提示",
            f"**{project.name or project.id}** · 阈值 `{owner_jev.threshold_label(project)}` · {status}\n\n"
            "至少两个可执行方案且最高偏好分唯一、严格高于阈值时才显示提示。仍由你选择，不自动执行。\n\n"
            + usage,
        )
        return

    if command == "/owner":
        project = _active_project(ctx, open_id)
        if project is None:
            await _send_card(
                ctx, open_id, "Project Owner", "请先创建或切换项目。", color="orange"
            )
            return
        owner_action = argument.casefold()
        if owner_action in {"on", "off"}:
            enabled = owner_action == "on"
            ctx.service.set_project_owner_enabled(project.id, enabled)
            await _send_card(
                ctx,
                open_id,
                "Project Owner 已启用" if enabled else "Project Owner 已关闭",
                (
                    f"**项目**：{project.name or project.id}\n\n"
                    + (
                        "Owner 只审阅汇报并给出建议。选择执行或直接下达指令后才开始下一步。"
                        if enabled
                        else "后续汇报不再触发 Owner 审阅。"
                    )
                    + "\n\n可随时使用 `"
                    + ("/owner off" if enabled else "/owner on")
                    + "` 修改。"
                ),
                color="green" if enabled else "orange",
            )
            return
        if owner_action not in {"", "status"}:
            await _send_card(
                ctx,
                open_id,
                "Project Owner 命令",
                "可用命令：`/owner`、`/owner on`、`/owner off`。",
                color="orange",
            )
            return
        memories = ctx.service.get_effective_owner_memories(
            open_id, project_id=project.id
        )
        project_policies = ctx.service.get_project_policies(project.id)
        open_commitments = ctx.service.get_open_project_commitments(
            project.id, limit=100
        )
        decisions = ctx.service.get_project_decisions(project.id, limit=100)
        pending_decisions = []
        pending_direction_texts = set()
        for item in decisions:
            pending_text = _compact_owner_text(item.question, limit=500)
            if (
                item.status != "requires_user"
                or item.decision_type not in {"alignment", "governance"}
                or not pending_text
                or pending_text.casefold() in pending_direction_texts
            ):
                continue
            pending_direction_texts.add(pending_text.casefold())
            pending_decisions.append(item)
        recent_history = ctx.service.get_project_history_rounds(
            project.id, limit=3, newest_first=True
        )
        global_memories = [item for item in memories if item.scope == "global"]
        project_memories = [item for item in memories if item.scope == "project"]
        owner_enabled = ctx.service.is_project_owner_enabled(project.id)
        lines = [
            f"**项目**：{project.name or project.id}",
            f"**Owner**：{'已启用（只提建议）' if owner_enabled else '已关闭'}",
            f"**JEV 偏好提示阈值** `{owner_jev.threshold_label(project)}` · `/jev` 查看或调整",
            f"**当前执行**：{_EXECUTION_STATUS_LABELS.get(project.execution_status, project.execution_status)}",
        ]

        project_rule_lines = [
            f"- [{'硬规则' if item.strength == 'hard' else '默认规则'}] {_compact_owner_text(item.content, limit=500)}"
            for item in project_policies
        ]
        project_rule_lines.extend(
            f"- [项目偏好] {_compact_owner_text(item.content, limit=500)}"
            for item in project_memories
        )
        lines.append(
            "**当前项目的用户规则**：\n"
            + (
                "\n".join(project_rule_lines)
                if project_rule_lines
                else "- 暂无单独记录；仍以当前真人指令为最高权威"
            )
        )

        direction_lines = []
        for item in pending_decisions[:10]:
            direction_lines.append(
                f"- [待你决定] {_compact_owner_text(item.question, limit=500)}"
            )
        for item in open_commitments:
            decision_text = _compact_owner_text(
                item.user_override or item.decision or item.question,
                limit=500,
            )
            if item.execution_status == "waiting":
                wait_for = _compact_owner_text(
                    (item.answer_payload or {}).get("wait_for"), limit=500
                )
                if wait_for:
                    decision_text += f"（等待条件：{wait_for}）"
            direction_lines.append(
                f"- [{_DECISION_EXECUTION_LABELS.get(item.execution_status, item.execution_status)}] {decision_text}"
            )
        lines.append(
            "**当前方向与未完成承诺**：\n"
            + ("\n".join(direction_lines) if direction_lines else "- 暂无")
        )

        history_lines = []
        for item in recent_history:
            human_instructions = [
                instruction
                for instruction in (item.user_instructions or [])
                if isinstance(instruction, dict)
                and (
                    str(instruction.get("origin") or item.request_origin).lower()
                    == "user"
                    or str(
                        instruction.get("origin") or item.request_origin
                    ).lower().startswith("human")
                )
            ]
            instruction_texts = []
            reply_summaries = []
            reply_requests = []
            reply_results = []
            for instruction in human_instructions[-3:]:
                instruction_text = _compact_owner_text(
                    instruction.get("text"), limit=240
                )
                if instruction_text:
                    instruction_texts.append(instruction_text)
                reply_to = instruction.get("reply_to")
                if isinstance(reply_to, dict):
                    reply_request = _compact_owner_text(
                        reply_to.get("request"), limit=240
                    )
                    reply_result = _compact_owner_text(
                        reply_to.get("result"), limit=240
                    )
                    if (
                        (not reply_request or not reply_result)
                        and reply_to.get("subject_type") == "root_turn"
                        and reply_to.get("subject_ref")
                    ):
                        replied_round = ctx.service.get_project_history_round(
                            project.id,
                            native_turn_id=str(reply_to["subject_ref"]),
                        )
                        if replied_round is not None:
                            if not reply_request:
                                replied_requests = [
                                    _compact_owner_text(entry.get("text"), limit=240)
                                    for entry in (replied_round.user_instructions or [])[-3:]
                                    if isinstance(entry, dict)
                                ]
                                reply_request = "；".join(
                                    value for value in replied_requests if value
                                )
                            if not reply_result:
                                reply_result = _compact_owner_text(
                                    replied_round.report_content
                                    or replied_round.report_title,
                                    limit=240,
                                )
                    if reply_request and reply_request not in reply_requests:
                        reply_requests.append(reply_request)
                    if reply_result and reply_result not in reply_results:
                        reply_results.append(reply_result)
                    reply_summary = _compact_owner_text(
                        reply_to.get("summary"), limit=240
                    )
                    if (
                        not reply_request
                        and not reply_result
                        and reply_summary
                        and reply_summary not in reply_summaries
                    ):
                        reply_summaries.append(reply_summary)
            result_summary = _compact_owner_text(
                item.report_content or item.report_title,
                limit=240,
            )
            round_lines = [
                f"- 第 {item.sequence} 轮 · {_HISTORY_STATUS_LABELS.get(item.report_status, item.report_status)}"
            ]
            if instruction_texts:
                round_lines.append(f"  - 用户：{'；'.join(instruction_texts)}")
            if reply_requests:
                round_lines.append(f"  - 回应的请求：{'；'.join(reply_requests)}")
            if reply_results:
                round_lines.append(f"  - 回应时结果：{'；'.join(reply_results)}")
            if reply_summaries:
                round_lines.append(f"  - 回应：{'；'.join(reply_summaries)}")
            if result_summary:
                round_lines.append(f"  - 本轮结果：{result_summary}")
            history_lines.append("\n".join(round_lines))
        lines.append(
            "**最近项目记录**：\n"
            + ("\n".join(history_lines) if history_lines else "- 暂无")
        )

        if global_memories:
            lines.append(
                "**跨项目用户偏好**：\n"
                + "\n".join(
                    f"- [{'硬规则' if item.strength == 'hard' else '默认偏好'}] {_compact_owner_text(item.content, limit=500)}"
                    for item in global_memories
                )
            )
        else:
            lines.append("**跨项目用户偏好**：暂无")
        await _send_card(ctx, open_id, "Project Owner", "\n\n".join(lines))
        return

    if command == "/reset":
        if argument:
            await _send_card(ctx, open_id, "重置未执行", "请单独发送 /reset，不带其他内容。", color="orange")
            return
        project = _active_project(ctx, open_id)
        if project is None:
            await _send_card(ctx, open_id, "未找到项目", "请先创建或切换项目。", color="orange")
            return
        try:
            await ctx.orchestrator.reset_root_runtime(project.id)
        except Exception as exc:
            logger.exception("Project reset could not confirm cleanup: %s", project.id)
            await _send_card(ctx, open_id, "重置未确认成功",
                             f"{redact_text(str(exc))}\n\n未删除项目文件或会话；未确认清理前不会启动新的执行。", color="red")
            return
        await _send_card(ctx, open_id, "当前项目执行已重置",
                         "已确认旧执行及所属进程清理完成，旧排队任务已取消。\n\n"
                         "项目文件、工作目录、Agent 选择和会话历史保留；未自动重跑旧任务。"
                         "请发送下一条消息继续。", color="green")
        return

    if command == "/newthread":
        project = _active_project(ctx, open_id)
        if project is None:
            await _send_card(
                ctx, open_id, "无法新建会话", "请先创建或切换项目。", color="orange"
            )
            return
        try:
            await ctx.orchestrator.start_new_root_thread(project.id)
        except RuntimeError as exc:
            await _send_card(ctx, open_id, "暂时无法新建会话", str(exc), color="orange")
            return
        row = _project_session(ctx, project)
        deferred = (row.next_turn_settings or {}).get("new_thread")
        await _send_card(
            ctx, open_id, "新对话已安排" if deferred else "当前项目已清空对话",
            f"**项目**：{project.name or project.id}\n\n"
            f"**工作目录**：`{project.workspace_path}`\n\n"
            + ("当前会话继续执行，下一轮开始新对话。" if deferred else
               f"下一条普通消息会开始新的 {worker_display(row.next_provider)} 对话。")
            + "项目和目录保持不变，新对话不会携带旧对话历史。",
            color="green",
        )
        return

    if command == "/model":
        project = _active_project(ctx, open_id)
        if project is None:
            await _send_card(
                ctx, open_id, "无法切换模型", "请先创建或切换项目。", color="orange"
            )
            return
        if expected_project_id is not None and project.id != expected_project_id:
            await _send_card(ctx, open_id, "模型选项已失效", "当前项目已变化，请重新发送 `/model`。", color="orange")
            return
        provider, _ = _model_state(ctx, project)
        if expected_provider is not None and provider != expected_provider:
            await _send_card(ctx, open_id, "模型选项已失效", "执行助手已变化，请重新发送 `/model`。", color="orange")
            return
        default_model = model_default(provider)
        assistant = short_display(provider)
        if not argument:
            await _show_model_picker(ctx, open_id, project)
            return
        requested = argument.strip()
        if provider == "kimi_code" and requested == KIMI_FLASH_KEY:
            requested = KIMI_FLASH
        if requested.lower() in {"default", "reset"}:
            requested_model = None
            requested_label = default_model or "助手默认配置"
        else:
            requested_model = requested
            requested_label = requested
            if not _is_valid_model_name(requested_model):
                await _send_card(
                    ctx,
                    open_id,
                    "模型名不合法",
                    "模型名只允许字母、数字、点、下划线和连字符（1–64 个字符）。",
                    color="orange",
                )
                return
        try:
            old_model, _new_model = await ctx.orchestrator.set_root_model(
                project.id, requested_model, expected_provider=provider
            )
        except RuntimeError as exc:
            await _send_card(ctx, open_id, "暂时无法切换模型", str(exc), color="orange")
            return
        row = _project_session(ctx, project)
        if _model_pending(row, project):
            await _send_card(
                ctx, open_id, "模型设置已保存，下一轮生效",
                f"本轮继续执行。下一轮使用 {assistant} `{requested_label}` 开启新对话。"
                "项目目录和 Owner 模型不变。",
                color="green",
            )
            return
        if (old_model or default_model) == (requested_model or default_model) or row.active_turn_id:
            await _send_card(
                ctx,
                open_id,
                "模型未变化",
                (
                    f"**项目**：{project.name or project.id}\n\n"
                    f"**模型**：`{requested_label}`（已是当前模型，现有对话保持不变）"
                ),
                color="green",
            )
            return
        await _send_card(
            ctx,
            open_id,
            "模型已切换",
            (
                f"**项目**：{project.name or project.id}\n\n"
                f"**模型**：`{old_model or default_model or '助手默认配置'}` → `{requested_label}`\n\n"
                f"下一条消息会以新模型开启新的 {assistant} 对话（当前旧对话不保留）。"
                "Owner 审阅模型不受影响。"
            ),
            color="green",
        )
        return

    if command == "/bind":
        if argument:
            await _bind_directory(ctx, open_id, argument)
        else:
            await _show_directory_card(ctx, open_id)
        return

    if command == "/unbind":
        await _unbind_directory(ctx, open_id)
        return

    if command in {"/pause", "/resume", "/cancel"}:
        project = (
            ctx.service.get_project(argument)
            if argument
            else _active_project(ctx, open_id)
        )
        chat_id = _chat_id(ctx, open_id)
        if project is not None and not (
            ctx.service.user_can_access_project(open_id, project.id)
            or any(
                item.id == project.id
                for item in ctx.service.list_projects_for_chat(chat_id)
            )
        ):
            project = None
        if project is None:
            await _send_card(ctx, open_id, "未找到项目", "请先创建或切换项目。", color="orange")
            return
        color = "green"
        if command == "/pause":
            await ctx.service.pause_project(project.id, triggered_by=open_id)
            message = "项目已暂停；Codex 会话仍保留，可随时恢复。"
        elif command == "/resume":
            await ctx.service.resume_project(project.id, triggered_by=open_id)
            message = "项目已恢复。"
        else:
            try:
                interrupted, expired_card_ids = await ctx.orchestrator.stop_root_turn(
                    project.id
                )
                message = (
                    "已停止当前执行。项目、目录和 Codex 对话仍保留。"
                    if interrupted
                    else "当前没有正在执行的一轮。项目、目录和 Codex 对话仍保留。"
                )
            except BackgroundTerminalCleanupError as exc:
                logger.warning(
                    "Turn stopped but background terminal cleanup failed for %s",
                    project.id,
                    exc_info=True,
                )
                expired_card_ids = exc.expired_card_ids
                message = "已停止当前轮次。后台终端是否已停止仍未确认。"
                color = "orange"
            except Exception:
                logger.exception("Failed to stop native Codex turn for %s", project.id)
                await _send_card(
                    ctx,
                    open_id,
                    "停止失败",
                    "停止请求未能完成，系统已记录错误；项目和目录未被删除。",
                    color="red",
                )
                return
            for card_id in expired_card_ids:
                await _close_historical_interaction(ctx, card_id)
        await _send_card(
            ctx,
            open_id,
            "项目控制",
            f"**项目**：{project.name or project.id}\n\n{message}",
            color=color,
        )
        return

    await _send_card(
        ctx,
        open_id,
        "未知命令",
        "发送 `/h` 查看快捷命令；普通需求无需命令，直接发送即可。",
        color="orange",
    )


def _project_choices(ctx: FeishuHandlerContext, open_id: str) -> list[dict[str, Any]]:
    chat_id = _chat_id(ctx, open_id)
    projects = ctx.service.list_projects_for_chat(chat_id)
    selected = ctx.service.get_chat_user_selected_project(chat_id, open_id)
    projects = sorted(
        projects,
        key=lambda item: (bool(selected and selected.id == item.id), item.updated_at),
        reverse=True,
    )
    payload = [
        {
            "id": project.id,
            "name": project.name or project.id,
            "workspace_path": project.workspace_path,
            "execution_status": project.execution_status,
            "is_current": bool(selected and selected.id == project.id),
        }
        for project in projects
    ]
    represented = {Path(project.workspace_path).resolve() for project in projects}
    payload.extend(
        repository
        for repository in ProjectService.scan_candidate_repositories(
            get_allowed_bind_roots(), limit=None
        )
        if Path(repository["path"]) not in represented
    )
    return payload


def _matching_project_choices(
    choices: list[dict[str, Any]], query: str
) -> list[dict[str, Any]]:
    lowered = query.casefold()
    exact = [
        item for item in choices
        if "id" in item
        and (item["id"] == query or item["name"].casefold() == lowered)
    ]
    return exact or [
        item for item in choices if item["name"].casefold() == lowered
    ] or [
        item for item in choices
        if item.get("id", "").startswith(query)
        or item["name"].casefold().startswith(lowered)
    ]


async def _show_projects(ctx: FeishuHandlerContext, open_id: str) -> None:
    choices = _project_choices(ctx, open_id)
    projects = [item for item in choices if "id" in item]
    repositories = [item for item in choices if "path" in item]
    if not choices:
        await _send_card(ctx, open_id, "项目", "还没有项目，也没有检测到可打开的 Git 仓库。")
        return
    visible = projects[:_PROJECT_LIST_LIMIT]
    body = "\n".join(
        (
            f"- {'▶ ' if project['is_current'] else ''}"
            f"**{project['name']}** · {project['execution_status']}\n"
            f"  `{project['workspace_path']}`\n"
            f"  `{project['id']}`"
        )
        for project in visible
    )
    if len(projects) > len(visible):
        body += (
            f"\n\n仅显示当前及最近 {len(visible)} 个项目；"
            "发送 `/use 项目名` 或 `/use ID前缀` 可直接切换。"
        )
    if repositories:
        body += "\n\n**可打开的 Git 仓库（当前聊天尚未打开）**\n" + "\n".join(
            f"- **{repository['name']}**\n  `{repository['path']}`"
            for repository in repositories
        )
    body += "\n\n发送 `/use 仓库名` 或 `/use 绝对路径` 打开；同名时会让你选择。"
    await _send_card(ctx, open_id, "项目", body)


async def _show_switch_card(
    ctx: FeishuHandlerContext, open_id: str, *, mode: str = "switch",
    page: int = 0, query: str = "",
) -> None:
    choices = _project_choices(ctx, open_id)
    if query:
        choices = _matching_project_choices(choices, query)
    total_pages = max(1, (len(choices) + _PROJECT_LIST_LIMIT - 1) // _PROJECT_LIST_LIMIT)
    page = min(max(0, page), total_pages - 1)
    start = page * _PROJECT_LIST_LIMIT
    await _send_interactive(
        ctx,
        open_id,
        build_project_list_card(
            choices[start : start + _PROJECT_LIST_LIMIT],
            mode=mode,
            chat_id=ctx.chat_id,
            chat_type=ctx.chat_type,
            page=page,
            total_pages=total_pages,
            query=query,
        ),
    )


async def _switch_project(
    ctx: FeishuHandlerContext,
    open_id: str,
    project_id: str,
    *,
    announce: bool = True,
) -> None:
    chat_id = _chat_id(ctx, open_id)
    query = project_id.strip()
    if query.startswith(("/", "~/")):
        await _bind_directory(ctx, open_id, query, announce=announce, existing_only=True)
        return
    candidates = _matching_project_choices(_project_choices(ctx, open_id), query)
    if len(candidates) != 1:
        if candidates:
            await _show_switch_card(ctx, open_id, query=query)
        else:
            await _send_card(
                ctx,
                open_id,
                "切换失败",
                "没有找到匹配项目或 Git 仓库。发送 `/use` 查看候选，或输入更完整的名称 / Git 仓库绝对路径。",
                color="orange",
            )
        return
    candidate = candidates[0]
    if "path" in candidate:
        await _bind_directory(
            ctx, open_id, candidate["path"], announce=announce, existing_only=True
        )
        return
    project = ctx.service.require_project(candidate["id"])
    ctx.service.bind_project_to_chat(
        project.id,
        chat_id,
        chat_type=ctx.chat_type,
        created_by=open_id,
    )
    ctx.service.set_chat_user_context(chat_id, open_id, project.id)
    if announce:
        await _send_card(
            ctx,
            open_id,
            "已切换项目",
            f"后续消息将进入“{project.name or project.id}”的同一个 Codex 会话。",
            color="green",
        )


async def _show_current(ctx: FeishuHandlerContext, open_id: str) -> None:
    chat_id = _chat_id(ctx, open_id)
    project = ctx.service.get_chat_user_selected_project(chat_id, open_id)
    if project is None:
        await _send_card(
            ctx,
            open_id,
            "当前项目",
            "当前没有打开项目。直接发送需求可创建新项目，或使用 `/open` 打开已有目录。",
            color="orange",
        )
        return
    lines = [
        f"**当前项目**：{project.name or project.id}",
        f"**工作目录**：`{project.workspace_path}`",
        f"**执行状态**：{ {'idle': '空闲', 'running': '执行中', 'owner_reviewing': 'AI 正在判断，你也可以直接选择', 'waiting_user': '等你决定', 'waiting_external': '等待外部结果'}.get(project.execution_status, project.execution_status) }",
    ]
    row = _project_session(ctx, project)
    reset_pending = bool((project.context or {}).get("root_thread_reset_pending")
                         or (row.next_turn_settings or {}).get("new_thread") or _model_pending(row, project))
    if reset_pending:
        lines.append("**对话**：新对话待开始（下一条普通消息创建）")
    profile = (
        {}
        if reset_pending
        else (ctx.service.get_latest_turn_profile(project.id) or {})
    )
    usage = profile.get("token_usage")
    usage = usage if isinstance(usage, dict) else {}
    total_tokens = usage.get("totalTokens")
    if isinstance(total_tokens, int) and total_tokens > 0:
        usage_parts = []
        input_tokens = usage.get("inputTokens")
        cached_tokens = usage.get("cachedInputTokens")
        output_tokens = usage.get("outputTokens")
        if isinstance(input_tokens, int):
            usage_parts.append(f"输入 {input_tokens:,}")
        if isinstance(cached_tokens, int) and cached_tokens > 0:
            usage_parts.append(f"其中缓存 {cached_tokens:,}")
        if isinstance(output_tokens, int):
            usage_parts.append(f"输出 {output_tokens:,}")
        detail = f"（{'；'.join(usage_parts)}）" if usage_parts else ""
        lines.append(
            f"**最近完成的 Root 轮次 Token**：{total_tokens:,}{detail}"
        )
    reported_cost = project.total_cost_usd
    if isinstance(reported_cost, (int, float)) and reported_cost > 0:
        lines.append(f"**外部 Provider 已报告费用**：${reported_cost:.4f}")
    else:
        lines.append("**费用**：当前没有 Provider 返回可核验费用")
    workflow_url = None
    if ctx.chat_type == "p2p" and ctx.service.user_can_access_project(open_id, project.id):
        workflow_url = build_mobile_workflow_url(project.id, ctx.service.settings)
    await _send_card(
        ctx, open_id, "当前项目", "\n\n".join(lines),
        link=("打开协作看板", workflow_url) if workflow_url else None,
    )


async def _show_agent_history(ctx: FeishuHandlerContext, open_id: str, argument: str) -> None:
    from mac_system.core.agent_history import render_agent_history

    if ctx.chat_type != "p2p":
        await _send_card(ctx, open_id, "Coding-Agent", "请在私聊中查询任务历史和回执统计。")
        return
    project = _active_project(ctx, open_id)
    if project is None or not ctx.service.user_can_access_project(open_id, project.id):
        await _send_card(ctx, open_id, "Coding-Agent", "请先创建或切换到有权限的项目。", color="orange")
        return

    match argument.casefold().split():
        case ["history"]:
            page, stats = 1, False
        case ["history", value] if len(value) <= 9 and value.isdecimal() and int(value) > 0:
            page, stats = int(value), False
        case ["stats"]:
            page, stats = 1, True
        case _:
            await _send_card(
                ctx, open_id, "Coding-Agent 查询用法",
                "发送 `/agents history` 查看第一页，`/agents history 2` 查看第二页。"
                "页码须为正整数。\n\n发送 `/agents stats` 查看回执统计。",
                color="orange",
            )
            return
    body = render_agent_history(ctx.service.session, project.id, page=page, stats=stats)
    title = "Coding-Agent 回执统计" if stats else "Coding-Agent 任务历史"
    await _send_card(ctx, open_id, title, body)


async def _show_agents(ctx: FeishuHandlerContext, open_id: str) -> None:
    display_names = {"codex": "Codex CLI", "zcode": "Zcode"}
    status_names = {
        "available": "🟢 可用",
        "disabled": "⚪ 未启用",
        "unavailable": "🔴 不可用",
    }
    rows: list[str] = []
    for provider in ctx.orchestrator.provider_catalog():
        name = str(provider.get("provider") or "unknown")
        status = str(provider.get("status") or "unavailable")
        model = str(provider.get("model") or "").strip()
        metrics = provider.get("metrics")
        metrics = metrics if isinstance(metrics, dict) else {}
        samples = int(metrics.get("sample_count") or 0)
        detail = []
        if samples:
            completed = int(metrics.get("completed_count") or 0)
            average = metrics.get("average_duration_seconds")
            detail.append(f"近期 {completed}/{samples} 次完成")
            if isinstance(average, (int, float)):
                detail.append(f"平均 {average:g} 秒")
        else:
            detail.append("暂无真实运行样本")
        rows.append(
            f"**{display_names.get(name, worker_display(name))}**{f' · {model}' if model else ''} · {status_names.get(status, status)}\n"
            f"{' · '.join(detail)}"
        )
    body = (
        "\n\n".join(rows)
        + "\n\n这里显示外部运行时及默认模型状态。实际可派工的助手以本轮 `list_agents` 返回的名单为准。"
    )
    await _send_card(ctx, open_id, "Coding-Agent", body)


async def _show_directory_card(ctx: FeishuHandlerContext, open_id: str) -> None:
    candidates = ProjectService.scan_candidate_repositories(get_allowed_bind_roots())
    await _send_interactive(
        ctx,
        open_id,
        build_directory_candidate_card(candidates, ctx.chat_id, ctx.chat_type),
    )


async def _bind_directory(
    ctx: FeishuHandlerContext,
    open_id: str,
    directory: str,
    *,
    announce: bool = True,
    existing_only: bool = False,
) -> Project | None:
    try:
        chat_id = _chat_id(ctx, open_id)
        project = ctx.service.get_user_project_for_directory(
            open_id,
            directory,
            chat_id=chat_id,
            existing_only=existing_only,
        )
        resumed = project is not None
        if project is None:
            workspace_name = Path(directory).expanduser().resolve().name or "已有项目"
            project = await ctx.service.create_project(
                name=workspace_name,
                task_type="existing_project",
                description=f"已有目录 {workspace_name}",
                bot_account_id=ctx.bot_account_id,
                creator_open_id=open_id,
                feishu_chat_id=chat_id,
                feishu_chat_type=ctx.chat_type,
                bound_directory=directory,
                initial_context={"orchestration_mode": "root_agent"},
            )
        else:
            ctx.service.bind_project_to_chat(
                project.id,
                chat_id,
                chat_type=ctx.chat_type,
                created_by=open_id,
            )
            ctx.service.set_chat_user_context(chat_id, open_id, project.id)
        # Remove any legacy future-project binding. Project.workspace_path is
        # now the sole source of truth for the current directory.
        ctx.service.unbind_directory_from_chat(chat_id)
    except (ValueError, OSError) as exc:
        await _send_card(ctx, open_id, "打开失败", str(exc), color="red")
        return None
    if announce:
        await _send_card(
            ctx,
            open_id,
            "项目已打开",
            (
                f"**项目**：{project.name or project.id}\n\n"
                f"**工作目录**：`{project.workspace_path}`\n\n"
                f"{'已恢复这个目录原有的项目和对话。' if resumed else '已为这个目录创建项目。'}"
                "后续消息会直接进入这里。"
            ),
            color="green",
        )
    return project


async def _unbind_directory(ctx: FeishuHandlerContext, open_id: str) -> None:
    chat_id = _chat_id(ctx, open_id)
    project = ctx.service.get_chat_user_selected_project(chat_id, open_id)
    legacy_removed = ctx.service.unbind_directory_from_chat(chat_id)
    if project is not None:
        ctx.service.set_chat_user_context(chat_id, open_id, None)
    await _send_card(
        ctx,
        open_id,
        "当前项目",
        (
            f"已关闭“{project.name or project.id}”；项目和文件都没有删除，可通过 `/use` 返回。"
            if project is not None
            else (
                "已清理旧的目录绑定。" if legacy_removed else "当前没有打开项目。"
            )
        ),
        color="green" if project is not None or legacy_removed else "orange",
    )


async def handle_card_action(
    ctx: FeishuHandlerContext, action: ButtonAction
) -> dict[str, Any] | None:
    """Map Feishu cards to project controls or Codex request_user_input."""

    if action.chat_id:
        ctx.chat_id = action.chat_id
        ctx.chat_type = action.chat_type

    if action.action == "menu":
        await _handle_menu_action(ctx, action)
        return None
    if action.action in {"select_lead_model", "list_lead_models"}:
        project = _active_project(ctx, action.open_id)
        if project is not None:
            await ctx.orchestrator.rotate_root_progress_for_timeline_event(project.id)
        ctx.service.session.expire_all()
        project = _active_project(ctx, action.open_id)
        provider, current = _model_state(ctx, project) if project else (None, None)
        if (project is None or action.extras.get("project_id") != project.id
                or action.extras.get("requester") != action.open_id
                or action.extras.get("current_model") != current):
            await _send_card(ctx, action.open_id, "模型选项已失效", "项目或模型已变化，或这不是你的选项卡；请重新发送 `/model`。", color="orange")
            return None
        if action.extras.get("provider", "codex") != provider:
            await _send_card(ctx, action.open_id, "模型选项已失效", "执行助手已变化，请重新发送 `/model`。", color="orange")
            return None
        if action.action == "list_lead_models":
            try:
                page = int(action.extras.get("page", 0))
            except (TypeError, ValueError):
                page = 0
            await _show_model_picker(ctx, action.open_id, project, page)
        else:
            requested = str(action.extras.get("model") or "")
            if not _is_valid_model_name(requested):
                await _send_card(ctx, action.open_id, "模型选项无效", "请重新发送 `/model`。", color="orange")
                return None
            await _handle_command(ctx, TextMessage(open_id=action.open_id,
                                  message_id=action.message_id or "", text=f"/model {requested}",
                                  is_command=True, chat_id=ctx.chat_id, chat_type=ctx.chat_type), f"/model {requested}",
                                  expected_project_id=project.id, expected_provider=provider)
        return None
    if action.action in {
        "select_question_option",
        "answer_question_option",
        "submit_selected_options",
        "answer_all_recommended",
        "submit_inline_free_text",
        "skip_remaining",
    }:
        return await _handle_question_action(ctx, action)
    if action.action in {"work_item_confirm", "work_item_dismiss"}:
        return await _handle_work_item_action(ctx, action)
    if action.action == "select_owner_option":
        decision_id = action.decision_id or action.approval_id
        decision = ctx.service.open_owner_choice(decision_id)
        if (decision is None or not decision.card_message_id
                or action.message_id != decision.card_message_id):
            await _send_card(
                ctx,
                action.open_id,
                "选择已处理",
                "这项选择已提交、已被替代或已失效，本次未提交。",
                color="orange",
            )
            return None
        project = ctx.service.get_project(decision.project_id)
        if (project is None or project.status == "cancelled" or project.bot_account_id != ctx.bot_account_id
                or (project.feishu_chat_id and project.feishu_chat_id != _chat_id(ctx, action.open_id))):
            await _send_card(ctx, action.open_id, "选择不可用", "请在原项目和原会话中提交。")
            return None
        selected = str(action.option_key or "").strip()
        selected_option = next(
            (
                item
                for item in (decision.options or [])
                if isinstance(item, dict)
                and str(item.get("label") or "").strip() == selected
            ),
            None,
        )
        if selected_option is None:
            await _send_card(
                ctx,
                action.open_id,
                "选项已失效",
                "请使用最新卡片中的选项。",
                color="orange",
            )
            return None
        # Legacy cards omitted action on executable options.
        record_only = selected_option.get("action", "execute") != "execute"
        # The recommendation may describe a different option. Keep the
        # selected scope on both the queued request and its public reply target.
        description = str(selected_option.get("description") or "").strip()
        choice_text = f"用户选择：{selected}"
        if description:
            choice_text += f"\n选中项说明：{description}"
        alignment = decision.decision_type == "alignment"
        subject = decision.decision if alignment or len(decision.options) == 1 else decision.question
        reply_summary = f"事项：{subject}\n{choice_text}"
        if alignment:
            reply_summary = (
                f"事项：{decision.question}；Owner 方案：{decision.decision}；"
                f"{choice_text}"
            )
        request = (
            "[用户已在 AI Project Owner 的选择卡中作出明确选择。"
            "把它视为新的用户指令，继续当前项目；不要再次询问同一事项。]\n"
            + (
                f"原请求：{decision.answer_payload.get('source_request')}\n"
                if alignment and decision.answer_payload.get("source_request")
                else ""
            )
            + f"事项：{subject}\n{choice_text}"
        )
        if not record_only:
            RootSessionStore(
                ctx.service.session, default_provider=ctx.service.settings.project_lead_provider,
            ).ensure(project.id)
        updated = ctx.service.claim_owner_choice(
            decision.id, selected, action.open_id, ctx.choice_channel,
            message_id=action.message_id, execution_request=None if record_only else request,
        )
        if updated is None:
            return None
        if not record_only:
            await _deliver_to_root(
                ctx,
                project,
                request,
                actor_open_id=action.open_id,
                visible_request=(
                    str(decision.answer_payload.get("source_request"))
                    if alignment and decision.answer_payload.get("source_request")
                    else f"我选择：{selected}"
                ),
                request_origin="human_aligned" if alignment else "human",
                parent_decision_id=decision.id,
                reply_context={
                    "kind": "decision",
                    "subject_type": "project_decision",
                    "subject_ref": decision.id,
                    "summary": reply_summary,
                },
            )
        if ctx.choice_channel == "feishu":
            ctx.service.set_chat_user_context(
                _chat_id(ctx, action.open_id), action.open_id, project.id
            )
        try:
            if bool((decision.answer_payload or {}).get("embedded_report")):
                # This is still the unresolved event represented by the current
                # result card, so resolving it in place preserves the timeline and
                # avoids turning a user choice into another AI-decision card.
                await _update_project_decision_card(ctx, project, updated, resolved_by=action.open_id)
            else:
                receipt = build_project_decision_card(
                    updated.id,
                    project_name=project.name or project.id,
                    question=updated.question,
                    decision=selected,
                    rationale=updated.rationale,
                    impact=updated.impact,
                    reversible=updated.reversible,
                    status="resolved_by_user",
                    execution_status=updated.execution_status,
                    actor_model=updated.actor_model,
                    actor_usage=updated.actor_usage,
                    actor_duration_seconds=updated.actor_duration_seconds,
                    chat_id=project.feishu_chat_id,
                    chat_type=project.feishu_chat_type,
                    via_wechat=ctx.choice_channel == "wechat",
                )
                receipt_message_id = await _deliver_choice_receipt(
                    ctx, action, project, receipt, subject_id=decision.id, intent="decision",
                    message_id=decision.card_message_id, selected=selected,
                    resulting_state=project.execution_status if record_only else "running",
                )
                if receipt_message_id and receipt_message_id != decision.card_message_id:
                    ctx.service.update_project_decision(
                        updated.id,
                        status="resolved_by_user",
                        card_message_id=receipt_message_id,
                    )
        except Exception:
            # Only the outbox may retry presentation. Never re-submit the choice.
            logger.warning("Owner choice receipt failed for %s", decision_id, exc_info=True)
        return None
    if action.action == "adjust_project_decision":
        decision_id = action.decision_id or action.approval_id
        decision = ctx.service.get_project_decision(decision_id)
        if decision is None or decision.status != "applied":
            await _send_card(
                ctx,
                action.open_id,
                "决定已处理",
                "这项决定已经在调整中或不再可用。",
                color="orange",
            )
            return None
        project = ctx.service.get_project(decision.project_id)
        if project is None:
            await _send_card(ctx, action.open_id, "项目不存在", "无法调整这项决定。")
            return None
        updated = ctx.service.update_project_decision(
            decision.id, status="awaiting_adjustment"
        )
        ctx.service.set_chat_user_context(
            _chat_id(ctx, action.open_id), action.open_id, project.id
        )
        ctx.service.upsert_pending_intent(
            action.open_id,
            decision.id,
            "awaiting_decision_adjustment",
            chat_id=_chat_id(ctx, action.open_id),
            chat_type=ctx.chat_type,
        )
        prompt = build_content_card(
            "请说明怎么调整",
            f"原决定：{updated.decision}\n\n请直接回复你的调整要求。",
            color="orange",
        )
        prompt_message_id = await deliver_card(
            ctx.service,
            ctx.bridge,
            dedupe_key=f"decision-adjustment-prompt:{decision.id}",
            recipient_id=project.feishu_chat_id or action.open_id,
            recipient_type=("chat_id" if project.feishu_chat_id else "open_id"),
            intent_type="question",
            card=prompt,
            project_id=project.id,
            projection_key=f"decision:{decision.id}:adjustment-prompt",
            subject_type="project_decision_adjustment_prompt",
            subject_id=decision.id,
            lifecycle_status="waiting_user",
            resulting_state=project.execution_status,
        )
        if prompt_message_id:
            ctx.service.update_project_decision(
                updated.id,
                status="awaiting_adjustment",
                card_message_id=prompt_message_id,
            )
        return None
    if action.action == "toggle_project_decision_details":
        decision_id = action.decision_id or action.approval_id
        decision = ctx.service.get_project_decision(decision_id)
        if decision is None:
            await _send_card(
                ctx,
                action.open_id,
                "决定不存在",
                "这项决定已经不可用。",
                color="orange",
            )
            return None
        project = ctx.service.get_project(decision.project_id)
        if project is None:
            await _send_card(ctx, action.open_id, "项目不存在", "无法查看这项决定。")
            return None
        raw_expanded = (action.extras or {}).get("expanded")
        expanded = raw_expanded is True or str(raw_expanded).lower() == "true"
        await _update_project_decision_card(
            ctx,
            project,
            decision,
            details_expanded=expanded,
            view_action_key=generate_id("decision-details"),
        )
        return None
    await _send_card(
        ctx,
        action.open_id,
        "操作已失效",
        "这张卡片当前不可操作，请回到项目继续发送消息。",
        color="orange",
    )
    return None


async def _handle_work_item_action(
    ctx: FeishuHandlerContext, action: ButtonAction
) -> dict[str, Any] | None:
    """Confirm or dismiss a demand-discovery work proposal card."""

    item_id = str(action.extras.get("item_id") or "").strip()
    project_id = str(action.extras.get("project_id") or "").strip()
    if not item_id or not project_id:
        await _send_card(
            ctx, action.open_id, "操作已失效", "卡片参数缺失，请使用最新卡片。",
            color="orange",
        )
        return None
    project = ctx.service.get_project(project_id)
    if project is None:
        await _send_card(
            ctx, action.open_id, "项目不存在", "无法处理这项操作。", color="orange"
        )
        return None
    if action.action == "work_item_dismiss":
        item = dismiss_item(ctx.service.session, item_id)
        if item is None:
            await _send_card(
                ctx, action.open_id, "已处理",
                "这项提案已不在开放状态，无需重复操作。", color="orange",
            )
        else:
            await _send_card(
                ctx, action.open_id, "已忽略",
                f"提案「{item.title}」已忽略，不再安排委派。", color="grey",
            )
        return None
    confirmed = confirm_item(ctx.service.session, item_id)
    if confirmed is None:
        await _send_card(
            ctx, action.open_id, "已处理",
            "这项提案已被确认或已关闭，无需重复操作。", color="orange",
        )
        return None
    claim_token = generate_id("claim")
    claimed = claim_item(ctx.service.session, item_id, claim_token, executor="root")
    if claimed is None:
        await _send_card(
            ctx, action.open_id, "已处理",
            "提案已被其他执行体领取，无需重复操作。", color="orange",
        )
        return None
    instruction = build_delegation_instruction(claimed, claim_token)
    ctx.orchestrator.schedule_root_agent(
        project_id,
        instruction,
        actor_open_id=action.open_id,
        visible_request=f"[需求委派] {claimed.title}",
        request_origin="owner_audit",
    )
    ctx.service.set_chat_user_context(
        _chat_id(ctx, action.open_id), action.open_id, project.id
    )
    await _send_card(
        ctx, action.open_id, "已确认派发",
        f"提案「{claimed.title}」已进入委派队列，执行体将在回合中选用，"
        "结果回到项目时间线。",
        color="green",
    )
    return None


async def _handle_menu_action(
    ctx: FeishuHandlerContext, action: ButtonAction
) -> None:
    option = action.option_key or "show_menu"
    if option == "show_menu":
        chat_id = _chat_id(ctx, action.open_id)
        pending = ctx.service.get_pending_intent(action.open_id, chat_id)
        if pending is not None:
            ctx.service.delete_pending_intent(action.open_id, chat_id)
        await _resolve_menu_card(ctx, action, "已返回", "已取消上一项输入。")
        await _send_interactive(
            ctx,
            action.open_id,
            build_main_menu_card(ctx.chat_id, ctx.chat_type),
        )
    elif option == "create_prompt":
        await _resolve_menu_card(ctx, action, "已选择", "创建一个新项目。")
        ctx.service.upsert_pending_intent(
            action.open_id,
            None,
            "awaiting_description",
            chat_id=_chat_id(ctx, action.open_id),
            chat_type=ctx.chat_type,
        )
        await _send_interactive(
            ctx,
            action.open_id,
            build_create_prompt_card(ctx.chat_id, ctx.chat_type),
        )
    elif option == "open_directory":
        await _resolve_menu_card(ctx, action, "已选择", "打开已有 Git 项目。")
        await _show_directory_card(ctx, action.open_id)
    elif option == "list_projects_status":
        await _resolve_menu_card(ctx, action, "已选择", "查看项目状态。")
        await _show_switch_card(ctx, action.open_id, mode="status")
    elif option in {"list_projects_switch", "list_projects_bind"}:
        await _resolve_menu_card(ctx, action, "已选择", "切换当前项目。")
        await _show_switch_card(ctx, action.open_id, mode="switch")
    elif option.startswith("project_list_page:"):
        try:
            _, mode, page, query = option.split(":", 3)
            page = int(page)
            if mode not in {"switch", "status"} or page < 0:
                raise ValueError("invalid project list page")
        except ValueError:
            await _send_card(ctx, action.open_id, "无效选项", "请重新发送 `/use`。")
            return
        await _resolve_menu_card(ctx, action, "已翻页", "查看其他项目和 Git 仓库。")
        await _show_switch_card(ctx, action.open_id, mode=mode, page=page, query=query)
    elif option == "show_agents":
        await _resolve_menu_card(ctx, action, "已选择", "查看 Coding-Agent。")
        await _show_agents(ctx, action.open_id)
    elif option.startswith("switch:") or option.startswith("bind:"):
        project_id = option.split(":", 1)[1]
        await _switch_project(ctx, action.open_id, project_id, announce=False)
        project = ctx.service.get_chat_user_selected_project(
            _chat_id(ctx, action.open_id), action.open_id
        )
        if project is not None and project.id == project_id:
            await _resolve_menu_card(
                ctx,
                action,
                "项目已切换",
                (
                    f"**当前项目**：{project.name or project.id}\n\n"
                    f"**工作目录**：`{project.workspace_path}`"
                ),
            )
    elif option.startswith("status:"):
        project = ctx.service.get_project(option.split(":", 1)[1])
        if project is None:
            await _send_card(ctx, action.open_id, "项目不存在", "无法读取项目状态。")
        else:
            card = build_status_card(
                f"[{project.name or project.id}] 项目状态",
                project.id,
                project.execution_status,
                [],
                action_needed=project.waiting_reason,
                workspace=project.workspace_path,
            )
            if action.message_id:
                receive_id, receive_id_type = _recipient(ctx, action.open_id)
                await deliver_card(
                    ctx.service,
                    ctx.bridge,
                    dedupe_key=generate_id("feishu-status-resolution"),
                    recipient_id=receive_id,
                    recipient_type=receive_id_type,
                    intent_type="interaction",
                    card=card,
                    project_id=project.id,
                    update_message_id=action.message_id,
                    projection_key=f"menu:{action.message_id}",
                    subject_type="project_status",
                    subject_id=project.id,
                    lifecycle_status="resolved",
                    selected_action=action.option_key,
                    resolved_by=action.open_id,
                    resulting_state=project.execution_status,
                )
            else:
                await _send_interactive(ctx, action.open_id, card)
    elif option.startswith("bind_dir_select:"):
        project = await _bind_directory(
            ctx,
            action.open_id,
            option.split(":", 1)[1],
            announce=False,
            existing_only=True,
        )
        if project is not None:
            await _resolve_menu_card(
                ctx,
                action,
                "项目已打开",
                (
                    f"**当前项目**：{project.name or project.id}\n\n"
                    f"**工作目录**：`{project.workspace_path}`"
                ),
            )
    elif option == "bind_dir_manual":
        await _resolve_menu_card(ctx, action, "等待输入", "请回复要打开的绝对路径。")
        ctx.service.upsert_pending_intent(
            action.open_id,
            None,
            "awaiting_bind_dir",
            chat_id=_chat_id(ctx, action.open_id),
            chat_type=ctx.chat_type,
        )
        await _send_card(
            ctx,
            action.open_id,
            "输入目录",
            "请直接回复要打开的 Git 仓库绝对路径。",
        )
    elif option == "bind_dir_cancel":
        chat_id = _chat_id(ctx, action.open_id)
        pending = ctx.service.get_pending_intent(action.open_id, chat_id)
        if pending is not None:
            ctx.service.delete_pending_intent(action.open_id, chat_id)
        await _resolve_menu_card(ctx, action, "已取消", "没有切换当前项目。")
        if not action.message_id:
            await _send_card(ctx, action.open_id, "已取消", "没有切换当前项目。")


def _question_payload(
    questions: list[Any],
) -> list[dict[str, Any]]:
    return [question.model_dump() for question in questions]


def _find_question_interaction(
    service: ProjectService, action: ButtonAction,
) -> tuple[QuestionInteraction | None, Approval | None]:
    interaction_id = str((action.extras or {}).get("interaction_id") or action.approval_id)
    interaction = service.get_question_interaction(interaction_id)
    approval = None
    if interaction is None:
        # Compatibility for cards created before QuestionInteraction became
        # the lifecycle source of truth.
        approval = service.session.get(Approval, action.approval_id)
        if approval is not None:
            interaction_id = str(
                (approval.payload or {}).get("question_interaction_id") or ""
            )
            interaction = service.get_question_interaction(interaction_id)
    return interaction, approval


def _question_chat_matches(
    service: ProjectService, interaction: QuestionInteraction, project: Project, chat_id: str,
) -> bool:
    return (
        project.status != "cancelled"
        and project.bot_account_id == service.bot_account_id
        and project.feishu_chat_id == chat_id
        and RootSessionStore(service.session).matches_async_card_thread(project.id, interaction.batch_key)
    )


def _question_selection_card_matches(
    service: ProjectService, interaction: QuestionInteraction, action: ButtonAction, chat_id: str,
) -> bool:
    if not action.message_id:
        return False
    if interaction.card_message_id is not None:
        return interaction.card_message_id == action.message_id

    # Delivery can commit before Root copies the provider ID to the interaction.
    projection_key = f"question:{interaction.id}"
    projection = service.get_card_projection(projection_key)
    if (
        projection is None
        or projection.project_id != interaction.project_id
        or projection.card_kind != "question"
        or projection.subject_type != "question_interaction"
        or projection.subject_id != interaction.id
        or projection.lifecycle_status != "pending"
        or projection.provider_message_id != action.message_id
    ):
        return False
    payload = NotificationOutbox.payload
    sent = service.session.exec(
        select(NotificationOutbox.id).where(
            NotificationOutbox.bot_account_id == service.bot_account_id,
            NotificationOutbox.project_id == interaction.project_id,
            NotificationOutbox.recipient_id == chat_id,
            NotificationOutbox.recipient_type == "chat_id",
            NotificationOutbox.channel == "feishu",
            NotificationOutbox.intent_type == "question",
            NotificationOutbox.provider_message_id == action.message_id,
            NotificationOutbox.status == "sent",
            payload["projection_key"].as_string() == projection_key,
            payload["subject_type"].as_string() == "question_interaction",
            payload["subject_id"].as_string() == interaction.id,
        ).limit(1)
    ).first()
    return sent is not None


def _select_question_option(
    service: ProjectService, action: ButtonAction, interaction: QuestionInteraction,
    project: Project, *, replay: bool = False, commit: bool = True,
) -> dict[str, Any]:
    questions = _question_payload(service.get_questions_for_interaction(interaction.id))
    selected = dict(interaction.selected_options or {})
    target_id = str((action.extras or {}).get("question_id") or "")
    if not replay and target_id and action.option_key:
        selected[target_id] = action.option_key
        service.set_question_selections(interaction.id, selected, commit=commit)
    return build_question_batch_card(
        interaction.id,
        interaction.id,
        questions,
        interaction.agent,
        interaction.stage or "conversation",
        executor_label=interaction.executor_label or "原助手及模型未记录",
        state=action.state or "ROOT_AGENT_WAITING_USER",
        project_name=project.name or project.id,
        chat_id=project.feishu_chat_id,
        chat_type=project.feishu_chat_type,
        selected_options=selected,
    )


def handle_question_selection_callback(
    service: ProjectService, action: ButtonAction, receipt_id: str, event_id: str | None,
    claim_id: str | None,
) -> dict[str, Any] | None:
    """Return Feishu's synchronous response after persisting the choice."""
    session, account_id = service.session, service.bot_account_id
    chat_id = action.chat_id or action.open_id
    if claim_id is not None:
        # The UPDATE takes the writer lock before reading the interaction.
        # Processing is never visible without the corresponding choice and
        # completed receipt. A rollback leaves the claim safe to retry.
        if not begin_callback(session, account_id, receipt_id, claim_id, commit=False):
            raise RuntimeError("Feishu question selection claim is unavailable")
        service.register_user_identity(
            action.open_id, user_id=action.user_id, union_id=action.union_id, commit=False,
        )
        if action.created_at:
            service.update_last_event_at(chat_id, action.open_id, action.created_at, commit=False)
            if chat_id != action.open_id:
                service.update_last_event_at(
                    action.open_id, action.open_id, action.created_at, commit=False,
                )

    response = None
    interaction, _ = _find_question_interaction(service, action)
    if interaction is not None and interaction.status == "pending":
        project = service.get_project(interaction.project_id)
        if (
            project is not None
            and project.bot_account_id == account_id
            and project.feishu_chat_id == chat_id
            and project.status != "cancelled"
            and (
                interaction.stage != ASYNC_USER_INPUT_STAGE
                or _question_chat_matches(service, interaction, project, chat_id)
            )
            and _question_selection_card_matches(service, interaction, action, chat_id)
        ):
            card = _select_question_option(
                service, action, interaction, project, replay=claim_id is None, commit=False,
            )
            response = {"card": {"type": "raw", "data": card}}

    if claim_id is not None:
        record_callback_processed(service, action, event_id or receipt_id, commit=False)
        complete_callback(session, account_id, receipt_id, claim_id)
        if response is None:
            response = {"toast": {"type": "warning", "content": "这张卡片已经提交或失效。"}}
    return response


async def _handle_question_action(
    ctx: FeishuHandlerContext, action: ButtonAction
) -> dict[str, Any] | None:
    interaction, approval = _find_question_interaction(ctx.service, action)
    projection = ctx.service.get_card_projection(f"question:{interaction.id}") if interaction else None
    if (interaction is None or interaction.status != "pending"
            or (interaction.card_message_id and action.message_id != interaction.card_message_id)
            or (projection and not interaction.card_message_id and projection.provider_message_id
                and projection.provider_message_id != action.message_id)
            or (projection and projection.provider_message_id == action.message_id
                and projection.lifecycle_status in ("recalled", "closed_unrecalled", "expired"))):
        await _send_card(
            ctx,
            action.open_id,
            "问题已处理",
            "这张卡片已经提交或失效。",
            color="orange",
        )
        return None
    project = ctx.service.get_project(interaction.project_id)
    if project is None:
        return None
    is_async_question = interaction.stage == ASYNC_USER_INPUT_STAGE
    if is_async_question and not _question_chat_matches(
        ctx.service, interaction, project, _chat_id(ctx, action.open_id),
    ):
        await _send_card(
            ctx, action.open_id, "确认卡已失效",
            "这张卡片只能在原项目和原 Codex 会话使用。", color="orange",
        )
        return None
    if action.action == "select_question_option":
        return _select_question_option(ctx.service, action, interaction, project)

    questions = ctx.service.get_questions_for_interaction(interaction.id)
    # Keep the exact card projection across ORM expiration on commit.
    question_payload = _question_payload(questions)
    pending = [question for question in questions if question.status == "pending"]
    selected = dict(interaction.selected_options or {})
    target_id = str((action.extras or {}).get("question_id") or "")

    if action.action == "answer_question_option" and target_id and action.option_key:
        selected[target_id] = action.option_key
    elif action.action == "submit_inline_free_text":
        input_name = str((action.extras or {}).get("input_name") or "").strip()
        value = str(
            (action.extras or {}).get(input_name)
            or (action.extras or {}).get("inline_free_text_value")
            or ""
        ).strip()
        if target_id and value:
            selected[target_id] = value
    elif action.action == "answer_all_recommended":
        for question in pending:
            if question.recommended_option:
                selected[question.question_id] = question.recommended_option

    proposed: list[tuple[Any, str | None, str | None, bool]] = []
    submitted: dict[str, str] = {}
    for question in pending:
        value = selected.get(question.question_id)
        if action.action == "skip_remaining" and question.kind not in {"blocking", "decision"}:
            proposed.append((question, None, None, True))
            continue
        if value is None:
            continue
        label = value
        for option in question.options or []:
            if str(option.get("key")) == str(value):
                label = str(option.get("label") or value)
                break
        proposed.append((question, value, label, False))
        submitted[question.question_id] = value

    proposed_ids = {question.id for question, *_rest in proposed}
    required_pending = {
        question.id
        for question in pending
        if question.kind in {"blocking", "decision"}
    }
    if not required_pending.issubset(proposed_ids):
        ctx.service.set_question_selections(interaction.id, selected)
        await _send_card(
            ctx,
            action.open_id,
            "还需要你的选择",
            "请完成卡片中的必答问题后再提交。",
            color="orange",
        )
        return None

    claim_source = f"user:{action.open_id}"
    if not ctx.service.claim_question_interaction(
        interaction.id, resolution_source=claim_source
    ):
        await _send_card(
            ctx,
            action.open_id,
            "问题已处理",
            "这张卡片已经由你或 AI Project Owner 提交。",
            color="orange",
        )
        return None

    try:
        for question, value, label, skipped in proposed:
            await ctx.service.submit_question_answer(
                question.id,
                value,
                label,
                skipped,
                action.open_id,
                commit=False,
                choice_channel=ctx.choice_channel,
            )
        if approval is None and interaction.approval_id:
            approval = ctx.service.session.get(Approval, interaction.approval_id)
        if approval is not None and approval.status == "pending":
            await ctx.service.respond_approval(
                approval.id, "answer", action.open_id, commit=False
            )
        if not ctx.service.complete_question_interaction_claim(
            interaction.id,
            claimed_by=claim_source,
            resolution_source="user",
            commit=False,
        ):
            raise RuntimeError("Question interaction reservation was lost")
        if ctx.choice_channel == "wechat" and not interaction.card_message_id:
            # An outbox retry only updates the projection. Keep the verified
            # original message with the answer even if the first PATCH fails.
            interaction.card_message_id = action.message_id
        ctx.service.session.commit()
    except Exception:
        ctx.service.session.rollback()
        ctx.service.release_question_interaction(
            interaction.id, resolution_source=claim_source
        )
        raise

    owner_assessment = None
    if interaction.request_item_id and not is_async_question:
        owner_assessment = ctx.service.get_project_decision_by_request_item_id(
            project.id, f"assessment:{interaction.request_item_id}"
        )
    # The Owner assessment is a separate card for request_user_input and is
    # merged into the native card for approvals.  Link it by the native item
    # id, not by message id, so both projections close with the same answer.
    if owner_assessment is not None and owner_assessment.status == "requires_user":
        owner_assessment = ctx.service.update_project_decision(
            owner_assessment.id,
            status="resolved_by_user",
            user_override="；".join(submitted.values()),
            user_choice_actor=action.open_id,
        )
        if owner_assessment.card_message_id != interaction.card_message_id:
            await _close_historical_interaction(
                ctx, owner_assessment.card_message_id
            )

    receipt_answers: dict[str, str] = {}
    answer_lines: list[str] = []
    for question in questions:
        answer = ctx.service.get_question_answer(question.id)
        if answer is not None and not answer.skipped and answer.answer:
            receipt_answers[question.question_id] = str(
                (answer.answer_label or answer.answer) if ctx.choice_channel == "wechat" else answer.answer
            )
            if is_async_question:
                answer_lines.append(
                    f"{question.question}\n答复：{answer.answer_label or answer.answer}"
                )
    receipt_note = None
    if is_async_question:
        try:
            await ctx.orchestrator.rotate_root_progress_for_timeline_event(project.id)
        except Exception:
            logger.warning("Could not freeze progress before async question answer", exc_info=True)
        delivered = await _deliver_to_root(
            ctx,
            project,
            "我对你刚才提问的答复：\n\n" + "\n\n".join(answer_lines),
            actor_open_id=action.open_id,
            visible_request="\n".join(receipt_answers.values()),
            expected_thread_id=interaction.batch_key,
        )
        receipt_note = {
            "steered": "答案已提交给原会话",
            "queued": "答案已记录，等待原会话接收",
        }.get(delivered, "答案已记录，发送未成功")
    receipt = build_question_batch_card(
        interaction.id,
        interaction.id,
        question_payload,
        interaction.agent,
        interaction.stage or "conversation",
        executor_label=interaction.executor_label or "原助手及模型未记录",
        state=action.state or "ROOT_AGENT_WAITING_USER",
        project_name=project.name or project.id,
        chat_id=project.feishu_chat_id,
        chat_type=project.feishu_chat_type,
        submitted_answers=receipt_answers,
        resolution_note=receipt_note,
        via_wechat=ctx.choice_channel == "wechat",
    )
    if action.message_id:
        receipt_message_id = await _deliver_choice_receipt(
            ctx, action, project, receipt, subject_id=interaction.id, intent="question",
            message_id=action.message_id,
            selected=receipt_answers.get(target_id) if ctx.choice_channel == "wechat" else None,
            resulting_state=None if is_async_question else "running",
        )
        if receipt_message_id and receipt_message_id != interaction.card_message_id:
            interaction.card_message_id = receipt_message_id
            ctx.service.session.add(interaction)
            ctx.service.session.commit()

    if is_async_question:
        return receipt if not action.message_id else None

    from mac_system.core.root_agent import resolve_root_user_input

    if not resolve_root_user_input(ctx.service, interaction.id):
        answers = []
        for question in questions:
            answer = ctx.service.get_question_answer(question.id)
            if answer is not None:
                answers.append(
                    {
                        "question_id": question.question_id,
                        "answer": answer.answer_label or answer.answer,
                        "skipped": answer.skipped,
                    }
                )
        ctx.orchestrator.schedule_root_agent(
            project.id,
            "用户回答了上一轮问题：\n" + json.dumps(answers, ensure_ascii=False),
        )
    if ctx.choice_channel == "wechat":
        return None
    await _send_card(
        ctx,
        action.open_id,
        "已提交",
        "答案已提交，正在继续处理本轮任务。",
        color="green",
    )
    return receipt if not action.message_id else None
