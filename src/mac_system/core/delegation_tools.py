"""MAC MCP tools bound to one project turn or one isolated worker."""

from __future__ import annotations

import asyncio
import json
import logging
import re
from contextlib import ExitStack
from dataclasses import replace
from pathlib import Path
from time import monotonic
from typing import TYPE_CHECKING
from uuid import uuid4

import jsonschema
from sqlmodel import Session

from mac_system.agents import environment_doctor, verification_shell
from mac_system.agents.billing import billing_cloud
from mac_system.agents.delegation_workspace import normalize_write_paths
from mac_system.agents.lead_adapters import worker_model
from mac_system.agents.openrouter import is_free_worker
from mac_system.agents.root_runtime import DynamicTool, ToolContext
from mac_system.core.delegation import (
    DispatchBudget, DispatchJob, DispatchRecovery, DispatchScope, claim_interruption, claim_writes,
    RSI_KEY, delegation_batch_limit, finished_job, learned_checks, public_results, recovery_job_prompt, recovery_jobs,
    rsi_enabled,
    patch_identity, reserve_jobs, restart_dispatch_budget, restartable, restored_call, worker_catalog,
)
from mac_system.core.root_progress import _progress_text
from mac_system.core.root_sessions import RootSessionStore
from mac_system.models import AgentSession, Project
from mac_system.utils.redaction import redact_text

if TYPE_CHECKING:
    from mac_system.core.root_agent import RootAgentEngine

logger = logging.getLogger(__name__)

_SELECTION_GUIDANCE = (
    "Honor explicit agent, channel and model choices. Prefer the lowest-cost capable model: "
    "Claude Code with free OpenRouter GLM for routine work or free Nemotron for images when listed. "
    "Respect project data restrictions. Never silently upgrade or retry a free job on a paid route. "
    "Reserve premium models for unusually difficult tasks."
)

_WORKER_MODEL_FIELD = {
    "type": "string", "minLength": 1,
    "description": (
        "Optional exact ID from this assignee's profile.models. Use profile.model by default. "
        "Honor the user's choice. Prefer low cost. Only upgrade for genuinely complex work. "
        "Same-assignee retries retain the prior model when omitted."
    ),
}

_DELEGATION_VALUE = (
    "At start, on resume and as blockers clear, scan all remaining work the user assigned within scope. "
    "Respect limits, ordering and pauses. Exclude examples and withdrawn work. "
    "Delegate on request, for necessary independent judgment or clear overall time savings from parallel work "
    "after startup, context transfer, coordination, waiting, review and merge. "
    "Keep short tasks, simple searches, counts, small edits, minor follow-ups and immediate blockers local. "
    "Reuse ongoing work and results. Compare deliverables across the assignment before focusing on one. "
    "Batch ready, uncovered whole deliverables first if independently verifiable despite shared setup/report. "
    "Split one only on request, for independent review or if no other whole deliverable qualifies. "
    "Keep interdependent steps together. Run in parallel. Owners do routine steps and verify results. "
    "Reuse valid evidence. Check combined changes, gaps and required validations. Use the fewest agents needed. "
    "Check inputs and environment from available evidence. Reuse list_agents across a batch for access and "
    "tools to finish and verify. Check environment hints. For working tree reviews, give review_paths "
    "to attach the HEAD diff to a read_only task. No preflight chat. "
    "Supply missing inputs first. If no qualified assignee is available, keep optional work local "
    "and report blocked required delegation. "
    "Declare all tools needed for execution and verification in requires. "
    "Budget timeout_seconds for setup and the full task with headroom. Early completion returns immediately. "
)


def delegation_schema(limit: int) -> dict:
    text = {"type": "string", "minLength": 1, "pattern": r"\S"}
    fields = {
        "assignee": {**text, "description": "Exact id you chose from list_agents."},
        "task_name": {**text, "description": "Unique task name in this project."},
        "message": {**text, "description": "One complete outcome, required inputs, scope, acceptance criteria "
                                           "and evidence to return."},
        "reason": {**text, "maxLength": 300,
                   "description": "In the user's language, explain the explicit request, need for independent "
                                  "judgment or which other outcome you will advance in parallel to save time. "
                                  "If splitting one deliverable, say why that takes priority."},
        "access": {"type": "string", "enum": ["read_only", "workspace_write"],
                   "description": "The caller must choose access for each task. No default."},
        "timeout_seconds": {
            "type": "integer", "minimum": 10, "maximum": limit,
            "description": "Execution budget per attempt, separate from result polling. Allow generous "
                           "time for complex work including setup, tools and validation. The parent deadline "
                           "and configured total limit still apply across a restart.",
        },
    }
    required = list(fields)
    fields["model"] = _WORKER_MODEL_FIELD
    fields["requires"] = {
        "type": "array", "items": text, "uniqueItems": True,
        "description": "List local tools for the work and its checks. Include shell to run commands or tests. "
                       "Write access alone does not provide shell or guarantee dependencies in the isolated copy. "
                       "Retries inherit omitted requirements. Use [] for self-contained text. "
                       "This grants no permissions.",
    }
    fields["retry_of"] = {
        **text, "description": "For a retry, give the failed task_name from this caller and turn. "
                              "Use action=start, a new task_name and the same access and file scope.",
    }
    fields["write_paths"] = {
        "type": "array", "items": text, "minItems": 1, "uniqueItems": True,
        "description": "Required only for workspace_write. Exact relative Git file paths. "
                       "Writes run in isolated copies and return a patch for review.",
    }
    fields["review_paths"] = {
        "type": "array", "items": text, "minItems": 1, "maxItems": 32, "uniqueItems": True,
        "description": "Top-level read_only with read_files. Exact project paths for the automatic HEAD "
                       "vs private copy diff (48 KiB). Omit for reviews without a working tree diff.",
    }
    return {
        "type": "object", "additionalProperties": False,
        "properties": {
            "action": {"type": "string", "enum": ["start", "status", "result", "cancel", "apply",
                                                  "undo_preview", "undo"]},
            "task_name": text,
            "notify_when": {"type": "string", "enum": ["each", "all"],
                            "description": "For start, use all when the next step needs every result. "
                                           "Wait for all tasks in this batch to finish before notifying. "
                                           "Default each. Does not launch follow-up work."},
            "patch_id": {"type": "string", "pattern": "^[a-f0-9]{64}$",
                         "description": "With task_name only. For apply use the reviewed result ID. "
                                        "For undo use the ID from undo_preview."},
            "patch_offset": {"type": "integer", "minimum": 1,
                             "description": "For a large diff, pass next_patch_offset with action=result "
                                            "and one task_name. Review all chunks before applying."},
            "summary_only": {"type": "boolean", "description": "For result, omit diffs and baselines. "
                             "Collect full result before applying."},
            "task_names": {
                "type": "array", "items": text, "minItems": 1, "uniqueItems": True,
                "description": "For action=result alone. Collect ready results in order without waiting. "
                               "Confirmed applied changes return short receipts. Use task_name for details.",
            },
            "wait_seconds": {"type": "integer", "minimum": 0, "maximum": 30},
            "tasks": {
                "type": "array", "minItems": 1,
                "items": {"type": "object", "additionalProperties": False,
                          "properties": fields, "required": required},
            },
        },
    }


def work_key(owner, call):
    # Preserve formatting inside the task (code, data) and independent reviewers.
    return (owner, call["provider"], call["access"], tuple(sorted(call["write_paths"])),
            tuple(sorted(call.get("review_paths", ()))), call["message"].strip())


class DelegationTools:
    """Each binding has its own callers, completion notices and patch receipts."""

    def __init__(self, engine: RootAgentEngine, project: Project, scope: DispatchScope | None):
        self.engine = engine
        self.project = project
        self.scope = scope
        self.limit = max(10, engine.settings.agent_timeout_seconds)
        self.budget = delegation_batch_limit(project.context)
        self.schema = delegation_schema(self.limit)
        self.project_path = Path(project.workspace_path).resolve()
        self.source = scope.snapshot.path if scope and scope.snapshot else self.project_path
        self.jobs: dict[tuple[str, str, str], DispatchJob] = {}
        self.undo_previews: dict[tuple[str, str, str], str] = {}
        self.synchronous = {}

    def _recipient(self):
        # Workers share the enclosing turn IDs, never its input channel.
        if self.scope is None:
            return self.engine._completion_recipient(self.project.id)

    def _current_scope(self):
        return self.scope or DispatchScope(DispatchBudget(self.budget))

    def roster(self, arguments, context):
        current = self._current_scope()
        catalog = self.engine._delegation_catalog(self.project.id, context, current)
        if current.budget.remaining == 0:
            catalog = {}
        with Session(self.engine.bind) as session:
            profiles, metrics = worker_catalog(session, self.engine.settings, self.engine.runtime, catalog)
        runtime = self.engine.runtime
        agents = []
        offline = native = False
        pilot = (self.project.context or {}).get(RSI_KEY) is True
        for name in sorted(profiles):
            row = {"id": name, "access": catalog[name], "tools": list(runtime.delegation_tools_for(name)),
                   "profile": profiles[name], "recent_metrics": metrics.get(name, {})}
            if runtime.uses_mcp_reader(name):
                row["read_files"] = "Require read_files to read UTF-8 files by path in a private Git snapshot."
            if runtime.uses_verification_shell(name):
                offline = True
                row["shell"] = ("Require shell for offline checks in a private Git snapshot. "
                                "Python 3 standard library, only $TMPDIR writable.")
            elif pilot and "shell" in row["tools"]:
                native = True
                row["shell"] = "Native shell."
                if verification_shell.AVAILABLE and "workspace_write" in catalog[name]:
                    offline = True
                    row["shell"] += " Also offline verify_shell for writes with shell required."
            agents.append(row)
        environment = {}
        if pilot and (offline or native) and (not self.scope or self.scope.snapshot):
            learned = (learned_checks(self.engine.bind, self.project.id, self.project_path)
                       if offline and rsi_enabled(self.project.context, self.engine.settings) else ())
            environment = environment_doctor.preview(self.source, offline=offline, native=native, learned=learned)
            environment["private_copy"] = "No .git history. Use review_paths for a top-level HEAD diff."
        return {
            "agents": agents,
            **({"environment": environment} if environment else {}),
            "configured_timeout_limit_seconds": self.limit,
            "parent_remaining_seconds": (None if current.deadline is None
                                         else max(0, int(current.deadline - monotonic()))),
            "remaining_tasks_in_batch": current.budget.remaining,
            "max_tasks_per_call": current.budget.remaining,
            "selection_guidance": _SELECTION_GUIDANCE,
            "permitted_write_paths": current.write_paths,
            **self._notices(context),
        }

    def _notices(self, context):
        # Claim on this caller's event loop before any I/O. A direct
        # result waiter already receives the entire outcome.
        owner = (context.thread_id, context.turn_id)
        waiting = {job.call["notification_group"] for (thread, turn, _), job in self.jobs.items()
                   if (thread, turn) == owner and job.call.get("notification_group") and not job.task.done()}
        ready = []
        for (thread, turn, name), job in self.jobs.items():
            if ((thread, turn) == owner and job.call.get("notification_group") not in waiting
                    and not job.announced and not job.collectors and not job.cancelling
                    and job.task.done() and not job.task.cancelled()):
                job.announced = True
                ready.append({"task_name": name, "status": job.terminal_status()})
        return {"completion_notices": ready} if ready else {}

    async def _notify_when_ready(self, job, context, current, send):
        await asyncio.wait({job.task})
        # A cancelled or already collected last member can release the others.
        skip = job.announced or job.collectors or job.cancelling or job.task.cancelled()
        if ((not job.call.get("notification_group") and skip)
                or self._recipient() != send):
            return
        try:
            self.engine._delegation_catalog(self.project.id, context, current)
            ready = self._notices(context).get("completion_notices")
            if not ready:
                return
            # No agent output, error, prompt or patch in the input stream.
            for item in ready:
                if not re.fullmatch(r"[\w.-]{1,100}", item["task_name"]):
                    item["task_name"] = None
            text = ("<subagent_notification>\n[MAC] Internal task status only. "
                    "Collect via delegate_tasks action=result with task_name or task_names.\n"
                    + json.dumps(ready, ensure_ascii=False) + "\n</subagent_notification>")
            await asyncio.wait_for(send(context.thread_id, context.turn_id, text), timeout=5)
        except Exception as exc:
            # Delivery may have succeeded even if its acknowledgement was
            # lost. Do not replay or change the underlying job's result.
            logger.warning("MAC completion notice unavailable (%s)", type(exc).__name__)

    async def _checked(self, batch, *, collecting=True, applied_patch_id=None):
        # Keep the raw tool cache intact for a fresh base check at collection.
        results = public_results(batch)
        response = {"results": results}
        patches = [item for item in results if item["patch"]]
        if patches:
            from mac_system.agents.delegation_workspace import check_patches

            if collecting:
                # Only MAC's durable receipt can attest to prior delivery.
                # The worker's message and the cached reply are not evidence.
                with Session(self.engine.bind) as session:
                    store = RootSessionStore(session)
                    for item in patches:
                        data = store.get_agent(self.project.id, item["task_name"]).result
                        previous = data.get("integration")
                        if previous == "undone":
                            item.update(application="undone", patch=None)
                            continue
                        if "patch_target" not in data:
                            if previous == "needs_validation":
                                previous = "legacy"
                            elif data.get("conflict_reason") == "source_changed":
                                previous = "unconfirmed"
                        item["_receipt"] = {"patch_target": data.get("patch_target"),
                                            "integration": previous, "conflicts": data.get("conflicts")}
            patches = [item for item in patches if item["patch"]]
            if patches:
                response["integration"] = await check_patches(self.source, patches)
                if applied_patch_id and len(patches) == 1 and patches[0].get("application") == "applied":
                    patches[0]["_applied_patch_id"] = applied_patch_id
                await self.engine._record_patch_checks(self.project.id, patches)
            else:
                response["integration"] = {"status": "undone"}
        response["success"] = all(item["success"] for item in results)
        return response

    async def _execute(self, calls, context, current, *, collecting=True):
        try:
            batch = await self.engine._run_external_agents(self.project, {"agents": calls}, context, delegated=current)
            # Both the single-call and batch replay caches carry only a
            # reference for large diffs. Resolve it in this caller's scope.
            for call, item in zip(calls, batch["results"]):
                if ref := item.get("patch_ref"):
                    with Session(self.engine.bind) as session:
                        row = session.get(AgentSession, ref)
                        if (not row or row.project_id != self.project.id or row.task_name != call["task_name"]
                                or row.id != call.get("reservation", ref) or row.provider != call["provider"]
                                or row.access != call["access"] or row.result.get("cancelled")
                                or row.result.get("parent_agent_id") != current.parent_id
                                or row.result.get("write_paths") != call["write_paths"]
                                or not row.result.get("patch")):
                            raise ValueError("Large patch unavailable for this task")
                        call["reservation"] = ref
                        item.update(patch=row.result["patch"], patch_base=row.result["patch_base"])
            return batch, await self._checked(batch, collecting=collecting)
        except (Exception, asyncio.CancelledError):
            await self.engine._record_patch_checks(self.project.id, calls, interrupted=True)
            raise

    def _schedule(self, call, context, current, claim, index):
        child = replace(context, call_id=f"{context.call_id}:job:{index}")
        task = asyncio.create_task(self._execute([call], child, current, collecting=False))

        def finished(done):
            claim.close()
            # Even cancellation before the coroutine first runs must close
            # the durable reservation. Normal completions already did so.
            error = None if done.cancelled() else done.exception()
            if not done.cancelled() and not error and done.result()[1]["success"]:
                return
            with Session(self.engine.bind) as session:
                row = session.get(AgentSession, call["reservation"])
                if row and row.status == "pending":
                    self.engine._finish_interrupted_agent(session, row, done.cancelled(), "派工未启动")

        task.add_done_callback(finished)
        context.track(task)
        job = DispatchJob(context.call_id, call, task)
        self.jobs[context.thread_id, context.turn_id, call["task_name"]] = job
        if send := self._recipient():
            context.track(asyncio.create_task(self._notify_when_ready(job, context, current, send)))

    async def _inspect_job(self, job, current, action, wait_seconds, summary_only=False, patch_offset=None):
        task = job.task
        name = job.call["task_name"]
        if action == "cancel" and not task.done() and not job.cancelling:
            with Session(self.engine.bind) as session:
                row = session.get(AgentSession, job.call["reservation"])
                if row and row.status in ("pending", "running"):
                    row.result = {**row.result, "cancelled": True}
                    session.commit()
            job.cancelling = task.cancel()
        if wait_seconds and not task.done():
            # Cancelling the poll must never cancel the work.
            await asyncio.wait({task}, timeout=wait_seconds)
        reply = {"task_name": name}
        if job.call.get("model"):
            reply["model"] = job.call["model"]
        if not task.done():
            reply["status"] = "cancelling" if job.cancelling else "running"
            state = self.engine._progress.get(self.project.id)
            if state:
                with Session(self.engine.bind) as session:
                    row = RootSessionStore(session).get_agent(self.project.id, name)
                    step = row and state.agent_executions.get(f"external:{row.id}")
                    if step and step.activity:
                        reply["activity"] = _progress_text(step.activity, 160)
            return reply
        if task.cancelled():
            return {**reply, "status": "cancelled", "success": False}
        if exc := task.exception():
            return {**reply, "status": "failed", "success": False, "error": redact_text(str(exc))[:500]}
        raw, outcome = task.result()
        if patch_offset is not None:
            # Continue the same checked result without replaying the Git
            # trial for every chunk. Apply always rechecks the live files.
            chunk = job.patch_chunk(outcome["results"][0].get("patch"), patch_offset)
            return {**reply, "status": job.terminal_status(), "success": True, "results": [chunk]}
        if action == "result" and "integration" in outcome:
            item = outcome["results"][0]
            if outcome["integration"]["status"] != "conflict" or item.get("application"):
                with claim_writes(self.project_path, [job.call], current):
                    outcome.update(await self._checked(raw))
            elif item.get("conflict_reason"):
                # A terminal rejection still needs its reason on a resumed card.
                await self.engine._record_patch_checks(self.project.id, [item])
        reply["status"] = job.terminal_status()
        if action == "result":
            reply.update(outcome)
            item = outcome["results"][0]
            if item.get("patch") and item["success"]:
                reply["results"] = [job.offer_patch(item, summary_only=summary_only)]
        return reply

    async def _apply_job(self, job, current, context, patch_id):
        from mac_system.agents.delegation_workspace import apply_reviewed

        call = job.call
        if (patch_id != job.offered_patch or job.cancelling or call["access"] != "workspace_write"
                or (current.write_paths is not None and
                    (not current.snapshot or not set(call["write_paths"]) <= set(current.write_paths)))):
            raise ValueError("Collect and review the full result for this task first")
        raw, outcome = job.task.result()
        item = raw["results"][0]
        if not item["success"] or not item.get("patch") or patch_id != job.patch_id(item):
            raise ValueError("Invalid patch receipt")
        with claim_writes(self.project_path, [call], current):
            outcome.update(await self._checked(raw))
            if outcome["integration"]["status"] == "undone":
                return {"task_name": call["task_name"], "success": False, "application": "undone",
                        "error": "This patch has been undone. Do not reapply it."}
            if outcome["integration"]["status"] == "needs_validation":
                # Recheck active caller and persisted scope after the async trial.
                catalog = self.engine._delegation_catalog(self.project.id, context, current)
                with Session(self.engine.bind) as session:
                    row = session.get(AgentSession, call["reservation"])
                    active = session.get(Project, self.project.id)
                    if (not active or Path(active.workspace_path).resolve() != self.project_path
                            or not row or row.project_id != self.project.id or row.task_name != call["task_name"]
                            or row.status != "completed" or row.access != "workspace_write"
                            or "workspace_write" not in catalog.get(row.provider, ())
                            or row.result.get("parent_agent_id") != current.parent_id
                            or row.result.get("cancelled") or row.result.get("integration") != "needs_validation"
                            or row.result.get("patch") != item["patch"]
                            or row.result.get("patch_base") != item["patch_base"]
                            or set(item["patch_base"]) != set(call["write_paths"])):
                        raise ValueError("Patch or authorization changed. Recheck the task.")
                    target = row.result.get("patch_target")
                written = await apply_reviewed(self.source, item["patch"], item["patch_base"], target)
                # Git exit alone cannot confirm delivery. This also handles a
                # previously applied patch whose reply was lost.
                outcome.update(await self._checked(raw, applied_patch_id=patch_id if written else None))
                if not written and outcome["integration"]["status"] == "needs_validation":
                    return {"task_name": call["task_name"], "success": False,
                            "application": "not_applied", "error": "Git could not apply the reviewed patch. "
                            "Check file permissions, links and the current result before manual integration."}
            result = outcome["results"][0]
            applied = outcome["integration"]["status"] == "applied"
            return {"task_name": call["task_name"], "success": applied,
                    "application": result.get("application", "not_applied"),
                    "integration": outcome["integration"],
                    **({} if applied else {"conflicts": result.get("conflicts", []),
                                           "error": result.get("error") or
                                           "Application not confirmed. Check files and result before manual integration."})}

    async def _undo(self, arguments, context, current, catalog):
        from mac_system.agents.delegation_workspace import undo_reviewed

        preview = arguments["action"] == "undo_preview"
        required = {"action", "task_name"} if preview else {"action", "task_name", "patch_id"}
        if self.scope is not None or arguments.keys() != required:
            raise ValueError("Only the project lead can preview or undo a single applied task")
        name = arguments["task_name"]
        with Session(self.engine.bind) as session:
            row = RootSessionStore(session).get_agent(self.project.id, name)
            active = session.get(Project, self.project.id)
            data = row.result if row else {}
            origin = data.get("resume") or {}
            if (not row or not active or Path(active.workspace_path).resolve() != self.project_path
                    or row.access != "workspace_write" or "workspace_write" not in catalog.get(row.provider, ())
                    or data.get("parent_agent_id") or data.get("cancelled")
                    or origin.get("thread") != context.thread_id or origin.get("workspace") != str(self.project_path)
                    or data.get("integration") not in ("applied", "applied_changed", "undone")
                    or not data.get("patch") or not data.get("patch_target") or not data.get("patch_base")
                    or set(data["patch_base"]) != set(data.get("write_paths", ()))
                    or data.get("applied_patch_id") != patch_identity(row.id, data)):
                raise ValueError("No matching MAC-applied patch for this project, workspace and lead session")
            receipt = {"task_name": name, "patch_id": data["applied_patch_id"],
                       "changed_files": sorted(data["patch_target"])}
            key = (context.thread_id, context.turn_id, name)
            if preview:
                self.undo_previews[key] = receipt["patch_id"]
                return {**receipt, "application": data["integration"], "preview": True}
            if arguments["patch_id"] != receipt["patch_id"]:
                raise ValueError("Undo receipt mismatch")
            if data["integration"] == "undone":
                return {**receipt, "success": True, "application": "already_undone"}
            if self.undo_previews.get(key) != receipt["patch_id"]:
                raise ValueError("Use undo_preview in this turn before undo")
            reservation = row.id
        claim = {"write_paths": data["write_paths"], "claim_id": uuid4().hex}
        with claim_writes(self.project_path, [claim], current):
            outcome = await undo_reviewed(self.source, data["patch"], data["patch_base"], data["patch_target"])
            if outcome["status"] not in ("undone", "already_undone"):
                return {**receipt, "success": False, "application": "conflict",
                        "conflicts": outcome["conflicts"], "error": "Undo not confirmed. Check current files."}
            with Session(self.engine.bind) as session:
                row = session.get(AgentSession, reservation)
                if not row or row.result != data:
                    raise ValueError("Files restored but receipt changed. Recheck before continuing.")
                row.status = "completed"
                row.latest_message = "已撤销该任务的补丁"
                row.result = {**data, "integration": "undone", "success": True, "error": None,
                              "conflicts": [], "conflict_reason": None, "undo_turn": context.turn_id}
                session.commit()
        return {**receipt, "success": True, "application": outcome["status"]}

    async def _dispatch(self, arguments, context):
        jsonschema.validate(arguments, self.schema)
        current = self._current_scope()
        catalog = self.engine._delegation_catalog(self.project.id, context, current)
        action = arguments.get("action")
        if "notify_when" in arguments and action != "start":
            raise ValueError("Only action=start accepts notify_when")
        if action in ("undo_preview", "undo"):
            return await self._undo(arguments, context, current, catalog)
        owner = (context.thread_id, context.turn_id)
        grouped = "task_names" in arguments
        if "patch_offset" in arguments and (
                action != "result" or arguments.keys() != {"action", "task_name", "patch_offset"}
                or type(arguments["patch_offset"]) is not int):
            raise ValueError("Use patch_offset only with action=result and one task_name")
        if action == "apply":
            if arguments.keys() != {"action", "task_name", "patch_id"}:
                raise ValueError("Use apply with only task_name and patch_id")
            job = self.jobs.get((*owner, arguments["task_name"]))
            if not job:
                raise ValueError("Unknown task_name for this caller and turn")
            return await self._apply_job(job, current, context, arguments["patch_id"])
        if "patch_id" in arguments or ("summary_only" in arguments and action != "result"):
            raise ValueError("Only apply or undo accepts patch_id and only result accepts summary_only")
        if grouped and (action != "result" or arguments.keys() - {"action", "task_names", "summary_only"}):
            raise ValueError("Use task_names only with action=result and no other arguments.")
        if action in ("status", "result", "cancel"):
            if "tasks" in arguments or ("wait_seconds" in arguments and action != "result"):
                raise ValueError("Use task_name only. wait_seconds is optional for result.")
            names = arguments["task_names"] if grouped else [arguments.get("task_name")]
            selected = [self.jobs.get((*owner, name)) for name in names]
            if None in selected:
                raise ValueError("Unknown task_name for this caller and turn")
            replies = []
            for job in selected:
                job.collectors += 1
            try:
                for job in selected:
                    try:
                        reply = await self._inspect_job(job, current, action, arguments.get("wait_seconds", 0),
                                                  arguments.get("summary_only", False), arguments.get("patch_offset"))
                    except ValueError as exc:
                        if not grouped:
                            raise
                        # A busy file must not hide the other jobs' results.
                        replies.append({"task_name": job.call["task_name"], "status": "collection_error",
                                        "success": False, "error": redact_text(str(exc))[:500]})
                        continue
                    if job.task.done():
                        job.announced = True
                    if not grouped:
                        return reply
                    if reply.get("success") and reply.get("integration", {}).get("status") == "applied":
                        # Keep the cached outcome intact for single-task inspection.
                        reply = {"task_name": reply["task_name"], "status": reply["status"],
                                 "success": True, "application": "applied"}
                    replies.append(reply)
                return {"tasks": replies}
            finally:
                for job in selected:
                    job.collectors -= 1
        if "tasks" not in arguments or "task_name" in arguments or "wait_seconds" in arguments:
            raise ValueError("Supply tasks to start a batch")
        return await self._start(arguments["tasks"], context, current, catalog, action,
                                 arguments.get("notify_when", "each"))

    async def _start(self, tasks, context, current, catalog, action, notify_when):
        owner = (context.thread_id, context.turn_id)
        names = [task["task_name"] for task in tasks]
        if len(set(names)) != len(names):
            raise ValueError("Each task needs a unique task_name")
        existing = [self.jobs.get((*owner, name)) for name in names]
        if any(existing):
            if action == "start" and all(job and job.call_id == context.call_id for job in existing):
                states = [await self._inspect_job(job, current, "status", 0) for job in existing]
                for job in existing:
                    if job.task.done():
                        job.announced = True
                return {"tasks": states}
            if action is not None or any(job and (job.call_id != context.call_id
                                                  or not job.call.get("synchronous")) for job in existing):
                raise ValueError("Task name already used. Collect results by task_name.")
        calls = [await self._prepare_call(task, owner, current, catalog, action) for task in tasks]
        batch = self._check_batch(calls, owner, current)
        if action is None:
            return await self._run_synchronous(calls, context, current, batch, existing)
        if notify_when == "all":
            # Nested submissions share a budget, but not each other's completion condition.
            group = uuid4().hex
            for call in calls:
                call["notification_group"] = group
        return self._start_background(calls, context, current)

    @staticmethod
    def _assigned_paths(provider, access, paths, catalog, current):
        if access not in catalog.get(provider, ()):
            raise ValueError("Assignee or access unavailable. Refresh list_agents.")
        if access == "read_only":
            if paths:
                raise ValueError("read_only tasks cannot claim files")
            return []
        paths = normalize_write_paths(paths)
        if current.write_paths is not None and not set(paths).issubset(current.write_paths):
            raise ValueError("Write paths must be within your assigned files")
        return paths

    def _checked_model(self, provider, requested, requires):
        model = self.engine._resolve_worker_model(provider, requested)
        if requires and not set(requires).issubset(self.engine.runtime.delegation_tools_for(provider)):
            raise ValueError("Assignee lacks required tools. Supply the inputs or report the limitation.")
        return model

    async def _prepare_call(self, task, owner, current, catalog, action):
        if " ".join(task["message"].split()) in current.objectives:
            raise ValueError("Cannot delegate an ancestor's task unchanged")
        paths = self._assigned_paths(task["assignee"], task["access"], task.get("write_paths", []), catalog, current)
        inherited_tools = []
        review_paths = task.get("review_paths")
        requested_model = task.get("model")
        if previous := task.get("retry_of"):
            prior = self.jobs.get((*owner, previous))
            if (action != "start" or prior is None or prior.cancelling
                    or prior.call["access"] != task["access"]
                    or set(prior.call["write_paths"]) != set(paths)
                    or (await self._inspect_job(prior, current, "status", 0))["status"] != "failed"):
                raise ValueError("retry_of must reference your failed job with the same access and files")
            inherited_tools = prior.call["requires"]
            if prior.call.get("review_paths"):
                review_paths = review_paths or prior.call["review_paths"]
                if set(review_paths) != set(prior.call["review_paths"]):
                    raise ValueError("A retry must keep the same review paths")
            if requested_model is None and prior.call["provider"] == task["assignee"]:
                requested_model = prior.call.get("model")
        requires = task.get("requires", inherited_tools)
        if review_paths:
            if self.scope or task["access"] != "read_only" or "read_files" not in requires:
                raise ValueError("review_paths requires a top-level read_only task with read_files")
            review_paths = normalize_write_paths(review_paths)
        model = self._checked_model(task["assignee"], requested_model, requires)
        if (previous and is_free_worker(prior.call["provider"], prior.call.get("model"))
                and not is_free_worker(task["assignee"], model)):
            raise ValueError("A free OpenRouter task cannot be retried on a paid route.")
        return {
            "provider": task["assignee"], "selection_reason": task["reason"],
            **({"model": model} if model else {}),
            "write_paths": paths, "claim_id": uuid4().hex,
            "requires": requires,
            **({"review_paths": review_paths} if review_paths else {}),
            **({"retry_of": previous} if previous else {}),
            **{k: task[k] for k in ("task_name", "message", "access", "timeout_seconds")},
        }

    def _check_batch(self, calls, owner, current):
        # Check the whole batch before reservations, including work restored after restart.
        # A finished task may have different inputs now. Never cache by prompt alone.
        active = {work_key(owner, job.call): name for (thread, turn, name), job in self.jobs.items()
                  if (thread, turn) == owner and not job.task.done()}
        batch = {}
        for call in calls:
            key = work_key(owner, call)
            if key in batch:
                raise ValueError(f"Duplicate of {batch[key]} in this batch. Submit it only once.")
            if key in active:
                raise ValueError(f"Already running. Collect {active[key]} with action=result.")
            if key in self.synchronous:
                raise ValueError(f"Already running in a synchronous batch. Await {self.synchronous[key]}.")
            batch[key] = call["task_name"]
        # A retry lookup above can yield. Check the shared count just before admission.
        remaining = current.budget.remaining
        if remaining is not None and len(calls) > remaining:
            raise ValueError(f"Batch limit exceeded: {remaining} tasks remaining including descendants. "
                             "No tasks started. See /multi for this project's setting.")
        return batch

    async def _run_synchronous(self, calls, context, current, batch, existing):
        # Older clients expect ordered, joint trial results.
        owner = (context.thread_id, context.turn_id)
        with claim_writes(self.project_path, calls, current):
            current.budget.count(len(calls))
            self.synchronous.update(batch)
            try:
                raw, outcome = await self._execute(calls, context, current)
                # Legacy synchronous callers still receive ordered trial
                # results. Bind oversized edits for the same review/apply
                # path as background jobs, without dispatching again.
                for index, item in enumerate(outcome["results"]):
                    original = raw["results"][index]
                    if not original.get("patch_ref") or not item.get("patch"):
                        continue
                    job = existing[index]
                    if not job:
                        future = asyncio.get_running_loop().create_future()
                        future.set_result(({"results": [original]}, {
                            "success": True, "results": [item],
                            "integration": {"status": "needs_validation"},
                        }))
                        call = dict(calls[index], synchronous=True)
                        job = DispatchJob(context.call_id, call, future, announced=True)
                        self.jobs[(*owner, item["task_name"])] = job
                    outcome["results"][index] = job.offer_patch(item)
                return outcome
            finally:
                for key in batch:
                    del self.synchronous[key]

    def _start_background(self, calls, context, current):
        # Reserve the entire batch before scheduling. Each completion releases
        # its own files, including cancellation before the coroutine starts.
        with ExitStack() as rollback:
            claims = []
            for call in calls:
                claim = ExitStack()
                claim.enter_context(claim_writes(self.project_path, [call], current))
                rollback.callback(claim.close)
                claims.append(claim)
            with Session(self.engine.bind) as session:
                reserve_jobs(session, self.project.id, self.project_path, context, current, calls)
            current.budget.count(len(calls))
            for index, (call, claim) in enumerate(zip(calls, claims)):
                self._schedule(call, context, current, claim, index)
            rollback.pop_all()
        return {"tasks": [{"task_name": call["task_name"], "status": "running",
                           **({"model": call["model"]} if call.get("model") else {})}
                          for call in calls]}

    def _bind_recovery(self, recovery: DispatchRecovery):
        with Session(self.engine.bind) as session:
            jobs = recovery_jobs(session, self.project.id, self.project_path, recovery, self.scope, self.budget)
        recovery.prompt = ("\n\n[MAC] Recheck all unfinished deliverables within your assignment. "
                           "Consider whole deliverables for parallel work before splitting one.")
        if not jobs:
            return
        scope = self.scope
        recovery.prompt += recovery_job_prompt(
            [row for row, _ in jobs], fresh_copy=scope is not None and not (scope.snapshot and scope.snapshot.reopened)
        )

        def restore(context: ToolContext):
            for index, (row, current) in enumerate(jobs):
                call = restored_call(row)
                error = row.result.get("error") or row.latest_message
                if restartable(row):
                    try:
                        self._resume(row, call, current, context, index)
                        continue
                    except ValueError as exc:
                        error = str(exc)
                key = (context.thread_id, context.turn_id, row.task_name)
                self.jobs[key] = finished_job(row, call, context.call_id, error)

        recovery.restore = restore

    def _resume(self, row: AgentSession, call: dict, current: DispatchScope, context: ToolContext, index: int):
        data = row.result
        renewed = restart_dispatch_budget(data["resume"], call["timeout_seconds"], self.limit, current.deadline)
        catalog = self.engine._delegation_catalog(self.project.id, context, current)
        call["write_paths"] = self._assigned_paths(row.provider, row.access, call["write_paths"], catalog, current)
        profile = self.engine.runtime.provider_profiles().get(row.provider) or {}
        # A CLI may report a fixed default but accept no model argument.
        # Check that default without forging an explicit selection.
        if call.get("model") and not profile.get("models"):
            if call["model"] != worker_model(row.provider, profile, self.engine.settings):
                raise ValueError("原子任务的默认模型已变化")
            call.pop("model")
        self._checked_model(row.provider, call.get("model"), call["requires"])
        if row.native_session_id and not self.engine.runtime.can_resume_worker(row.provider):
            raise ValueError("原执行者已不支持恢复该会话")
        if data.get("cloud") and data["cloud"] != billing_cloud(
            self.engine.settings, row.provider, profile={**profile, "model": data.get("model")}
        ):
            raise ValueError("原子任务的云渠道已变化")
        with ExitStack() as claim:
            claim.enter_context(claim_writes(self.project_path, [call], current))
            with Session(self.engine.bind) as writer:
                claim_interruption(writer, row, call, renewed)
            self._schedule(call, context, current, claim.pop_all(), index)

    async def delegate(self, arguments, context):
        reply = await self._dispatch(arguments, context)
        if arguments.get("action") == "start":
            reply["completion_delivery"] = "active_turn" if self._recipient() else "next_mcp_reply"
        return {**reply, **self._notices(context)}

    def bind(self, recovery: DispatchRecovery | None = None) -> list[DynamicTool]:
        scope = self.scope
        if recovery:
            self._bind_recovery(recovery)
        tools = [
            DynamicTool("list_agents", "List teammates, access, local tools ([] means text only), environment hints "
                        "and recent outcomes. PATH checks do not guarantee execution. "
                        "Use the user's specified assignee without substitution. Otherwise choose "
                        "an available assignee before calling delegate_tasks.",
                        {"type": "object", "properties": {}, "additionalProperties": False},
                        self.roster, mcp_only=True),
            DynamicTool("delegate_tasks", "Use action=start with one or more tasks to run in the background. "
                        "Each top-level batch shares its limit with descendants. Check list_agents for "
                        "remaining_tasks_in_batch (null means unlimited). Independent batches can overlap. "
                        "Completion notices arrive in the active turn or on the next MAC reply as indicated. "
                        "Use notify_when=all for a shared dependency. Check individual results before continuing. "
                        "Work in parallel without polling. Group ready results with action=result and task_names. "
                        "Use action=status, result or cancel with one task_name from this caller. "
                        "For patch_chunk, read each next_patch_offset with action=result, task_name and "
                        "patch_offset until null. "
                        "After reviewing the complete diff, use action=apply with task_name and patch_id if provided. "
                        "It confirms application, not tests. Never echo the diff into a command. "
                        "Only on explicit user request, the project lead may undo a MAC-applied patch in this "
                        "session across turns. Use undo_preview with task_name, check changed_files, then undo "
                        "with task_name and the returned patch_id. Stop on conflict. "
                        "When retrying a failed job, link the new task with retry_of. "
                        "Only result accepts wait_seconds (0–30, default 0). Collect before finishing "
                        "or outstanding tasks are cancelled. Omitting action waits for the whole batch. "
                        + _DELEGATION_VALUE + "The same criteria apply at every level within scope. "
                        "Specify access. Use disjoint writes. "
                        "Writes need exact write_paths and return an unapplied patch. Check integration "
                        "and test combined changes. No automatic reassignment.",
                        self.schema, self.delegate, mcp_only=True),
        ]
        if scope and scope.read_files and scope.snapshot:
            async def read_file(arguments, context):
                self.engine._delegation_catalog(self.project.id, context, scope)
                try:
                    result = await scope.snapshot.read_file(**arguments)
                    return {**result, **self._notices(context)}
                except OSError as exc:
                    raise ValueError("File missing or unsafe in private copy") from exc

            tools.append(DynamicTool(
                "read_file", "Read a UTF-8 file from the private Git snapshot, including edits. "
                "Use a project-relative path. Continue at next_offset until null.",
                {"type": "object", "additionalProperties": False, "required": ["path"],
                 "properties": {"path": {"type": "string", "minLength": 1, "maxLength": 4096},
                                "offset": {"type": "integer", "minimum": 0}}},
                read_file, mcp_only=True))
        if scope and scope.verify_shell and scope.snapshot:
            from mac_system.agents.verification_shell import verify_shell

            async def verify(arguments, context):
                try:
                    self.engine._delegation_catalog(self.project.id, context, scope)
                    result = await verify_shell(scope.snapshot.path, arguments["command"], scope.deadline - monotonic())
                except Exception:
                    if scope.learn_environment:
                        scope.verification_counts["errors"] += 1
                    raise
                if scope.learn_environment:
                    scope.verification_counts["passed" if result["exit_code"] == 0 else "failed"] += 1
                    missing = environment_doctor.missing_dependency(arguments["command"], result)
                    if missing:
                        scope.missing_dependencies.add(missing)
                return {**result, **self._notices(context)}

            tools.append(DynamicTool(
                "verify_shell", "Run an offline shell command in the read-only private snapshot, including "
                "your current edits. Only $TMPDIR is writable and is discarded after each command. "
                "Use python3 for Python checks. Inspect exit_code and output.",
                {"type": "object", "additionalProperties": False, "required": ["command"],
                 "properties": {"command": {"type": "string", "minLength": 1, "maxLength": 16384}}},
                verify, mcp_only=True))
        if scope and scope.write_paths and scope.snapshot:
            def write_file(arguments, context):
                self.engine._delegation_catalog(self.project.id, context, scope)
                try:
                    return {**scope.snapshot.write_file(**arguments), **self._notices(context)}
                except OSError as exc:
                    raise ValueError("File missing or unsafe in private copy") from exc

            tools.append(DynamicTool(
                "write_file", "Write UTF-8 content to one assigned file in your private copy. "
                "Supply old_text to replace one exact match instead of overwriting the file.",
                {"type": "object", "additionalProperties": False, "required": ["path", "content"],
                 "properties": {"path": {"type": "string", "enum": list(scope.write_paths)},
                                "content": {"type": "string", "maxLength": 65536},
                                "old_text": {"type": "string", "minLength": 1, "maxLength": 65536}}},
                write_file, mcp_only=True))
        return tools
