"""Drain an authorized deployment without killing the turn arranging it."""

import argparse
from datetime import datetime, timedelta
import fcntl
import json
import os
from pathlib import Path
import re
import signal
import subprocess
import tempfile
import time
from urllib.request import ProxyHandler, build_opener

import psutil
from sqlalchemy import MetaData, Table, or_
from sqlmodel import Session, select

from mac_system.agents.process_lifecycle import host_execution_has_exited
from mac_system.core.deployment_acceptance import DEFAULT_UI, UI_CHECKS, publish_deployment
from mac_system.core.project_service import NOTIFICATION_RETRY_MAX_AGE_SECONDS, ProjectService
from mac_system.feishu.card import build_content_card
from mac_system.models import (
    AgentSession,
    NotificationOutbox,
    Project,
    ProjectHistoryRound,
    ProjectOwnerReview,
    ProjectOwnerState,
    RootAgentSession,
)
from mac_system.runtime_version import source_version


def write_state(path, value):
    temporary = path.with_suffix(".tmp")
    with temporary.open("w", encoding="utf-8") as stream:
        os.chmod(temporary, 0o600)
        json.dump(value, stream, ensure_ascii=False, indent=2)
        stream.flush()
        os.fsync(stream.fileno())
    temporary.replace(path)


def defer_owners(bind, snapshot_path, *, project_id=None):
    """Save recovery data before borrowing the existing Owner switch."""
    with Session(bind) as session:
        session.connection().exec_driver_sql("BEGIN IMMEDIATE")
        reviews = select(ProjectOwnerReview).where(
            ProjectOwnerReview.status.in_(["pending", "running"])
        )
        projects = select(Project)
        if project_id is not None:
            reviews = reviews.where(ProjectOwnerReview.project_id == project_id)
            projects = projects.where(Project.id == project_id)
        review_ids = [row.id for row in session.exec(reviews).all()]
        if project_id is not None:
            root = session.exec(select(RootAgentSession).where(
                RootAgentSession.project_id == project_id
            )).first()
            if review_ids or (root and root.status in {"owner_reviewing", "waiting_user"}):
                return None
        marker = datetime.utcnow()
        snapshot = {
            "started_at": marker.isoformat(),
            "owner_deferred_at": marker.isoformat(),
            "owners": {},
            "review_ids": review_ids,
            "threads": {
                row.project_id: row.native_thread_id
                for row in session.exec(select(RootAgentSession)).all()
                if row.native_thread_id
            },
            "active_turns": {
                row.project_id: row.active_turn_id
                for row in session.exec(select(RootAgentSession)).all()
                if row.status not in {"idle", "failed"} and row.active_turn_id
            },
        }
        for project in session.exec(projects).all():
            owner = session.get(ProjectOwnerState, project.id)
            if owner is not None and not owner.enabled:
                continue
            snapshot["owners"][project.id] = (
                owner.model_dump(mode="json") if owner is not None else None
            )
        write_state(snapshot_path, snapshot)
        owner_table = Table(
            "project_owner_states", MetaData(), autoload_with=session.connection()
        )
        for deferred_id, original in snapshot["owners"].items():
            owner = session.get(ProjectOwnerState, deferred_id)
            if owner is None:
                values = ProjectOwnerState(
                    project_id=deferred_id, enabled=False, version=1, updated_at=marker
                ).model_dump()
                values.update({
                    field: "" for field in ("goal", "status_summary", "next_direction")
                    if field in owner_table.c
                })
                session.execute(owner_table.insert().values(**values))
                continue
            owner.enabled = False
            owner.version = int(original["version"]) + 1 if original else 1
            owner.updated_at = marker
            session.add(owner)
        session.commit()
    return snapshot


def owner_pause_time(snapshot):
    return datetime.fromisoformat(snapshot.get("owner_deferred_at", snapshot["started_at"]))


def restore_owners(bind, snapshot):
    """Compare-and-restore: never overwrite a human Owner switch change."""
    restored = set()
    marker = owner_pause_time(snapshot)
    with Session(bind) as session:
        session.connection().exec_driver_sql("BEGIN IMMEDIATE")
        for project_id, original in snapshot["owners"].items():
            owner = session.get(ProjectOwnerState, project_id)
            expected_version = int(original["version"]) + 1 if original else 1
            if owner is None:
                if original is None and session.get(Project, project_id) is not None:
                    restored.add(project_id)
                continue
            if (not owner.enabled and owner.updated_at == marker
                    and owner.version == expected_version):
                if original is None:
                    session.delete(owner)
                else:
                    for key, value in original.items():
                        if key in {"created_at", "updated_at"}:
                            value = datetime.fromisoformat(value)
                        setattr(owner, key, value)
                    session.add(owner)
                restored.add(project_id)
            elif original is not None and owner.model_dump(mode="json") == original:
                restored.add(project_id)
            elif owner.enabled:
                restored.add(project_id)
        session.commit()
    return restored


def restore_reviews(bind, snapshot, restored):
    """Requeue deferred reviews and rebuild only fully delivered reports."""
    marker = owner_pause_time(snapshot)
    with Session(bind) as session:
        service = ProjectService(session)
        reviews = session.exec(select(ProjectOwnerReview).where(
            (ProjectOwnerReview.id.in_(snapshot["review_ids"]))
            | (ProjectOwnerReview.created_at >= marker)
        )).all()
        candidates = session.exec(select(NotificationOutbox).where(
            NotificationOutbox.project_id.in_(restored),
            NotificationOutbox.intent_type == "report",
            NotificationOutbox.updated_at >= marker,
        )).all()
        turns = {
            (row.project_id, row.payload.get("subject_id")) for row in candidates
            if row.payload.get("subject_type") == "root_turn"
        }
        for project_id, turn_id in sorted(turns, key=lambda item: max(
            row.created_at for row in candidates
            if (row.project_id, row.payload.get("subject_id")) == item
        )):
            if not turn_id or not matches_latest_round(session, project_id, turn_id):
                continue
            rows = session.exec(select(NotificationOutbox).where(
                NotificationOutbox.project_id == project_id,
                NotificationOutbox.intent_type == "report",
                NotificationOutbox.payload["subject_id"].as_string() == turn_id,
            ).order_by(NotificationOutbox.created_at, NotificationOutbox.id)).all()
            if not report_delivered(rows):
                continue
            rows = latest_delivered_report_rows(rows)
            project = service.require_project(project_id)
            reset_at = (project.context or {}).get("runtime_reset_at")
            if reset_at and datetime.fromisoformat(reset_at) >= rows[0].created_at:
                continue
            if service.get_project_owner_review_by_request_item_id(
                project_id, f"report:{turn_id}"
            ) is not None:
                continue
            cards = [row.payload.get("card") or {} for row in rows]
            titles = [card.get("header", {}).get("title", {}).get("content", "")
                      for card in cards]
            pages = [re.search(r"（(\d+)/(\d+)）$", title) for title in titles]
            if any(pages):
                if not all(pages):
                    continue
                total = int(pages[0].group(2))
                if (any(int(page.group(2)) != total for page in pages)
                        or {int(page.group(1)) for page in pages} != set(range(1, total + 1))):
                    continue
                ordered = sorted(zip(rows, cards, titles, pages),
                                 key=lambda item: int(item[3].group(1)))
                rows, cards, titles, pages = map(list, zip(*ordered))
            parts = ["\n\n".join(
                str(element.get("content") or "")
                for element in card.get("body", {}).get("elements", [])
                if element.get("tag") == "markdown"
            ) for card in cards]
            if not all(titles) or not all(parts):
                continue
            title = re.sub(r"（\d+/\d+）$", "", titles[-1])
            history = service.record_project_history_report(
                project_id, native_turn_id=turn_id, title=title,
                content="\n\n".join(parts), report_ref=f"report:{turn_id}",
                report_status="failed" if rows[-1].payload.get("lifecycle_status") == "failed"
                else "completed",
            )
            service.ensure_project_owner_review_job(
                project_id, request_item_id=f"report:{turn_id}", native_turn_id=turn_id,
                title=title, content=history.report_content,
                user_request="\n".join(str(item.get("text") or "")
                                      for item in history.user_instructions),
                request_origin=history.request_origin,
                parent_decision_id=history.parent_decision_id,
                report_card={
                    "title": title, "content": parts[-1], "page": len(parts),
                    "total": len(parts), "color": cards[-1].get("header", {}).get("template", "blue"),
                    "projection_key": rows[-1].payload.get("projection_key"),
                    "message_id": rows[-1].provider_message_id,
                },
            )
        for review in reviews:
            if (review.project_id in restored and review.status == "superseded"
                    and service.is_project_owner_review_current(review.id)):
                project = service.get_project(review.project_id)
                reset_at = (project.context or {}).get("runtime_reset_at") if project else None
                if reset_at and datetime.fromisoformat(reset_at) >= review.created_at:
                    continue
                if service.get_project_decision_by_request_item_id(
                    review.project_id, review.request_item_id
                ) is not None:
                    continue
                if not matches_latest_round(session, review.project_id, review.native_turn_id):
                    continue
                review.status = "pending"
                review.last_error = None
                review.updated_at = datetime.utcnow()
                session.add(review)
        session.commit()


def disabled_deferred_owners(bind, snapshot):
    with Session(bind) as session:
        service = ProjectService(session)
        return sorted(project_id for project_id in snapshot["owners"]
                      if session.get(Project, project_id) is not None
                      and not service.is_project_owner_enabled(project_id))


def recover_owners(bind, snapshot):
    restored = restore_owners(bind, snapshot)
    restore_reviews(bind, snapshot, restored)
    return sorted(restored), disabled_deferred_owners(bind, snapshot)


def matches_latest_round(session, project_id, turn_id):
    root = session.exec(select(RootAgentSession).where(
        RootAgentSession.project_id == project_id
    )).first()
    history = session.get(ProjectHistoryRound, root.active_history_round_id) if (
        root and root.active_history_round_id
    ) else None
    if history is None:
        history = session.exec(select(ProjectHistoryRound).where(
            ProjectHistoryRound.project_id == project_id
        ).order_by(ProjectHistoryRound.sequence.desc())).first()
    return history is None or history.native_turn_id == turn_id


def thread_identities(bind):
    with Session(bind) as session:
        return {row.project_id: row.native_thread_id
                for row in session.exec(select(RootAgentSession)).all()}


def owner_report_refresh_key(row):
    kind, _, remainder = row.dedupe_key.partition(":")
    review_id, _, _ = remainder.partition(":")
    payload = row.payload or {}
    message_id = payload.get("update_message_id")
    projection_key = payload.get("projection_key")
    turn_id = payload.get("subject_id")
    if (kind != "project-owner-source-status" or row.intent_type != "report"
            or payload.get("subject_type") != "root_turn"
            or not all((review_id, message_id, projection_key, turn_id))):
        return None
    return (row.project_id, row.conversation_id, row.bot_account_id, row.recipient_type,
            row.recipient_id, review_id, turn_id, projection_key, message_id)


def current_report_deliveries(rows):
    """Discard terminal Owner status updates superseded on the same card."""
    completed = {}
    for row in sorted(rows, key=lambda item: item.created_at, reverse=True):
        payload = row.payload or {}
        if (row.status == "sent" and row.provider_message_id
                and row.provider_message_id == payload.get("update_message_id")
                and payload.get("lifecycle_status") == "completed"):
            key = owner_report_refresh_key(row)
            if key is not None:
                completed.setdefault(key, row.created_at)
        if row.status == "terminal_failed" and payload.get("lifecycle_status") == "owner_reviewing":
            successor = completed.get(owner_report_refresh_key(row))
            if successor is not None and successor > row.created_at:
                continue
        yield row


def latest_delivered_report_rows(rows):
    rows = list(current_report_deliveries(rows))
    if not rows or any(row.status != "sent" or not row.provider_message_id for row in rows):
        return []
    messages = {}
    pages = {}
    for row in sorted(rows, key=lambda item: (item.updated_at, item.created_at, item.id)):
        identity = (row.bot_account_id, row.recipient_type, row.recipient_id,
                    row.provider_message_id)
        page = re.search(r"（(\d+)/(\d+)）$", (row.payload.get("card") or {}).get(
            "header", {}
        ).get("title", {}).get("content", ""))
        pagination = page.groups() if page else None
        if identity in pages and pages[identity] != pagination:
            return []
        pages[identity] = pagination
        messages[identity] = row
    return list(messages.values())


def report_delivered(rows):
    rows = latest_delivered_report_rows(rows)
    if not rows:
        return False
    pages = [re.search(r"（(\d+)/(\d+)）$", (row.payload.get("card") or {}).get(
        "header", {}
    ).get("title", {}).get("content", "")) for row in rows]
    if not any(pages):
        return len(rows) == 1
    if not all(pages):
        return False
    total = int(pages[0].group(2))
    return (
        len(rows) == total
        and all(int(page.group(2)) == total for page in pages)
        and {int(page.group(1)) for page in pages} == set(range(1, total + 1))
    )


def drain_blockers(bind, snapshot=None):
    with Session(bind) as session:
        roots = session.exec(select(RootAgentSession).where(
            RootAgentSession.status.notin_(["idle", "failed"])
        )).all()
        projects = session.exec(select(Project).where(
            Project.execution_status.notin_(["idle", "failed", "completed", "cancelled"])
        )).all()
        agents = session.exec(select(AgentSession).where(
            AgentSession.status.in_(["pending", "running"])
        )).all()
        reviews = session.exec(select(ProjectOwnerReview).where(
            ProjectOwnerReview.status.in_(["pending", "running"])
        )).all()
        retry_cutoff = datetime.utcnow() - timedelta(seconds=NOTIFICATION_RETRY_MAX_AGE_SECONDS)
        sending = session.exec(select(NotificationOutbox).where(
            NotificationOutbox.status.in_(["pending", "sending"]),
            # Expired pending progress never returns to the dispatch loop.
            or_(
                NotificationOutbox.status == "sending",
                NotificationOutbox.intent_type != "progress",
                NotificationOutbox.updated_at >= retry_cutoff,
            ),
        )).all()
        blockers = {
            "roots": [row.project_id for row in roots],
            "projects": [row.id for row in projects],
            "agents": [row.id for row in agents],
            "reviews": [row.id for row in reviews],
            "sending": [row.id for row in sending],
        }
        if snapshot:
            witness = snapshot.get("background_execution")
            if witness is not None:
                blockers["background_execution"] = (
                    [] if not witness.get("unverifiable") and (
                        (witness.get("observers") and not witness["processes"]
                         and not witness["groups"])
                        or host_execution_has_exited(witness)
                    ) else ["still_running_or_unverifiable"]
                )
            marker = datetime.fromisoformat(snapshot.get("readiness_started_at", snapshot["started_at"]))
            notices = session.exec(select(NotificationOutbox).where(
                NotificationOutbox.created_at >= marker,
                NotificationOutbox.intent_type.in_(["report", "maintenance"]),
            )).all()
            blockers["undelivered"] = [
                row.id for row in current_report_deliveries(notices) if row.status != "sent"
            ]
            blockers["active_turn_reports"] = []
            for project_id, turn_id in snapshot.get("active_turns", {}).items():
                rows = session.exec(select(NotificationOutbox).where(
                    NotificationOutbox.project_id == project_id,
                    NotificationOutbox.intent_type == "report",
                    NotificationOutbox.payload["subject_id"].as_string() == turn_id,
                )).all()
                if not report_delivered(rows):
                    blockers["active_turn_reports"].append(turn_id)
        return blockers


def wait_for_drain(bind, timeout, quiet_seconds=30, *, snapshot=None, snapshot_path=None):
    deadline = time.monotonic() + timeout
    quiet_since = None
    while time.monotonic() < deadline:
        if snapshot and snapshot.get("background_execution") is not None:
            snapshot["background_execution"] = refresh_execution_witness(
                snapshot["background_execution"]
            )
            if snapshot_path is not None:
                write_state(snapshot_path, snapshot)
        blockers = drain_blockers(bind, snapshot)
        if any(blockers.values()):
            quiet_since = None
        elif quiet_since is None:
            quiet_since = time.monotonic()
        elif time.monotonic() - quiet_since >= quiet_seconds:
            return
        time.sleep(2)
    raise TimeoutError("Tasks did not drain; no service stop was requested")


def refresh_execution_witness(witness):
    if not witness or not witness.get("observers"):
        return witness
    identities = set()
    groups = set()
    processes = {}
    infrastructure = set()
    excluded = set()
    unverifiable = False
    for group in witness["groups"]:
        try:
            os.killpg(group, 0)
            groups.add(group)
        except ProcessLookupError:
            continue
        except PermissionError:
            groups.add(group)
            unverifiable = True
    # The service owns its whole process tree. SIGTERM triggers the service's
    # own graceful shutdown, which releases cached Project Lead runtimes and
    # their CLI children before the port drops, so tree members must not block
    # the drain: Project Lead runtimes (e.g. the Kimi CLI) stay alive across
    # turns by design and would otherwise self-lock every passive restart.
    # Only recorded identities that are NOT in the service tree (detached or
    # orphaned executions) and their groups keep blocking.
    service_tree = set()
    for identity in witness["observers"]:
        try:
            process = psutil.Process(identity["pid"])
            if process.create_time() != identity["created_at"]:
                unverifiable = True
                continue
            infrastructure.add(process.pid)
            children = {child.pid: child for child in process.children(recursive=True)}
            service_tree.add(process.pid)
            service_tree.update(children)
        except psutil.NoSuchProcess:
            unverifiable = True
        except (psutil.AccessDenied, PermissionError):
            unverifiable = True
    service_processes = []
    for identity in [*witness["processes"], *witness.get("service_processes", [])]:
        try:
            process = psutil.Process(identity["pid"])
            if process.create_time() != identity["created_at"]:
                continue
            if process.pid in service_tree:
                # Exempt it only for this check. A recorded child can detach
                # before the final check, including across a passive resume.
                service_processes.append(identity)
                continue
            processes[process.pid] = process
            processes.update({child.pid: child for child in process.children(recursive=True)})
        except psutil.NoSuchProcess:
            continue
        except (psutil.AccessDenied, PermissionError):
            identities.add((identity["pid"], identity["created_at"]))
            unverifiable = True
    for process in list(processes.values()):
        try:
            name = process.name()
            arguments = process.cmdline()
            tokens = {Path(argument).name for argument in arguments if "\n" not in argument}
            if name == "node_repl" or tokens & {"node_repl", "cua-repl.mjs"}:
                excluded.update([process.pid, *(child.pid for child in process.children(recursive=True))])
            elif ("app-server" in arguments or "--multiprocessing-fork" in arguments
                  or any(argument.startswith("from multiprocessing.resource_tracker import ")
                         for argument in arguments)):
                infrastructure.add(process.pid)
        except psutil.NoSuchProcess:
            continue
        except (psutil.AccessDenied, PermissionError):
            unverifiable = True
    infrastructure_groups = {os.getpgrp()}
    for process_id in infrastructure | excluded:
        try:
            infrastructure_groups.add(os.getpgid(process_id))
        except ProcessLookupError:
            continue
        except PermissionError:
            unverifiable = True
    for process_id, process in processes.items():
        if process_id in infrastructure | excluded:
            continue
        try:
            if process.status() == psutil.STATUS_ZOMBIE:
                continue
            identities.add((process.pid, process.create_time()))
            group = os.getpgid(process.pid)
            if group not in infrastructure_groups:
                groups.add(group)
        except (psutil.NoSuchProcess, ProcessLookupError):
            continue
        except (psutil.AccessDenied, PermissionError):
            unverifiable = True
    return {
        "processes": [{"pid": process_id, "created_at": created_at}
                      for process_id, created_at in sorted(identities)],
        **({"service_processes": service_processes} if service_processes else {}),
        "groups": sorted(groups), "observers": witness["observers"],
        "unverifiable": unverifiable,
    }


def wait_for_readiness(bind, status_path, readiness_path, execution_witness, quiet_seconds=30,
                       *, resume=False):
    if resume:
        readiness = json.loads(readiness_path.read_text(encoding="utf-8"))
    else:
        with Session(bind) as session:
            readiness = {
                "started_at": datetime.utcnow().isoformat(),
                "active_turns": {
                    row.project_id: row.active_turn_id
                    for row in session.exec(select(RootAgentSession)).all()
                    if row.status not in {"idle", "failed"} and row.active_turn_id
                },
                "background_execution": execution_witness,
            }
    quiet_since = None
    previous = None
    while True:
        refreshed = refresh_execution_witness(readiness["background_execution"])
        readiness["background_execution"] = refreshed
        write_state(readiness_path, readiness)
        blockers = drain_blockers(bind, readiness)
        counts = {key: len(value) for key, value in blockers.items()}
        if counts != previous:
            write_state(status_path, {
                "stage": "passive_waiting", "pid": os.getpid(), "blockers": counts,
                "owners_deferred": False, "restart_attempted": False,
                "updated_at": datetime.utcnow().isoformat(),
            })
            previous = counts
        if any(blockers.values()):
            quiet_since = None
        elif quiet_since is None:
            quiet_since = time.monotonic()
        elif time.monotonic() - quiet_since >= quiet_seconds:
            return refreshed
        time.sleep(10 if quiet_since is not None else 30)


def notify(bind, project_id, operation_id, stage, content, *, owner_audit=False):
    if not project_id:
        return
    with Session(bind) as session:
        service = ProjectService(session)
        project = service.require_project(project_id)
        payload = {"card": build_content_card("MAC 长对话维护", content)}
        if owner_audit:
            payload.update(subject_type="maintenance_report",
                           subject_id=f"maintenance:{operation_id}:acceptance")
        notice = service.enqueue_notification(
            dedupe_key=f"maintenance:{operation_id}:{stage}",
            recipient_id=project.feishu_chat_id or project.id,
            recipient_type="chat_id", intent_type="maintenance", project_id=project.id,
            bot_account_id=project.bot_account_id,
            payload=payload,
        )
        return notice.id


def publish_acceptance(bind, operation_id, status):
    if status.get("stage") != "restarted_pending_acceptance" or not status.get("deployment"):
        raise ValueError("Only a verified deployment can be handed off")
    publish_deployment(bind, status["acceptance_project_id"], operation_id, status["deployment"])
    status["acceptance_handoff"] = "published"


def keepalive_job_pid(root):
    job = subprocess.run(["/bin/launchctl", "print", "system/com.mac-system.dev"],
                         check=True, capture_output=True, text=True, timeout=5).stdout
    if (not re.search(r"^\s*properties = .*\bkeepalive\b", job, re.MULTILINE)
            or f"working directory = {root}" not in {line.strip() for line in job.splitlines()}):
        raise RuntimeError("The loaded system job is not the KeepAlive service for this repository")
    pid = re.search(r"^\s*pid = (\d+)\s*$", job, re.MULTILINE)
    return int(pid.group(1)) if pid else None


def listener_matches(pid):
    listener = subprocess.run(["/usr/sbin/lsof", "-nP", "-tiTCP:18080", "-sTCP:LISTEN"],
                              capture_output=True, text=True, timeout=5)
    return listener.stdout.split() == [str(pid)]


def read_runtime_version(pid, started_at):
    if not listener_matches(pid):
        raise RuntimeError("The restarted process is no longer the MAC listener")
    opener = build_opener(ProxyHandler({}))
    with opener.open("http://127.0.0.1:18080/health", timeout=5) as response:
        health = json.load(response)
    if not listener_matches(pid) or psutil.Process(pid).create_time() != started_at:
        raise RuntimeError("The MAC listener changed during the runtime version check")
    if health.get("status") != "ok":
        raise RuntimeError("The restarted MAC listener is not healthy")
    return health.get("runtime_version")


def wait_for_keepalive(root, old_pid):
    deadline = time.monotonic() + 240
    opener = build_opener(ProxyHandler({}))
    while time.monotonic() < deadline:
        pid = keepalive_job_pid(root)
        if pid and pid != old_pid and listener_matches(pid):
            try:
                with opener.open("http://127.0.0.1:18080/health", timeout=5) as response:
                    health = json.load(response)
                with opener.open("http://127.0.0.1:18080/admin/projects", timeout=5) as response:
                    admin_ok = response.status == 200
                sockets = health.get("feishu_ws", {})
                if (admin_ok and health.get("status") == "ok" and sockets
                        and all(value == "connected" for value in sockets.values())):
                    return pid
            except (OSError, ValueError):
                pass
        time.sleep(3)
    raise TimeoutError("The new MAC listener or Feishu connections did not become healthy")


def restart_with_keepalive(bind, root, operation_id, snapshot):
    state_dir = root / ".mac" / "restart_operations"
    state_dir.mkdir(parents=True, exist_ok=True)
    lock = state_dir / ".active-lock"
    lock.mkdir()
    try:
        operation_dir = state_dir / operation_id
        operation_dir.mkdir()
        status = operation_dir / "status.json"
        write_state(status, {"stage": "claimed", "method": "launchd_keepalive"})
        subprocess.run(["/bin/bash", "scripts/start_server.sh", "--check"], cwd=root, check=True)
        pid = keepalive_job_pid(root)
        marker = root / "uvicorn.pid"
        if (not pid or not listener_matches(pid) or marker.is_symlink()
                or marker.read_text().strip() != str(pid)):
            raise RuntimeError("The PID marker and listener do not identify the loaded MAC service")
        process = psutil.Process(pid)
        uid = os.getuid()
        if uid == 0 or process.uids()[:2] != (uid, uid):
            raise RuntimeError("KeepAlive restart requires the ordinary account running MAC")
        if pid in {parent.pid for parent in psutil.Process().parents()}:
            raise RuntimeError("Maintenance must run independently of the MAC service")
        witness = refresh_execution_witness(snapshot["background_execution"])
        identity = {"pid": pid, "created_at": process.create_time()}
        if identity not in witness["observers"]:
            raise RuntimeError("The loaded MAC service changed while waiting for maintenance")
        snapshot["background_execution"] = witness
        if keepalive_job_pid(root) != pid or any(drain_blockers(bind, snapshot).values()):
            raise RuntimeError("New work or a service change blocked the restart")
        write_state(status, {"stage": "signal_attempted", "old_pid": pid})
        process.send_signal(signal.SIGTERM)
        new_pid = wait_for_keepalive(root, pid)
        if marker.is_symlink() or marker.read_text().strip() not in {str(pid), str(new_pid)}:
            raise RuntimeError("The service PID marker changed during the restart")
        with tempfile.NamedTemporaryFile(mode="w", dir=root, prefix=".uvicorn.pid-",
                                         delete=False) as temporary:
            temporary.write(f"{new_pid}\n")
        Path(temporary.name).replace(marker)
        write_state(status, {"stage": "service_verified", "old_pid": pid, "new_pid": new_pid})
        return new_pid
    finally:
        lock.rmdir()


def run(bind, root, operation_id, timeout, project_id=None, execution_witness=None,
        *, wait_ready=False, resume_passive=False, system_keepalive=False, acceptance_ui=DEFAULT_UI):
    if system_keepalive and (not wait_ready or not (execution_witness or {}).get("observers")):
        raise ValueError("KeepAlive restart requires an authorized passive run with an execution witness")
    state_dir = root / ".mac" / "long_conversation_maintenance" / operation_id
    if resume_passive:
        if not wait_ready or not state_dir.is_dir():
            raise RuntimeError("Passive resume requires the existing passive operation")
    else:
        state_dir.mkdir(parents=True, exist_ok=False)
    os.chmod(state_dir, 0o700)
    with (state_dir / "operation.lock").open("a") as lock:
        os.chmod(lock.name, 0o600)
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise RuntimeError("Maintenance operation is already running") from error
        if resume_passive:
            validate_passive_resume(root, state_dir, operation_id, execution_witness)
        run_claimed(bind, root, state_dir, operation_id, timeout, project_id,
                    execution_witness, wait_ready=wait_ready, resume_passive=resume_passive,
                    system_keepalive=system_keepalive, acceptance_ui=acceptance_ui)


def validate_passive_resume(root, state_dir, operation_id, execution_witness):
    if (root / ".mac" / "restart_operations" / operation_id).exists():
        raise RuntimeError("Restart was already attempted; no retry permitted")
    if (state_dir / "snapshot.json").exists():
        raise RuntimeError("Maintenance already entered its window; passive resume refused")
    status = json.loads((state_dir / "status.json").read_text(encoding="utf-8"))
    if (status.get("stage") not in {"passive_initializing", "passive_waiting", "not_completed"}
            or status.get("owners_deferred") or status.get("restart_attempted")
            or status.get("restarted")):
        raise RuntimeError("Operation is not a stopped passive wait")
    previous_pid = int(status["pid"])
    if previous_pid <= 0:
        raise RuntimeError("Previous maintenance process identity is invalid")
    try:
        psutil.Process(previous_pid)
    except psutil.NoSuchProcess:
        pass
    except (psutil.AccessDenied, PermissionError) as error:
        raise RuntimeError("Previous maintenance process cannot be verified") from error
    else:
        raise RuntimeError("Previous maintenance process still exists; resume refused")
    readiness = json.loads((state_dir / "readiness.json").read_text(encoding="utf-8"))
    datetime.fromisoformat(readiness["started_at"])
    if (not isinstance(readiness.get("active_turns"), dict)
            or not execution_witness or not execution_witness.get("observers")
            or readiness["background_execution"].get("observers") != execution_witness["observers"]):
        raise RuntimeError("Original readiness and observer identities must be preserved")
    resumes_path = state_dir / "passive_resumes.json"
    resumes = json.loads(resumes_path.read_text(encoding="utf-8")) if resumes_path.exists() else []
    resumes.append({"previous_status": status, "pid": os.getpid(),
                    "resumed_at": datetime.utcnow().isoformat()})
    write_state(resumes_path, resumes)


def run_claimed(bind, root, state_dir, operation_id, timeout, project_id, execution_witness,
                *, wait_ready, resume_passive, system_keepalive, acceptance_ui):
    status_path = state_dir / "status.json"
    snapshot_path = state_dir / "snapshot.json"
    if (root / ".mac" / "restart_operations" / operation_id).exists():
        raise RuntimeError("Restart was already attempted; no retry permitted")
    write_state(status_path, {
        "stage": "passive_initializing" if wait_ready else "deferring_owners",
        "pid": os.getpid(), "owners_deferred": False, "restart_attempted": False,
    })
    snapshot = None
    restarted = False
    restart_attempted = False
    thread_changes = []
    error_type = None
    handoff = {}
    version_check = {}
    try:
        if wait_ready:
            resume_options = {"resume": True} if resume_passive else {}
            execution_witness = wait_for_readiness(
                bind, status_path, state_dir / "readiness.json", execution_witness,
                **resume_options,
            )
        snapshot = defer_owners(bind, snapshot_path)
        if execution_witness is not None:
            snapshot["background_execution"] = execution_witness
            write_state(snapshot_path, snapshot)
        write_state(status_path, {"stage": "waiting_for_natural_completion", "pid": os.getpid()})
        notify(bind, project_id, operation_id, "waiting",
               "已进入短暂维护窗口，请暂不提交新任务。Owner 自动续推暂缓。"
               "待全部执行及审阅结束后再重启；保留会话与待办，超时则不停止服务。")
        wait_for_drain(bind, timeout, snapshot=snapshot, snapshot_path=snapshot_path)
        if snapshot.get("background_execution") is not None:
            snapshot["background_execution"] = refresh_execution_witness(
                snapshot["background_execution"]
            )
        snapshot["threads_at_restart"] = thread_identities(bind)
        write_state(snapshot_path, snapshot)
        if project_id:
            version_check = {"runtime_version_check": {
                "expected": source_version(root / "src" / "mac_system"), "status": "unverified",
            }}
        if any(drain_blockers(bind, snapshot).values()):
            raise RuntimeError("New work arrived; no service stop was requested")
        restart_attempted = True
        write_state(status_path, {"stage": "restart_attempted", "pid": os.getpid(), **version_check})
        server_pid = None
        if system_keepalive:
            server_pid = restart_with_keepalive(bind, root, operation_id, snapshot)
        else:
            subprocess.run(["bash", "scripts/restart_server_once.sh", operation_id],
                           cwd=root, check=True)
        restarted = True
        actual = thread_identities(bind)
        thread_changes = [project_id for project_id, thread_id
                          in snapshot["threads_at_restart"].items()
                          if project_id not in actual or actual[project_id] != thread_id]
        if thread_changes:
            raise RuntimeError("Thread identity changed; inspect state without restarting again")
        if project_id:
            if server_pid is None:
                server_pid = int((root / "uvicorn.pid").read_text().strip())
            server_started_at = psutil.Process(server_pid).create_time()
            expected = version_check["runtime_version_check"]["expected"]
            observed = read_runtime_version(server_pid, server_started_at)
            version_check["runtime_version_check"]["observed"] = observed
            if not observed or observed != expected:
                version_check["runtime_version_check"]["status"] = "mismatch" if observed else "observed_missing"
                raise RuntimeError("The restarted MAC listener did not report the expected runtime version")
            version_check["runtime_version_check"]["status"] = "matched"
            handoff = {
                "acceptance_project_id": project_id, "acceptance_handoff": "pending",
                "deployment": {
                    "record": status_path.relative_to(root).as_posix(),
                    "stage": "restarted_pending_acceptance", "maintenance": True,
                    "server_pid": server_pid, "server_started_at": server_started_at,
                    "runtime_version": expected,
                    "required_ui": list(dict.fromkeys(acceptance_ui)),
                },
            }
    except BaseException as error:
        error_type = type(error).__name__
        raise
    finally:
        if snapshot is None and snapshot_path.exists():
            snapshot = json.loads(snapshot_path.read_text(encoding="utf-8"))
        status = {
            "stage": "not_completed", "owners_restored": [], "pid": os.getpid(),
            "restart_attempted": restart_attempted, "restarted": restarted,
            "thread_changes": thread_changes, "error_type": error_type,
            **version_check,
        }
        disabled = []
        if snapshot is not None:
            try:
                restored, disabled = recover_owners(bind, snapshot)
            except BaseException as error:
                status.update(owner_recovery="failed", owner_recovery_error=type(error).__name__)
                write_state(status_path, status)
                raise
            status.update(owners_restored=restored, owners_disabled=disabled,
                          owner_recovery="incomplete" if disabled else "verified")
        if restarted and not error_type and not disabled:
            status.update(handoff, stage="restarted_pending_acceptance")
        write_state(status_path, status)
        if disabled:
            notify(bind, project_id, operation_id, "owner-recovery-incomplete",
                   "维护结束后仍有项目的 Owner 处于关闭状态，已保留原开关记录。"
                   "本次维护暂停交接，请核对维护记录。")
            if error_type is None:
                raise RuntimeError("Owner recovery is incomplete; acceptance was not published")
        elif snapshot is not None:
            if handoff and not error_type:
                publish_acceptance(bind, operation_id, status)
                write_state(status_path, status)
            send_recovery_notice(bind, project_id, operation_id, status_path, status,
                                 wait_ready=wait_ready)


def send_recovery_notice(bind, project_id, operation_id, status_path, status, *, wait_ready):
    restarted = status["stage"] == "restarted_pending_acceptance"
    notice_id = notify(bind, project_id, operation_id, "restored",
                       ("一次性重启完成，Owner 与待审阅结果已恢复。仍需验收原长对话及本轮结果卡，"
                        "现有项目恢复推进；原长会话当前任务自然结束后，仅发送已授权的只读续接测试。"
                        "本项目仍需真实飞书界面验收，尚未宣布修复完成。" if restarted else
                        "本次维护未完成，Owner 与待审阅结果已恢复。不会自动重试重启；"
                        "请先核对维护记录与服务状态。"),
                       owner_audit=wait_ready and status["error_type"] != "SystemExit")
    if notice_id is not None:
        status["notice_id"] = notice_id
        write_state(status_path, status)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["run", "resume-passive", "restore", "publish-acceptance"])
    parser.add_argument("operation_id")
    parser.add_argument("--timeout", type=int, default=7200)
    parser.add_argument("--notify-project")
    parser.add_argument("--acceptance-ui", nargs="+", choices=UI_CHECKS, default=DEFAULT_UI)
    parser.add_argument("--wait-execution", type=Path)
    parser.add_argument("--wait-ready", action="store_true",
                        help="Wait passively without a deadline before the bounded maintenance window")
    parser.add_argument("--system-keepalive", action="store_true",
                        help="Restart the loaded system daemon as its ordinary user via KeepAlive")
    args = parser.parse_args()
    if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,95}", args.operation_id):
        parser.error("Invalid operation ID")
    if args.timeout <= 0:
        parser.error("Timeout must be positive")
    if args.wait_ready and (not args.notify_project or not args.wait_execution):
        parser.error("Passive continuation requires a notification project and execution witness")
    if args.action == "resume-passive" and not args.wait_ready:
        parser.error("Passive resume requires --wait-ready")
    if args.system_keepalive and (args.action not in {"run", "resume-passive"} or not args.wait_ready):
        parser.error("KeepAlive restart requires an authorized passive maintenance run with an execution witness")
    from mac_system.database import _engine

    root = Path(__file__).resolve().parents[1]
    os.chdir(root)
    if args.action == "publish-acceptance":
        state_dir = root / ".mac" / "long_conversation_maintenance" / args.operation_id
        with (state_dir / "operation.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            path = state_dir / "status.json"
            status = json.loads(path.read_text())
            if status.get("acceptance_handoff") == "pending":
                snapshot = json.loads((state_dir / "snapshot.json").read_text(encoding="utf-8"))
                disabled = disabled_deferred_owners(_engine, snapshot)
                if disabled:
                    status.update(owner_recovery="incomplete", owners_disabled=disabled)
                    write_state(path, status)
                    raise RuntimeError("Owner recovery is incomplete; acceptance was not published")
                status.update(owner_recovery="verified", owners_disabled=[])
            publish_acceptance(_engine, args.operation_id, status)
            write_state(path, status)
        return
    if args.action == "restore":
        state_dir = root / ".mac" / "long_conversation_maintenance" / args.operation_id
        status = json.loads((state_dir / "status.json").read_text(encoding="utf-8"))
        try:
            os.kill(int(status["pid"]), 0)
        except ProcessLookupError:
            pass
        else:
            parser.error("Maintenance process still exists; inspect it before manual restoration")
        snapshot_path = state_dir / "snapshot.json"
        snapshot = json.loads(snapshot_path.read_text(encoding="utf-8"))
        _, disabled = recover_owners(_engine, snapshot)
        if disabled:
            parser.error("Owner remains disabled in deferred projects: " + ", ".join(disabled))
        return

    def interrupted(signum, frame):
        raise SystemExit(128 + signum)

    signal.signal(signal.SIGTERM, interrupted)
    signal.signal(signal.SIGINT, interrupted)
    execution_witness = (
        json.loads(args.wait_execution.read_text(encoding="utf-8"))
        if args.wait_execution is not None else None
    )
    run(_engine, root, args.operation_id, args.timeout, args.notify_project, execution_witness,
        wait_ready=args.wait_ready, resume_passive=args.action == "resume-passive",
        system_keepalive=args.system_keepalive, acceptance_ui=args.acceptance_ui)


if __name__ == "__main__":
    main()
