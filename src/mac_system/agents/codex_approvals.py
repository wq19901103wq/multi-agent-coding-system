"""Translate Codex app-server interaction requests at the transport boundary."""
from __future__ import annotations

import json
import re
from typing import Any, Callable
from uuid import uuid4

from mac_system.agents.approval_adapter import (
    ApprovalRequest, UserInputRequest, command_labels, command_questions,
    one_time_choice, operation_resolution,
)
from mac_system.utils.redaction import redact_secrets, redact_text


MCP_ELICITATION = "mcpServer/elicitation/request"


def _mcp_tool_approval(params: dict[str, Any]) -> bool:
    metadata = params.get("_meta")
    schema = params.get("requestedSchema")
    return (
        params.get("mode") == "form"
        and isinstance(metadata, dict)
        and metadata.get("codex_approval_kind") == "mcp_tool_call"
        and metadata.get("codex_requires_user_input", False) is False
        and isinstance(schema, dict)
        and schema.get("type") == "object"
        and schema.get("properties") == {}
        and schema.get("required") in (None, [])
        and all(isinstance(v, str) and v.strip() for v in (
            params.get("serverName"), metadata.get("tool_name"), params.get("message"),
        ))
    )


def _computer_action(params: dict[str, Any]) -> bool:
    if not _mcp_tool_approval(params):
        return False
    meta = params["_meta"]
    # A trusted JS call can still ask for data, a sensitive confirmation,
    # or an unrelated action. Never infer a grant for those from the parent.
    return (
        params.get("serverName") == "cua_repl" and params.get("environmentId") == "local"
        and meta.get("connector_id") == "computer-use"
        and meta.get("codex_request_type", "approval_request") == "approval_request"
        and all(meta.get(key, False) is False for key in (
            "codex_sensitive_action", "codex_strict_auto_review",
        ))
        and set(params["requestedSchema"]) <= {"type", "properties", "required"}
    )


def _offers_app_session(params: dict[str, Any]) -> bool:
    if not _computer_action(params):
        return False
    meta = params["_meta"]
    target = meta.get("tool_params")
    persist = meta.get("persist")
    # Codex accepts either a single mode or an array of offered modes.
    return (
        isinstance(target, dict) and set(target) == {"app"}
        and isinstance(target["app"], str) and bool(target["app"].strip())
        and (persist == "session" or isinstance(persist, list) and "session" in persist)
    )


def _manual_mcp_request(params: dict[str, Any]):
    # Never forward field values, verification challenges or sign-in URLs to chat.
    label = "链接授权" if params.get("mode") == "url" else "表单或身份验证"
    choices = {"拒绝本次": "decline", "取消本次请求": "cancel"}
    question = {
        "question_id": "approval_decision", "decision_key": "approval_decision",
        "kind": "blocking", "question": f"MCP 服务请求{label}，请在原服务中处理。",
        "reason": f"服务：{redact_text(str(params.get('serverName') or '未报告'))}。MAC 不代填数据或打开授权链接。",
        "options": [{"key": name, "label": name, "description": name} for name in choices],
        "allow_free_text": False, "sensitivity": "internal",
    }

    def respond(selected):
        action = choices.get(selected.get("approval_decision"))
        if not action:
            raise ValueError("MCP input requires an explicit decline or cancellation")
        return {"action": action, "content": None, "_meta": None}

    return [question], respond


def _turn_choice(responses):
    return "允许本轮" if responses["允许本轮"]["permissions"] else "拒绝"


def codex_request(
    method: str, params: dict[str, Any], *, mcp_origin: Callable[[], bool] | None = None,
) -> UserInputRequest | ApprovalRequest:
    item_id = str(params.get("itemId") or "").strip()
    if method == "item/tool/requestUserInput":
        return UserInputRequest(item_id, params.get("questions") or [],
                                params.get("autoResolutionMs"), "codex_auto_resolution")

    scope = None
    automatic = one_time_choice
    if method == MCP_ELICITATION:
        # MCP elicitations have no item ID. An answer belongs to one live RPC.
        item_id = callback = f"mcp-elicitation:{uuid4().hex}"

        def automatic(responses):
            return next((k for k, v in responses.items() if matches_grant(v)), None)
    else:
        callback = str(params.get("approvalId") or item_id).strip()
        if method == "item/fileChange/requestApproval":
            scope = (params.get("threadId"), params.get("turnId"), item_id)
        elif method == "item/permissions/requestApproval":
            automatic = _turn_choice
        elif method != "item/commandExecution/requestApproval":
            raise RuntimeError(f"Unsupported Codex server request: {method}")

    def describe(provider, changes):
        if not item_id or not callback:
            raise RuntimeError("Native approval request is incomplete")
        if method == MCP_ELICITATION and not _mcp_tool_approval(params):
            return _manual_mcp_request(params)
        return _native_approval_spec(
            method, {**params, "provider": provider}, file_changes=changes,
            mcp_origin=mcp_origin if params.get("provider", "Codex") == "Codex" else None,
        )

    def authorization(service, project_id):
        if method != MCP_ELICITATION:
            return service.get_native_approval_authorization(project_id, method, params)
        if (mcp_origin is None or not mcp_origin()
                or params.get("provider", "Codex") != "Codex" or not _computer_action(params)
                or params["_meta"].get("riskLevel") != "low"):
            return None
        if not service.is_current_operation(
            project_id, "codex", params.get("threadId"), params.get("turnId"),
        ):
            return None
        return service.get_operation_approval_authorization(project_id, low_risk_computer=True)

    def matches_grant(response):
        if method == MCP_ELICITATION:
            # Project grants only authorize one call, even when the user can choose a session.
            return response == {"action": "accept", "content": {}, "_meta": None}
        if method == "item/permissions/requestApproval":
            return response == {"permissions": params["permissions"], "scope": "turn"}
        return response == {"decision": "accept"}

    # The host adds a unique suffix for each live approval.
    key = f"native-approval:{method}:{callback}" if item_id and callback else ""
    return ApprovalRequest(key, params.get("turnId"), describe, _native_approval_resolution,
                           automatic, scope, authorization=authorization,
                           matches_grant=matches_grant,
                           owner_eligible=params.get("kind") != "humanCommand")


def _native_approval_spec(
    method: str,
    params: dict[str, Any],
    *,
    file_changes: list[dict[str, Any]] | None = None,
    mcp_origin: Callable[[], bool] | None = None,
) -> tuple[list[dict[str, Any]], Callable[[dict[str, str]], dict[str, Any]]]:
    """Map Codex v2 approval requests to one mobile choice and response.

    The method names and response shapes match Codex app-server 0.144.1.
    A matching local grant or the user chooses from Codex's native decisions.
    """

    provider_name = str(params.get("provider") or "Codex")
    question_id = "approval_decision"
    if method == MCP_ELICITATION:
        if not _mcp_tool_approval(params):
            raise RuntimeError("Unsupported MCP elicitation: expected an empty tool-approval form")
        metadata = params["_meta"]
        server = params["serverName"].strip()
        tool = metadata["tool_name"].strip()
        message = params["message"].strip()
        details = [f"MCP 服务：{server}", f"工具：{tool}"]
        if metadata.get("tool_description"):
            details.append(str(metadata["tool_description"]))
        if "tool_params" in metadata:
            def visible_arguments(value: Any) -> Any:
                if isinstance(value, dict):
                    return {
                        key: "[REDACTED]" if re.search(
                            r"(?i)api.?key|secret|token|password|passwd|authorization|cookie",
                            str(key),
                        ) else visible_arguments(item)
                        for key, item in value.items()
                    }
                if isinstance(value, list):
                    return [visible_arguments(item) for item in value]
                return redact_secrets(value)

            details.append("参数：" + json.dumps(
                visible_arguments(metadata["tool_params"]), ensure_ascii=False,
            ))
        labels = {"允许本次": ("accept", "只批准这一次工具调用，不保存长期或会话授权")}
        if (provider_name == "Codex" and mcp_origin is not None
                and _offers_app_session(params) and mcp_origin()):
            if metadata.get("riskLevel") == "high":
                details.append("插件将访问此应用标为高风险。")
            labels["本会话允许"] = (
                "accept", "允许当前原生会话继续使用此应用，可能包括读取、按键和粘贴。会话结束后失效。",
            )
        labels.update({
            "拒绝本次": ("decline", "拒绝这一次工具调用"),
            "取消本次请求": ("cancel", "取消此审批请求，由 Codex 处理后续"),
        })
        questions = [{
            "question_id": question_id,
            "decision_key": question_id,
            "kind": "blocking",
            "question": redact_text(message),
            "reason": redact_text("\n".join(details)),
            "options": [
                {"key": label, "label": label, "description": description}
                for label, (_, description) in labels.items()
            ],
            "allow_free_text": False,
            "sensitivity": "internal",
        }]

        def build(selected: dict[str, str]) -> dict[str, Any]:
            choice = selected.get(question_id, "")
            if choice not in labels:
                raise ValueError("MCP approval response did not match a native option")
            action = labels[choice][0]
            meta = {"persist": "session"} if choice == "本会话允许" else None
            return {"action": action, "content": {} if action == "accept" else None, "_meta": meta}

        return questions, build

    if method == "item/commandExecution/requestApproval":
        command = redact_text(str(params.get("command") or "未提供命令"))
        cwd = str(params.get("cwd") or "")
        reason = str(params.get("reason") or f"{provider_name} 请求在当前沙箱外执行此命令")
        details = [reason, f"目录：{cwd}" if cwd else ""]
        for key, label in (
            ("additionalPermissions", "额外权限"),
            ("networkApprovalContext", "网络访问范围"),
        ):
            if isinstance(params.get(key), dict):
                details.append(
                    f"{label}：{json.dumps(params[key], ensure_ascii=False)}"
                )
        raw_available = params.get("availableDecisions")
        exact_decisions = (
            list(raw_available) if isinstance(raw_available, list) else None
        )
        if exact_decisions is None:
            # Older app-server versions omit availableDecisions. Preserve the
            # documented string decisions and add any explicit policy hints.
            exact_decisions = [
                "accept",
                "acceptForSession",
                "decline",
                "cancel",
            ]
            proposed_execpolicy = params.get("proposedExecpolicyAmendment")
            if isinstance(proposed_execpolicy, list) and proposed_execpolicy:
                exact_decisions.insert(
                    2,
                    {
                        "acceptWithExecpolicyAmendment": {
                            "execpolicy_amendment": proposed_execpolicy,
                        }
                    },
                )
            proposed_network = params.get("proposedNetworkPolicyAmendments")
            if isinstance(proposed_network, list):
                for amendment in proposed_network:
                    if isinstance(amendment, dict):
                        exact_decisions.insert(
                            -2,
                            {
                                "applyNetworkPolicyAmendment": {
                                    "network_policy_amendment": amendment,
                                }
                            },
                        )

        candidates: list[tuple[str, Any, str]] = []
        used_labels: set[str] = set()

        def add_candidate(label: str, decision: Any, description: str) -> None:
            label = label.strip()
            resolved = label
            suffix = 2
            while resolved in used_labels:
                resolved = f"{label} {suffix}"
                suffix += 1
            used_labels.add(resolved)
            candidates.append((resolved, decision, description))

        string_candidates = command_labels(provider_name)
        for decision in exact_decisions:
            if isinstance(decision, str):
                presentation = string_candidates.get(decision)
                if presentation is not None:
                    add_candidate(presentation[0], decision, presentation[1])
                continue
            if not isinstance(decision, dict):
                continue
            execpolicy = decision.get("acceptWithExecpolicyAmendment")
            if isinstance(execpolicy, dict):
                amendment = execpolicy.get("execpolicy_amendment")
                if isinstance(amendment, list) and amendment:
                    summary = " ".join(
                        " ".join(redact_text(str(part)).split())
                        for part in amendment
                    )[:100]
                    add_candidate(
                        f"允许规则：{summary}"[:100],
                        decision,
                        "持久保存 Codex 命令前缀规则，完整范围见审批详情",
                    )
                    rule_label = candidates[-1][0]
                    prefix = json.dumps(redact_secrets(amendment), ensure_ascii=False)
                    details.append(
                        f"「{rule_label}」会保存跨会话规则。后续命令只要匹配以下参数前缀，"
                        f"即使带有更多参数也可适用。\n```json\n{prefix}\n```"
                    )
                continue
            network_policy = decision.get("applyNetworkPolicyAmendment")
            if not isinstance(network_policy, dict):
                continue
            amendment = network_policy.get("network_policy_amendment")
            if not isinstance(amendment, dict):
                continue
            host = " ".join(
                redact_text(str(amendment.get("host") or "该主机")).split()
            )[:80]
            action = str(amendment.get("action") or "")
            if action == "allow":
                label = f"本会话允许访问 {host}"
                description = f"应用网络规则，后续允许访问 {host}"
            elif action == "deny":
                label = f"本会话拒绝访问 {host}"
                description = f"应用网络规则，后续拒绝访问 {host}"
            else:
                label = f"本会话应用 {host} 网络规则"
                description = f"按 Codex 提议应用 {host} 的网络规则"
            add_candidate(label[:100], decision, description)

        if not candidates:
            raise RuntimeError(
                "Codex command approval offered no supported native decisions"
            )
        return command_questions(command, details, candidates)

    if method == "item/fileChange/requestApproval":
        reason = str(params.get("reason") or "Codex 请求写入受保护的文件")
        grant_root = str(params.get("grantRoot") or "")
        details = [reason, f"范围：{grant_root}" if grant_root else ""]
        if file_changes:
            details.append(f"文件修改（{len(file_changes)} 项）：")
            for change in file_changes:
                kind = change.get("kind")
                kind = kind if isinstance(kind, dict) else {}
                action = {"add": "新增", "delete": "删除", "update": "修改"}.get(
                    kind.get("type"), "未知操作"
                )
                path = str(change.get("path") or "未提供路径")
                move_path = kind.get("move_path")
                details.append(
                    f"{action}：{path}"
                    + (f" → {move_path}" if move_path else "")
                )
        else:
            details.append("未取得本次文件修改清单。")
        labels = {
            "允许本次": "accept",
            "本会话允许": "acceptForSession",
            "拒绝并继续": "decline",
            "拒绝并停止": "cancel",
        }
        questions = [{
            "question_id": question_id,
            "decision_key": question_id,
            "kind": "blocking",
            "question": "是否允许这次受保护文件修改？",
            "reason": redact_text("\n".join(part for part in details if part)),
            "options": [
                {"key": label, "label": label, "description": description}
                for label, description in (
                    ("允许本次", "仅允许这一次修改"),
                    ("本会话允许", "相同文件在本项目会话中不再重复询问"),
                    ("拒绝并继续", "不应用修改，Codex 继续处理"),
                    ("拒绝并停止", "不应用修改并停止当前轮次"),
                )
            ],
            "allow_free_text": False,
            "sensitivity": "internal",
        }]

        def build(selected: dict[str, str]) -> dict[str, Any]:
            choice = selected.get(question_id, "")
            if choice not in labels:
                raise ValueError("File approval response did not match a native option")
            return {"decision": labels[choice]}

        return questions, build

    if method == "item/permissions/requestApproval":
        requested = params.get("permissions")
        requested = requested if isinstance(requested, dict) else {}
        reason = str(params.get("reason") or "Codex 请求额外执行权限")
        cwd = str(params.get("cwd") or "")
        questions = [{
            "question_id": question_id,
            "decision_key": question_id,
            "kind": "blocking",
            "question": "是否授予 Codex 请求的额外权限？",
            "reason": redact_text("\n".join(part for part in (
                reason,
                f"目录：{cwd}" if cwd else "",
                f"请求权限：{json.dumps(requested, ensure_ascii=False)}",
            ) if part)),
            "options": [
                {"key": "允许本轮", "label": "允许本轮", "description": "权限仅在当前轮次有效"},
                {"key": "本会话允许", "label": "本会话允许", "description": "权限在当前项目会话中有效"},
                {"key": "拒绝", "label": "拒绝", "description": "不授予额外权限，Codex 继续处理"},
            ],
            "allow_free_text": False,
            "sensitivity": "internal",
        }]

        def build(selected: dict[str, str]) -> dict[str, Any]:
            choice = selected.get(question_id, "")
            if choice not in {"允许本轮", "本会话允许", "拒绝"}:
                raise ValueError(
                    "Permission approval response did not match a native option"
                )
            return {
                "permissions": requested if choice in {"允许本轮", "本会话允许"} else {},
                "scope": "session" if choice == "本会话允许" else "turn",
            }

        return questions, build

    raise RuntimeError(f"Unsupported Codex approval request: {method}")


def _native_approval_resolution(
    response: dict[str, Any],
    *,
    actor: str = "AI Project Owner 已代你选择",
) -> tuple[str, str]:
    """Describe the exact native approval result without reclassifying it.

    The copy is derived from Codex's response enum/object, so the visible card
    cannot claim that work is continuing after a native ``cancel`` response.
    """

    # MCP cancellation cancels the elicitation, not the enclosing Codex turn.
    if response.get("action") in {"decline", "cancel"}:
        outcome = "已拒绝本次工具调用" if response["action"] == "decline" else "已取消本次审批请求"
        return f"✅ {actor}，{outcome}", "running"
    decision = response.get("decision")
    if isinstance(decision, dict):
        network = decision.get("applyNetworkPolicyAmendment")
        if isinstance(network, dict):
            amendment = network.get("network_policy_amendment")
            if isinstance(amendment, dict) and amendment.get("action") == "deny":
                return (
                    f"✅ {actor}，已拒绝该网络访问并继续处理",
                    "running",
                )
    if "permissions" in response and not response.get("permissions"):
        return f"✅ {actor}，已拒绝额外权限并继续处理", "running"
    return operation_resolution(response, actor=actor)
