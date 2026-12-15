#!/usr/bin/env python3
"""Track a deployed MAC change through runtime checks and observed UI evidence."""

import argparse
from datetime import datetime, timezone
import fcntl
import json
import os
from pathlib import Path
import re
import subprocess
from tempfile import TemporaryDirectory
from urllib.request import ProxyHandler, build_opener
from uuid import uuid4

try:
    import tomllib
except ModuleNotFoundError:  # Python 3.10
    import tomli as tomllib

import psutil
from sqlalchemy import inspect
from sqlmodel import Session, select

from mac_system.core.deployment_acceptance import DEFAULT_UI, UI_CHECKS, publish_deployment
from mac_system.models import DeploymentAcceptance, NotificationOutbox, Project, ProjectOwnerReview
from run_daily_documentation_audit import ROOT, load, model_call, save


STATE = ROOT / ".mac" / "delivery-acceptance"
GROUPS = ("maintenance_launch", "long_conversation_maintenance")
DEPLOYED = {"service_verified_pending_feishu", "restarted_pending_acceptance"}
HANDOFF_ID = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,95}")
AGENT_LEASE_SECONDS = 600  # Longer than the existing model runner's 240-second timeout.
AGENT_MAX_ATTEMPTS = 2
AGENT_SCHEMA = {
    "type": "object", "additionalProperties": False,
    "required": ["claim_id", "checks"],
    "properties": {
        "claim_id": {"type": "string"},
        "checks": {"type": "array", "items": {
            "type": "object", "additionalProperties": False, "required": ["name", "next_action"],
            "properties": {"name": {"type": "string", "enum": list(UI_CHECKS)},
                           "next_action": {"type": "string"}},
        }},
    },
}


def database_snapshot(session, project_id, operation, notice_id=None):
    notice = session.exec(
        select(NotificationOutbox.id, NotificationOutbox.status, NotificationOutbox.provider_message_id)
        .where(
            NotificationOutbox.project_id == project_id,
            NotificationOutbox.intent_type == "maintenance",
            (NotificationOutbox.id == notice_id) | NotificationOutbox.dedupe_key.in_(
                (f"maintenance:{operation}:restored", f"maintenance:{operation}:keepalive-restored")
            ),
        )
        .order_by((NotificationOutbox.id == notice_id).desc(), NotificationOutbox.created_at.desc())
    ).first()
    review = session.exec(
        select(ProjectOwnerReview.status, ProjectOwnerReview.outcome)
        .where(ProjectOwnerReview.project_id == project_id,
               ProjectOwnerReview.request_item_id == f"maintenance:{operation}:acceptance")
        .order_by(ProjectOwnerReview.created_at.desc())
    ).first()
    return dict(notice._mapping) if notice else None, dict(review._mapping) if review else None


def listener_identity():
    listener = subprocess.run(
        ["/usr/sbin/lsof", "-nP", "-tiTCP:18080", "-sTCP:LISTEN"],
        capture_output=True, text=True, timeout=5,
    )
    pid = listener.stdout.strip()
    if listener.returncode != 0 or not pid.isdecimal():
        return None, None
    return int(pid), psutil.Process(int(pid)).create_time()


def observe_runtime():
    opener = build_opener(ProxyHandler({}))
    result = {"sampled_at": datetime.now(timezone.utc).isoformat(), "health_ok": False,
              "admin_http": None, "feishu_ws": {}, "listener_pid": None, "listener_started_at": None,
              "runtime_version": None}
    try:
        before = listener_identity()
        with opener.open("http://127.0.0.1:18080/health", timeout=4) as response:
            health = json.load(response)
        result.update(health_ok=health["status"] == "ok", feishu_ws=health.get("feishu_ws", {}),
                      runtime_version=health.get("runtime_version"))
        with opener.open("http://127.0.0.1:18080/admin/projects", timeout=4) as response:
            result["admin_http"] = response.status
        if before == listener_identity():
            result["listener_pid"], result["listener_started_at"] = before
    except (OSError, ValueError, KeyError, subprocess.TimeoutExpired, psutil.Error) as error:
        result["error_type"] = type(error).__name__
    return result


def runtime_version_check(deployment, runtime):
    expected = deployment.get("runtime_version")
    observed = runtime.get("runtime_version")
    if not expected:
        status = "expected_missing"
    elif not observed:
        status = "observed_missing"
    else:
        status = "matched" if expected == observed else "mismatch"
    return {"expected": expected, "observed": observed, "status": status}


def check_runtime(deployment, runtime):
    expected_pid = deployment.get("server_pid")
    expected_start = deployment.get("server_started_at")
    matched = (expected_pid is not None and expected_pid == runtime["listener_pid"]
               and expected_start is not None and expected_start == runtime.get("listener_started_at"))
    version = runtime_version_check(deployment, runtime)
    sockets = runtime["feishu_ws"]
    runtime_passed = (runtime["health_ok"] and runtime["admin_http"] == 200
                      and matched and version["status"] == "matched"
                      and bool(sockets) and all(value == "connected" for value in sockets.values()))
    return {**runtime, "status": "passed" if runtime_passed else "unverified",
            "expected_pid_matches": matched if expected_pid else None, "runtime_version_check": version}


def build_report(project_id, deployment, notice, review, runtime, observations, previous):
    if previous.get("deployment") != deployment:
        previous = {}
    if runtime is None:
        # The completed report is historical evidence. Older completions did not check a version.
        t4 = previous["t4"].copy()
        if "runtime_version_check" not in t4:
            t4["runtime_version_check"] = runtime_version_check(deployment, t4)
    else:
        t4 = check_runtime(deployment, runtime)
    required = deployment["required_ui"]
    t5 = {name: observations.get(name, {"status": "pending"}) for name in required}
    receipt = bool(notice and notice["status"] == "sent" and notice["provider_message_id"])
    delivery = {"status": "sent_with_receipt" if receipt else (notice["status"] if notice else "unverified")}
    if notice:
        delivery.update(notice_id=notice["id"], provider_message_id=notice["provider_message_id"])
    if t4["status"] != "passed":
        status = "runtime_unverified"
    elif any(check["status"] == "failed" for check in t5.values()):
        status = "ui_failed"
    elif any(check["status"] != "passed" for check in t5.values()):
        status = "pending_real_ui"
    else:
        status = "passed"
    report = {"project_id": project_id, "deployment": deployment, "status": status, "t4": t4,
              "delivery": delivery, "owner_review": review, "t5": t5}
    if t4["status"] != "passed":
        previous_t4 = previous.get("t4", {})
        last_passed = previous_t4 if previous_t4.get("status") == "passed" else previous.get("last_passed_t4")
        if last_passed:
            report["last_passed_t4"] = last_passed
    return report


def agent_report(agent):
    if "assessment" in agent:
        # The first pilot response included a free-text summary. Keep the raw
        # receipt in SQLite and use structured deployment facts in reports.
        return {**agent, "assessment": {"checks": agent["assessment"]["checks"]}}
    return agent


def collect(root, state_dir, binding, bind, runtime=None):
    project_id = binding["project_id"]
    operations = state_dir / "operations"
    reports = {}
    with Session(bind) as session:
        rows = {}
        if inspect(bind).has_table(DeploymentAcceptance.__tablename__):
            rows = {row.operation_id: row for row in session.exec(
                select(DeploymentAcceptance).where(DeploymentAcceptance.project_id == project_id)
            )}
        candidates = {
            operation: (row.deployment, *database_snapshot(session, project_id, operation))
            for operation, row in rows.items()
        }
        if "discover_from" in binding:
            candidates.update(legacy_candidates(root, operations, binding, session, candidates))
        for operation, (deployment, notice, review) in sorted(candidates.items()):
            directory = operations / operation
            path = directory / "report.json"
            row = rows.get(operation)
            if row is not None:
                previous = {**row.result, "deployment": deployment} if row.result else {}
                observations = row.observations
            else:
                projected = load(path)
                previous = projected if projected.get("project_id") == project_id else {}
                observations = load(directory / "ui-observations.json")
            sample = None
            if (previous.get("deployment") != deployment or previous.get("status") != "passed"
                    or previous.get("t5") != observations):
                if runtime is None:
                    runtime = observe_runtime()
                sample = runtime
            report = build_report(project_id, deployment, notice, review, sample, observations, previous)
            if row is not None:
                result = {key: report[key] for key in ("status", "t4", "t5", "last_passed_t4") if key in report}
                if "agent" in row.result:
                    result["agent"] = row.result["agent"]
                    report["agent"] = agent_report(result["agent"])
                if row.result != result:
                    row.result = result
                    session.commit()
                try:
                    projected = load(path)
                except json.JSONDecodeError:
                    projected = {}
            if report != projected:
                directory.mkdir(parents=True, exist_ok=True)
                save(path, report)
            reports[operation] = report["status"]
    return reports


def legacy_candidates(root, operations, binding, session, existing):
    project_id = binding["project_id"]
    cutoff = datetime.fromisoformat(binding["discover_from"]).timestamp()
    candidates = {}
    for group in GROUPS:
        for path in (root / ".mac" / group).glob("*/status.json"):
            operation = path.parent.name
            if operation in existing or path.stat().st_mtime < cutoff:
                continue
            status = load(path)
            if "acceptance_handoff" in status or status.get("stage") not in DEPLOYED:
                continue
            notice, review = database_snapshot(session, project_id, operation, status.get("notice_id"))
            if not notice:
                continue
            deployment = {
                "record": path.relative_to(root).as_posix(), "stage": status["stage"],
                "server_pid": status.get("server_pid"), "maintenance": True,
                "required_ui": binding.get("required_ui", {}).get(operation, list(DEFAULT_UI)),
            }
            candidates[operation] = (deployment, notice, review)
    for path in operations.glob("*/deployment.json"):
        if path.parent.name not in existing and path.parent.name not in candidates:
            candidates[path.parent.name] = (load(path), None, None)
    return candidates


def project_scope(project_id, legacy_binding):
    if not HANDOFF_ID.fullmatch(project_id):
        raise ValueError("invalid project ID")
    if project_id == legacy_binding.get("project_id"):
        return STATE, legacy_binding
    return STATE / "projects" / project_id, {"project_id": project_id}


def collect_all(legacy_binding, bind):
    legacy_project = legacy_binding.get("project_id")
    projects = {legacy_project} if legacy_project else set()
    if inspect(bind).has_table(DeploymentAcceptance.__tablename__):
        with Session(bind) as session:
            projects.update(session.exec(select(DeploymentAcceptance.project_id).distinct()))
    results = {}
    for project_id in sorted(projects):
        try:
            directory, binding = project_scope(project_id, legacy_binding)
            results[project_id] = {"operations": collect(ROOT, directory, binding, bind)}
        except Exception as error:
            results[project_id] = {"error_type": type(error).__name__}
    return {
        "status": "failed" if any("error_type" in value for value in results.values()) else "checked",
        "operations": results.get(legacy_project, {}).get("operations", {}),
        "projects": results,
    }


def claim_agent_check(bind, projects):
    """Claim one freshly checked SQLite handoff while holding the scheduler lock."""
    now = datetime.now(timezone.utc)
    with Session(bind) as session:
        for project_id, project in projects.items():
            for operation, status in project.get("operations", {}).items():
                if status != "pending_real_ui":
                    continue
                row = session.get(DeploymentAcceptance, (project_id, operation))
                if row is None:
                    continue
                previous = row.result.get("agent", {})
                state = previous.get("status")
                if state in {"reported", "stale"}:
                    continue
                if state == "running":
                    age = (now - datetime.fromisoformat(previous["claimed_at"])).total_seconds()
                    if age < AGENT_LEASE_SECONDS:
                        continue
                    row.result = {**row.result, "agent": {
                        **previous, "status": "failed", "error_type": "ClaimExpired",
                        "finished_at": now.isoformat(),
                    }}
                    session.commit()
                attempts = previous.get("attempts", 0)
                if attempts >= AGENT_MAX_ATTEMPTS:
                    continue
                deployment = row.deployment
                checks = {name: row.result["t5"][name]["status"] for name in deployment["required_ui"]}
                claim = {"status": "running", "claim_id": uuid4().hex, "attempts": attempts + 1,
                         "claimed_at": now.isoformat(), "role": "delivery_acceptance",
                         "provider": "codex", "checks_at_claim": checks}
                row.result = {**row.result, "agent": claim}
                session.commit()
                return {"project_id": project_id, "operation_id": operation, "claim_id": claim["claim_id"],
                        "runtime_version_check": "matched", "t4_status": "passed",
                        "t5_status_by_check": checks, "feishu_ui_access": "unavailable_to_scheduled_agent"}
    return None


def assess_handoff(handoff):
    role_file = ROOT / "agent_roles" / "delivery_acceptance.toml"
    with role_file.open("rb") as stream:
        role = tomllib.load(stream)["developer_instructions"]
    prompt = role + """
This is an automated, evidence-only deployment handoff. The supplied JSON is the
complete authorized snapshot. Use it in place of the interactive status command.
You have no Feishu UI access and must take no external action. Summarize what the
snapshot leaves to verify by returning a specific next step or access blocker
for each listed T5 check. Preserve recorded UI statuses. Echo claim_id in its
own field. Keep identifiers and version details out of the action text. Write
short, plain Chinese text without links or Markdown. Return the JSON only.
"""
    with TemporaryDirectory(prefix="mac-acceptance-") as directory:
        result = model_call(Path(directory), prompt, handoff, AGENT_SCHEMA, "acceptance")
    fields = result["checks"]
    names = {field["name"] for field in fields}
    if (result["claim_id"] != handoff["claim_id"] or names != set(handoff["t5_status_by_check"])
            or len(fields) != len(names)
            or any(not 0 < len(field["next_action"].strip()) <= 300 for field in fields)):
        raise ValueError("invalid acceptance agent receipt")
    return {"checks": fields}


def run_agent_check(bind, lock, legacy_binding, handoff):
    # Release the scheduler lock during the model run so that observe and status can proceed.
    fcntl.flock(lock, fcntl.LOCK_UN)
    runtime = None
    try:
        assessment = assess_handoff(handoff)
        received_at = datetime.now(timezone.utc).isoformat()
        runtime = observe_runtime()
        outcome = {"status": "reported", "received_at": received_at, "assessment": assessment}
    except (OSError, RuntimeError, ValueError, KeyError, TypeError, AttributeError,
            subprocess.TimeoutExpired) as error:
        outcome = {"status": "failed", "error_type": type(error).__name__}
    finally:
        fcntl.flock(lock, fcntl.LOCK_EX)

    project_id, operation = handoff["project_id"], handoff["operation_id"]
    with Session(bind) as session:
        row = session.get(DeploymentAcceptance, (project_id, operation))
        if row is None or row.result.get("agent", {}).get("claim_id") != handoff["claim_id"]:
            return
        if runtime is not None and check_runtime(row.deployment, runtime)["status"] != "passed":
            outcome["status"] = "stale"
        agent = {**row.result["agent"], **outcome, "finished_at": datetime.now(timezone.utc).isoformat()}
        row.result = {**row.result, "agent": agent}
        session.commit()
    directory, binding = project_scope(project_id, legacy_binding)
    collect(ROOT, directory, binding, bind, runtime=runtime)
    return {"project_id": project_id, "operation_id": operation, "status": agent["status"],
            "claim_id": agent["claim_id"]}


def register_deployment(bind, project_id, directory, legacy, args):
    record = (ROOT / args.deployment_evidence).resolve()
    if not record.is_relative_to(ROOT) or not record.is_file():
        raise ValueError("deployment evidence must be an existing file in the repository")
    if args.server_pid <= 0 or not 0 < args.server_started_at < float("inf"):
        raise ValueError("provide the PID and creation time of the deployed process")
    if not re.fullmatch(r"sha256:[0-9a-f]{64}", args.runtime_version):
        raise ValueError("provide the expected sha256 runtime version from the deployment evidence")
    deployment = {
        "record": record.relative_to(ROOT).as_posix(), "stage": "registered_after_deploy",
        "server_pid": args.server_pid, "server_started_at": args.server_started_at,
        "runtime_version": args.runtime_version, "maintenance": False,
        "required_ui": list(dict.fromkeys(args.ui)),
    }
    if legacy:
        report = load(directory / "report.json")
        if report.get("project_id") == project_id and report["deployment"].get("maintenance"):
            raise ValueError("a maintenance deployment already uses this operation ID")
        existing = load(directory / "deployment.json")
        if existing:
            if existing != deployment:
                raise ValueError("the operation ID is already bound to different evidence")
            return
    publish_deployment(bind, project_id, args.operation, deployment)


def record_observation(session, row, project_id, directory, legacy, args):
    report = load(directory / "report.json") if row is None and legacy else {}
    if row is None and report.get("project_id") != project_id:
        raise ValueError("the operation does not belong to this project")
    deployment = row.deployment if row is not None else report["deployment"]
    if args.check not in deployment["required_ui"]:
        raise ValueError("the UI check is not required for this tracked operation")
    evidence = args.evidence.strip()
    if not evidence:
        raise ValueError("provide the actual UI observation")
    if args.status != "blocked":
        current = check_runtime(deployment, observe_runtime())
        if not current["expected_pid_matches"] or not current["health_ok"]:
            raise ValueError("the deployed instance is no longer verifiable; record a blocker")
        version_status = current["runtime_version_check"]["status"]
        if version_status != "matched":
            raise ValueError(f"the deployed runtime version is unverified ({version_status}); record a blocker")
    observation = {"status": args.status, "evidence": evidence,
                   "observed_at": datetime.now(timezone.utc).isoformat()}
    if row is not None:
        row.observations = {**row.observations, args.check: observation}
        session.commit()
    else:
        path = directory / "ui-observations.json"
        save(path, {**load(path), args.check: observation})


def project_status(session, has_table, directory, project_id, operation, legacy):
    if operation:
        row = session.get(DeploymentAcceptance, (project_id, operation)) if has_table else None
        if row is not None:
            notice, review = database_snapshot(session, project_id, operation)
            result = row.result.copy()
            if "agent" in result:
                result["agent"] = agent_report(result["agent"])
            return {"project_id": project_id, "operation_id": operation, "deployment": row.deployment,
                    "status": "pending_runtime", **result, "observations": row.observations,
                    "notice": notice, "owner_review": review}
        report = load(directory / "operations" / operation / "report.json") if legacy else {}
        if report.get("project_id") == project_id:
            return {**report, "operation_id": operation}
        raise ValueError("the operation does not belong to this project")
    operations = {}
    if legacy:
        for path in (directory / "operations").glob("*/report.json"):
            report = load(path)
            if report.get("project_id") == project_id:
                operations[path.parent.name] = report["status"]
    if has_table:
        for row in session.exec(select(DeploymentAcceptance).where(
            DeploymentAcceptance.project_id == project_id
        )):
            operations[row.operation_id] = row.result.get("status", "pending_runtime")
    return {"project_id": project_id, "operations": dict(sorted(operations.items()))}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="action")
    register = commands.add_parser("register", help="hand off a confirmed deployment to independent acceptance")
    register.add_argument("operation")
    register.add_argument("--deployment-evidence", required=True, help="repository-relative deployment record")
    register.add_argument("--server-pid", type=int, required=True)
    register.add_argument("--server-started-at", type=float, required=True, help="process creation time in Unix seconds")
    register.add_argument("--runtime-version", required=True, help="expected source fingerprint from the deployment evidence")
    register.add_argument("--ui", nargs="+", choices=UI_CHECKS, default=list(DEFAULT_UI))
    observe = commands.add_parser("observe", help="record an observation from the real Feishu interface")
    observe.add_argument("operation")
    observe.add_argument("check", choices=UI_CHECKS)
    observe.add_argument("status", choices=("passed", "failed", "blocked"))
    observe.add_argument("--evidence", required=True, help="observed action, result, interface and card reference")
    status = commands.add_parser("status", help="read one project's acceptance records")
    status.add_argument("operation", nargs="?")
    for command in (register, observe, status):
        command.add_argument("--project", help="MAC project ID (defaults to the legacy binding)")
    args = parser.parse_args()
    if args.action and args.operation is not None and not HANDOFF_ID.fullmatch(args.operation):
        parser.error("invalid operation ID")
    os.umask(0o077)
    os.chdir(ROOT)
    # Use the same configured database as the deployment producer.
    from mac_system.database import _engine

    STATE.mkdir(parents=True, exist_ok=True)
    with (STATE / "lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        legacy_binding = load(STATE / "project.json")
        if args.action:
            project_id = args.project or legacy_binding.get("project_id")
            if not project_id:
                parser.error("supply --project when there is no legacy binding")
            try:
                result = run_project_action(_engine, project_id, legacy_binding, args)
            except ValueError as error:
                parser.error(str(error))
        else:
            result = collect_all(legacy_binding, _engine)
            save(STATE / "last_run.json", {**result, "finished_at": datetime.now(timezone.utc).isoformat()})
            # Legacy file-only records cannot enter the agent queue.
            if inspect(_engine).has_table(DeploymentAcceptance.__tablename__):
                handoff = claim_agent_check(_engine, result["projects"])
                if handoff is not None:
                    result["agent"] = run_agent_check(_engine, lock, legacy_binding, handoff)
        print(json.dumps(result, ensure_ascii=False))
        return int(result["status"] == "failed")


def run_project_action(bind, project_id, legacy_binding, args):
    directory, binding = project_scope(project_id, legacy_binding)
    legacy = "discover_from" in binding
    has_table = inspect(bind).has_table(DeploymentAcceptance.__tablename__)
    with Session(bind) as session:
        if session.get(Project, project_id) is None:
            raise ValueError("unknown MAC project")
        if args.action == "status":
            return {"status": "checked", **project_status(
                session, has_table, directory, project_id, args.operation, legacy,
            )}
        operation_dir = directory / "operations" / args.operation
        if args.action == "observe":
            row = session.get(DeploymentAcceptance, (project_id, args.operation)) if has_table else None
            record_observation(session, row, project_id, operation_dir, legacy, args)
    if args.action == "register":
        register_deployment(bind, project_id, operation_dir, legacy, args)
        return {"status": "registered", "project_id": project_id, "operation_id": args.operation}
    return {"status": "checked", "project_id": project_id, "operations": collect(ROOT, directory, binding, bind)}


if __name__ == "__main__":
    raise SystemExit(main())
