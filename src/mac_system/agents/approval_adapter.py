"""Provider-independent questions, decision options and one-use approval policy."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable

from mac_system.utils.redaction import redact_text


def _request_user_input_response(
    selected: dict[str, str],
) -> dict[str, Any]:
    return {
        "answers": {
            question_id: {"answers": [value] if value else []}
            for question_id, value in selected.items()
        }
    }


ResponseBuilder = Callable[[dict[str, str]], dict[str, Any]]
Questions = list[dict[str, Any]]


@dataclass(frozen=True)
class UserInputRequest:
    item_id: str
    questions: Questions
    timeout_ms: float | None = None
    timeout_actor: str = "agent_auto_resolution"


@dataclass(frozen=True)
class ApprovalRequest:
    """Only the adapter interprets a provider's offered choices and result."""

    request_key: str
    turn_id: str | None
    describe: Callable[[str, list[dict] | None], tuple[Questions, ResponseBuilder]]
    resolution: Callable[..., tuple[str, str]]
    automatic: Callable[[dict[str, dict]], str | None] | None = None
    file_scope: tuple[str, str, str] | None = None
    authorization: Callable[[Any, str], dict[str, str] | None] | None = None
    matches_grant: Callable[[dict[str, Any]], bool] | None = None
    owner_eligible: bool = True
    callback_pending: Callable[[Any, str], bool] | None = None


def command_labels(provider_name: str) -> dict[str, tuple[str, str]]:
    return {
        "accept": ("允许本次", "仅允许这一次执行"),
        "acceptForSession": (
            "本会话允许",
            "相同审批在本项目会话中不再重复询问",
        ),
        "decline": (
            "拒绝并继续",
            f"不执行这条命令，{provider_name} 继续寻找其他方案",
        ),
        "cancel": ("拒绝并停止", "不执行并停止当前轮次"),
    }


def command_questions(command, details, candidates):
    question_id = "approval_decision"
    labels = {label: decision for label, decision, _ in candidates}
    questions = [{
        "question_id": question_id,
        "decision_key": question_id,
        "kind": "blocking",
        "question": f"是否允许执行：{command}",
        "reason": redact_text("\n".join(part for part in details if part)),
        "options": [
            {"key": label, "label": label, "description": description}
            for label, _decision, description in candidates
        ],
        "allow_free_text": False,
        "sensitivity": "internal",
    }]

    def build(selected: dict[str, str]) -> dict[str, Any]:
        choice = selected.get(question_id, "")
        if choice not in labels:
            raise ValueError("Command approval response did not match a native option")
        return {"decision": labels[choice]}

    return questions, build


def one_time_choice(responses: dict[str, dict]) -> str | None:
    choices = {response["decision"]: key for key, response in responses.items()
               if isinstance(response.get("decision"), str)}
    return choices.get("accept") or choices.get("decline") or choices.get("cancel")


def operation_resolution(response, *, actor="AI Project Owner 已代你选择"):
    decision = response.get("decision")
    if decision == "cancel":
        return f"✅ {actor}，当前轮次已停止", "stopping"
    if decision == "decline":
        return f"✅ {actor}，已拒绝本次操作并继续处理", "running"
    return f"✅ {actor}，已允许并继续处理", "running"


def operation_approval(*, runtime, item_id: str, command: str, reason: str, cwd: str,
                       choices: tuple[str, ...], pending: Callable[[], bool],
                       session_description: str | None = None) -> ApprovalRequest:
    """Simple operation approval. Never add an option the adapter did not offer."""
    provider, thread_id, turn_id = runtime.display_name, runtime.thread_id, runtime.active_turn_id
    if not item_id or not thread_id or not turn_id or not choices:
        raise ValueError("Incomplete operation approval")
    if not isinstance(command, str):
        command = ""
    labels = command_labels(provider)
    if session_description:
        labels["acceptForSession"] = ("本会话允许", redact_text(session_description))
    candidates = [(labels[value][0], value, labels[value][1]) for value in choices]

    def describe(_name, _changes):
        return command_questions(redact_text(command or "未提供命令"), [reason, f"目录：{cwd}"], candidates)

    def live(service, project_id):
        return ((thread_id, turn_id) == (runtime.thread_id, runtime.active_turn_id) and pending()
                and service.is_current_operation(project_id, runtime.provider_id, thread_id, turn_id))

    def authorization(service, project_id):
        if "accept" not in choices or not command.strip() or not live(service, project_id):
            return None
        return service.get_operation_approval_authorization(project_id)

    return ApprovalRequest(
        f"operation:{provider}:{thread_id}:{turn_id}:{item_id}", turn_id,
        describe, operation_resolution, one_time_choice,
        authorization=authorization, matches_grant=lambda response: response == {"decision": "accept"},
        callback_pending=live,
    )
