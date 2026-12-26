"""One record per delegated job, shared by new batches and restart recovery."""

from __future__ import annotations

import asyncio
import hashlib
import json
import threading
import unicodedata
from collections import Counter
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from math import ceil
from pathlib import Path
from time import monotonic, time
from typing import TYPE_CHECKING, Callable
from uuid import uuid4

from sqlalchemy import func, update
from sqlmodel import Session, select

from mac_system.agents.billing import billing_cloud
from mac_system.agents.delegation_workspace import INLINE_PATCH_BYTES
from mac_system.agents.lead_adapters import worker_channel, worker_model
from mac_system.agents.root_runtime import ToolContext
from mac_system.core.project_service import generate_id
from mac_system.core.provider_status import unusable_backend
from mac_system.core.root_sessions import RootSessionStore
from mac_system.models import AgentSession
from mac_system.utils.formatting import compact_text
from mac_system.utils.redaction import redact_text

if TYPE_CHECKING:
    from mac_system.agents.delegation_workspace import _WorkingCopy


DEFAULT_BATCH_LIMIT = 8
BATCH_LIMIT_KEY = "delegation_batch_limit"
RSI_KEY = "harness_rsi"


def rsi_enabled(context: dict | None, settings) -> bool:
    """Opt in per project. The process setting can only restrict learning."""
    return (context or {}).get(RSI_KEY) is True and settings.environment_learning


def delegation_batch_limit(context: dict | None) -> int | None:
    # A null context edit removes a project override. Only an explicit "off" removes the cap.
    value = (context or {}).get(BATCH_LIMIT_KEY)
    if value == "off":
        return None
    return value if type(value) is int and value > 0 else DEFAULT_BATCH_LIMIT


@dataclass
class DispatchBudget:
    remaining: int | None = DEFAULT_BATCH_LIMIT  # Shared across all branches of a top-level batch.
    batch_id: str = field(default_factory=lambda: uuid4().hex)

    def count(self, tasks: int) -> None:
        if self.remaining is not None:
            self.remaining = max(0, self.remaining - tasks)


@dataclass
class DispatchRecovery:
    """One caller's registry, bound only for a confirmed restart of the same round."""
    thread_id: str
    round_id: str
    prompt: str = ""
    restore: Callable | None = None
    tasks: set[asyncio.Task] = field(default_factory=set)

    def start(self, thread_id, turn_id):
        if self.restore and self.thread_id == thread_id:
            restore, self.restore = self.restore, None
            restore(ToolContext(thread_id, turn_id, uuid4().hex, "delegate_tasks", self.tasks))

    async def close(self):
        self.restore = None
        for task in self.tasks:
            task.cancel()
        if self.tasks:
            await asyncio.gather(*self.tasks, return_exceptions=True)


@dataclass(frozen=True)
class DispatchScope:
    budget: DispatchBudget
    parents: tuple[str, ...] = ()
    parent_id: str | None = None
    objectives: tuple[str, ...] = ()
    write_paths: tuple[str, ...] | None = None
    snapshot: _WorkingCopy | None = None
    deadline: float | None = None
    verify_shell: bool = False
    read_files: bool = False
    # Per execution, including nested jobs. Never share observations through the batch budget.
    missing_dependencies: set[str] = field(default_factory=set, compare=False)
    verification_counts: Counter[str] = field(default_factory=Counter, compare=False)
    learn_environment: bool = False


def environment_scope(workspace: Path) -> str:
    return hashlib.sha256(str(workspace.resolve()).encode()).hexdigest()


def recent_failures(bind, project_id: str, workspace: Path) -> dict[str, bool]:
    """Active checks mapped to whether the latest observed failure followed a warning."""
    scope = environment_scope(workspace)
    # Other workspaces and text-only jobs must not displace this workspace's checks.
    with Session(bind) as session:
        rows = session.exec(select(
            AgentSession.result[("environment", "verify_shell", "feedback")],
        ).where(
            AgentSession.project_id == project_id, AgentSession.status.in_(("completed", "failed", "conflict")),
            AgentSession.created_at >= datetime.utcnow() - timedelta(days=7),
            AgentSession.result["environment_scope"].as_string() == scope,
            func.json_type(AgentSession.result, "$.environment.verify_shell") == "object",
        ).order_by(AgentSession.created_at.desc(), AgentSession.id.desc()).limit(20)).all()
    checks = {}
    for event in rows:
        if not isinstance(event, dict):
            continue
        repeated = event.get("repeated_after_warning")
        if not isinstance(repeated, list):
            repeated = []
        for key in ("observed_missing", "resolved"):
            names = event.get(key)
            if isinstance(names, list):
                for name in names:
                    if isinstance(name, str):
                        checks.setdefault(name, name in repeated if key == "observed_missing" else None)
    return {name: warned for name, warned in checks.items() if warned is not None}


def learned_checks(bind, project_id: str, workspace: Path) -> tuple[str, ...]:
    return tuple(recent_failures(bind, project_id, workspace))


def recovery_job_prompt(rows: list[AgentSession], *, fresh_copy: bool) -> str:
    """Keep every job addressable, but don't require rereading confirmed patches."""
    pending, confirmed, available = [], [], []
    for row in rows:
        data = row.result
        state = data.get("integration")
        # A restarted worker lost its private copy. Its old receipts refer to that copy.
        if (not fresh_copy and row.access == "workspace_write" and data.get("patch_target")
                and data.get("patch") and (row.status, state) in (
                    ("completed", "applied"), ("completed", "undone"), ("conflict", "applied_changed"))):
            confirmed.append((row.task_name, state))
        elif (not fresh_copy and row.access == "read_only" and row.status == "completed"
              and data.get("success") is True and data.get("message") and not data.get("error")):
            # Execution success says nothing about receipt or a reviewer's verdict.
            available.append((row.task_name, row.provider))
        else:
            pending.append((row.task_name, row.provider))
    prompt = " Do not start duplicates."
    if pending:
        prompt += (" Collect these existing jobs via delegate_tasks action=result by task_name "
                   "(name, assignee): " + json.dumps(pending, ensure_ascii=False))
    if available:
        prompt += (" Read-only jobs (name, assignee). Reuse exact results already in this thread. "
                   "For any missing, incomplete or uncertain result, collect by name via delegate_tasks "
                   "action=result before proceeding. Never infer approval from completion: "
                   + json.dumps(available, ensure_ascii=False))
    if confirmed:
        prompt += (" Applied or undone patches (name, last check). Do not replay. "
                   "Review current files for applied_changed and verify combined changes. "
                   "Fetch details by name only if needed: " + json.dumps(confirmed, ensure_ascii=False))
    return prompt


def restart_dispatch_budget(saved: dict, requested: int, limit: int, parent_deadline: float | None) -> dict:
    """Charge previous work against the original request and service limits."""
    now = time()
    remaining = saved["expires"] - now
    if remaining <= 0 or requested > limit:
        raise ValueError("原任务已超时或超过当前时限")
    # A hard exit has no stop timestamp. Charge the gap conservatively, as for old records.
    started = saved.get("started", saved["expires"] - requested)
    spent = saved.get("spent_seconds", 0) + max(0, saved.get("interrupted_at", now) - started)
    seconds = min(requested, limit) - spent
    if parent_deadline is not None:
        seconds = min(seconds, parent_deadline - monotonic())
    if seconds <= 0:
        raise ValueError("父任务或子任务已无续跑时间")
    renewed = {**saved, "attempt": saved.get("attempt", 0) + 1, "started": now, "spent_seconds": spent,
               "remaining_seconds": ceil(remaining), "expires": now + seconds}
    # A later crash must not reuse the stop time of an earlier shutdown.
    renewed.pop("interrupted_at", None)
    return renewed


def patch_identity(reservation, item):
    # Bind the exact bytes and file baseline to this caller's reservation.
    payload = [reservation, item["patch_base"]]
    data = item["patch"].encode()
    if len(data) <= INLINE_PATCH_BYTES:
        # Preserve existing receipt IDs, including across an upgrade.
        return hashlib.sha256(json.dumps([*payload, item["patch"]], sort_keys=True).encode()).hexdigest()
    digest = hashlib.sha256(json.dumps(payload, sort_keys=True).encode())
    digest.update(data)
    return digest.hexdigest()


@dataclass
class DispatchJob:
    call_id: str
    call: dict
    task: asyncio.Future
    cancelling: bool = False
    announced: bool = False
    collectors: int = 0
    offered_patch: str | None = None
    review_id: str | None = None
    reviewed_chars: int = 0

    def patch_id(self, item):
        return patch_identity(self.call["reservation"], item)

    def offer_patch(self, item, *, summary_only=False):
        patch_id = self.patch_id(item)
        size = len(item["patch"].encode())
        result = dict(item, patch_id=patch_id, patch_bytes=size)
        if summary_only:
            result.pop("patch")
            result.pop("patch_base")
        elif size <= INLINE_PATCH_BYTES:
            self.offered_patch = patch_id
        else:
            if self.review_id != patch_id:
                self.review_id, self.reviewed_chars = patch_id, 0
                self.offered_patch = None
            # A partial diff must never look like a complete, applicable patch.
            result.update(self.patch_chunk(result.pop("patch"), 0))
        return result

    def patch_chunk(self, patch, offset):
        # The job owns an immutable result. Allow repeated reads but never a
        # gap, even after a restart (the new job starts with no review state).
        if not self.review_id or not patch or not 0 <= offset <= self.reviewed_chars or offset >= len(patch):
            raise ValueError("Collect the result first, then follow next_patch_offset in order")
        end = min(offset + 16384, len(patch))
        self.reviewed_chars = max(self.reviewed_chars, end)
        if end == len(patch):
            self.offered_patch = self.review_id
        return {"patch_id": self.review_id, "patch_offset": offset,
                "next_patch_offset": end if end < len(patch) else None, "patch_chunk": patch[offset:end]}

    def terminal_status(self):
        if self.task.cancelled():
            return "cancelled"
        if self.task.exception():
            return "failed"
        outcome = self.task.result()[1]
        if outcome.get("integration", {}).get("status") == "conflict":
            return "conflict"
        return "completed" if outcome["success"] else "failed"


# One MAC process can run multiple event loops and projects bound to one checkout.
# Reserve entire batches before any CLI starts. Refuse conflicts without waiting
# on a parent which is itself waiting for the child.
_WRITE_GUARD = threading.Lock()
_WRITE_CLAIMS: dict[Path, str] = {}


@contextmanager
def claim_writes(workspace: Path, calls: list[dict], scope: DispatchScope):
    claims = {}
    base = workspace.resolve()
    with _WRITE_GUARD:
        for task in calls:
            for path in task.get("write_paths", ()):
                key = Path(unicodedata.normalize("NFC", str(base / path)).casefold())
                for other in (*_WRITE_CLAIMS, *claims):
                    if other == key or key in other.parents or other in key.parents:
                        # Only the owner may pass a subset of its files down its own branch.
                        if other not in claims and _WRITE_CLAIMS[other] in scope.parents:
                            continue
                        raise ValueError(f"Concurrent write conflict: {path}. Split files or retry later.")
                claims[key] = task["claim_id"]
        previous = {k: _WRITE_CLAIMS[k] for k in claims if k in _WRITE_CLAIMS}
        _WRITE_CLAIMS.update(claims)
    try:
        yield
    finally:
        with _WRITE_GUARD:
            for key in claims:
                _WRITE_CLAIMS.pop(key, None)
            _WRITE_CLAIMS.update(previous)


def worker_catalog(session, settings, runtime, providers):
    """Use the same available routes and recent samples for all worker directories."""
    profiles = runtime.provider_profiles()
    available = {}
    routes = {}
    for name in providers:
        profile = profiles.get(name) or {}
        default = worker_model(name, profile, settings)
        models = profile.get("models", [default])
        usable = [m for m in models if unusable_backend(
            session, name, worker_channel(settings, name, m), m) is None]
        if not usable:
            continue
        if default and not profile.get("model") and "models" not in profile:
            profile = {**profile, "model": default}
        if profile.get("models") and usable != models:
            # An alternate model may cost more. Require an explicit choice.
            profile = {**profile, "models": usable,
                       "model": profile.get("model") if profile.get("model") in usable else None}
        available[name] = profile
        for model in usable:
            cloud = billing_cloud(settings, name, profile={**profile, "model": model})
            if model and cloud:
                routes[name, model] = (name, cloud, model)

    samples = RootSessionStore(session).provider_metrics(set(routes.values()))
    metrics = {name: {"sample_count": 0} for name in available}
    for (name, model), route in routes.items():
        sample = samples[route]
        if model == available[name].get("model"):
            metrics[name].update(sample, cloud=route[1], model=model)
        elif sample["sample_count"]:
            metrics[name].setdefault("other_models", {})[model] = dict(sample, cloud=route[1])
    return available, metrics


def public_results(batch):
    return [
        {"assignee": item["provider"], **{k: item.get(k) for k in (
            "task_name", "success", "message", "message_truncated", "error", "patch")},
         **({"model": item["model"]} if item.get("model") else {}),
         **({"environment": item["environment"]} if item.get("environment") else {}),
         **({"review": item["review"]} if item.get("review") else {}),
         **({"delivery": item["delivery"], "execution_success": True,
             "empty_files": item.get("empty_files", [])} if item.get("delivery") else {}),
         **({"patch_base": item.get("patch_base")} if item.get("patch") else {})}
        for item in batch["results"]
    ]


def reserve_jobs(session: Session, project_id: str, project_path: Path, context: ToolContext,
                 current: DispatchScope, calls: list[dict]) -> None:
    """Commit all reservations together before starting the first worker."""
    store = RootSessionStore(session)
    if any(store.get_agent(project_id, call["task_name"]) for call in calls):
        raise ValueError("Task name already exists in this project")
    root = store.ensure(project_id)
    for call in calls:
        call["reservation"] = generate_id("agent")
        started = time()
        seconds = call["timeout_seconds"]
        if current.deadline is not None:
            seconds = min(seconds, current.deadline - monotonic())
        session.add(AgentSession(
            id=call["reservation"], project_id=project_id, root_agent_session_id=root.id,
            task_name=call["task_name"], provider=call["provider"], access=call["access"],
            objective=call["message"], status="pending", result={
                "selection_reason": redact_text(call["selection_reason"])[:300],
                **({"model": call["model"]} if call.get("model") else {}),
                "parent_agent_id": current.parent_id, "write_paths": call["write_paths"],
                "timeout_seconds": call["timeout_seconds"], "batch_id": current.budget.batch_id,
                **({"retry_of": call["retry_of"]} if call.get("retry_of") else {}),
                "resume": {"round": root.active_history_round_id, "thread": context.thread_id,
                           "workspace": str(project_path), "started": started, "expires": started + seconds,
                           "attempt": 0, "requires": call["requires"],
                           **{k: call[k] for k in ("review_paths", "notification_group") if k in call}},
            }))
    session.commit()


def recovery_jobs(session: Session, project_id: str, project_path: Path, recovery: DispatchRecovery,
                  scope: DispatchScope | None, budget: int | None) -> list[tuple[AgentSession, DispatchScope]]:
    """Bind direct children only. Descendants count toward the same top-level batch."""
    root = RootSessionStore(session).ensure(project_id)
    rows = session.exec(select(AgentSession).where(
        AgentSession.project_id == project_id, AgentSession.root_agent_session_id == root.id,
        AgentSession.result["resume"]["round"].as_string() == recovery.round_id,
        AgentSession.result["resume"]["thread"].as_string() == recovery.thread_id,
        AgentSession.result["resume"]["workspace"].as_string() == str(project_path),
        AgentSession.result["parent_agent_id"].as_string() == (scope.parent_id if scope else None),
    )).all()
    budgets = {}
    if rows and not scope:
        for key, used in session.exec(select(
                AgentSession.result["batch_id"].as_string(), func.count(AgentSession.id)
        ).where(AgentSession.project_id == project_id,
                AgentSession.result["batch_id"].as_string().in_({r.result["batch_id"] for r in rows})
        ).group_by(AgentSession.result["batch_id"].as_string())):
            budgets[key] = DispatchBudget(budget, key)
            budgets[key].count(used)
    return [(row, scope or DispatchScope(budgets[row.result["batch_id"]])) for row in rows]


def restored_call(row: AgentSession) -> dict:
    data = row.result
    saved = data["resume"]
    call = dict(provider=row.provider, task_name=row.task_name, access=row.access,
                message=row.objective, selection_reason=data["selection_reason"],
                write_paths=data["write_paths"], timeout_seconds=data["timeout_seconds"],
                requires=saved.get("requires", []), claim_id=uuid4().hex, reservation=row.id)
    call.update({k: saved[k] for k in ("review_paths", "notification_group") if k in saved})
    if data.get("model"):
        call["model"] = data["model"]
    return call


def restartable(row: AgentSession) -> bool:
    data = row.result
    resume = data.get("resume") or {}
    attempt = resume.get("attempt")
    return (row.status == "failed" and bool(data.get("interrupted"))
            and type(attempt) is int and attempt >= 0
            and isinstance(resume.get("expires"), (int, float))
            and not data.get("cancelled") and not data.get("execution_success")
            and "success" not in data and "timeout_limit_seconds" not in data)


def claim_interruption(writer: Session, row: AgentSession, call: dict, renewed: dict) -> None:
    data = row.result
    if not row.native_session_id:
        # A crash before the first session event can leave an unidentified CLI
        # directory. Never reuse or remove it. Persist the new key with this
        # claim so a later confirmed session always reopens its own directory.
        renewed = {**renewed, "directory_key": call["claim_id"]}
    # Atomically consume this interruption once, before launching.
    retry = {**data, "resume": renewed}
    if "model" not in call:
        retry.pop("model", None)
    retry.pop("interrupted")
    retry.pop("error", None)
    changed = writer.execute(update(AgentSession).where(
        AgentSession.id == row.id, AgentSession.status == "failed",
        AgentSession.native_session_id == row.native_session_id, AgentSession.result == data,
    ).values(status="pending", result=retry, latest_message="正在续接子任务"))
    if changed.rowcount != 1:
        raise ValueError("子任务状态已变化")
    writer.commit()


def finished_job(row: AgentSession, call: dict, call_id: str, error: str | None) -> DispatchJob:
    """Restore a collectable result without repeating the execution or trusting a stale patch."""
    data = row.result
    message = data.get("message") or ""
    success = row.status == "completed"
    raw = {"results": [{**data, "success": success, "provider": row.provider,
           "task_name": row.task_name, "message": compact_text(message, limit=8000) or "",
           "message_truncated": len(message) > 8000, "error": None if success else error}]}
    outcome = {"success": success, "results": public_results(raw)}
    if data.get("integration") == "undone":
        outcome["results"][0].update(patch=None, application="undone")
        outcome["integration"] = {"status": "undone"}
    elif row.status == "conflict":
        item = outcome["results"][0]
        item.update(patch=None, conflict_reason=data.get("conflict_reason"),
                    conflicts=data.get("conflicts", []))
        if data.get("patch") and data.get("integration") in ("unconfirmed", "applied_changed"):
            item["application"] = data["integration"]
            raw["results"][0].update(success=True, error=None)
        elif (data.get("patch") and "patch_target" not in data
              and data.get("conflict_reason") == "source_changed"):
            # Old receipts cannot distinguish collection from first delivery.
            item.update(application="unconfirmed", error="Prior application unknown. Check files.")
            raw["results"][0].update(success=True, error=None)
        outcome["integration"] = {"status": "conflict"}
    elif data.get("patch") and not data.get("cancelled"):
        raw["results"][0].update(success=True, error=None)
        outcome["integration"] = {"status": "needs_validation"}
    future = asyncio.get_running_loop().create_future()
    if data.get("cancelled"):
        future.cancel()
    else:
        future.set_result((raw, outcome))
    return DispatchJob(call_id, call, future, announced=True)
