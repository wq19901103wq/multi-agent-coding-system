"""Single-project, explicit launchd pilot for offline manifest verification."""
from __future__ import annotations

import asyncio
from contextlib import closing
import json
import logging
import os
from pathlib import Path
import plistlib
import sqlite3
import subprocess
import sys
import tempfile
import time
from uuid import uuid4

from sqlalchemy.engine import make_url

from mac_system.core import manifest_worker

logger = logging.getLogger(__name__)
ACTIVE = ("queued", "running", "cancelling")
PUBLIC_FIELDS = ("id", "state", "pid", "started", "heartbeat", "checked", "total", "mismatches", "error")


class Busy(Exception):
    pass


def database(url: str) -> Path:
    target = make_url(url)
    if (target.get_backend_name() != "sqlite" or not target.database
            or target.database == ":memory:" or target.query):
        raise ValueError("Manifest pilot requires file-backed SQLite")
    return Path(target.database).resolve(strict=True)


def initialize(path: Path) -> None:
    # No schema, background loop or launchd jobs for installations with the pilot off.
    with closing(manifest_worker.connect(path)) as db, db:
        db.executescript("""
            CREATE TABLE IF NOT EXISTS manifest_jobs (
                id TEXT PRIMARY KEY, project_id TEXT NOT NULL REFERENCES projects(id),
                request_id TEXT NOT NULL, workspace TEXT NOT NULL, state TEXT NOT NULL,
                pid INTEGER, started REAL, heartbeat REAL NOT NULL,
                checked INTEGER NOT NULL DEFAULT 0, total INTEGER NOT NULL DEFAULT 0,
                mismatches INTEGER NOT NULL DEFAULT 0, error TEXT NOT NULL DEFAULT '',
                collected INTEGER NOT NULL DEFAULT 0, cleanup_after REAL,
                UNIQUE(project_id, request_id)
            );
            CREATE UNIQUE INDEX IF NOT EXISTS one_active_manifest_job
                ON manifest_jobs(project_id) WHERE state IN ('queued','running','cancelling');
        """)
        if "cleanup_after" not in {row["name"] for row in db.execute("PRAGMA table_info(manifest_jobs)")}:
            db.execute("ALTER TABLE manifest_jobs ADD COLUMN cleanup_after REAL")


def _label(job_id: str) -> str:
    return "com.mac-system.manifest." + job_id


def _launch(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["/bin/launchctl", *args], capture_output=True, timeout=10, check=False
    )


def _bootstrap(path: Path, job_id: str) -> None:
    spec = {
        "Label": _label(job_id),
        "ProgramArguments": [
            sys.executable, "-I", "-S", str(Path(manifest_worker.__file__).resolve()),
            str(path), job_id,
        ],
        "ProcessType": "Background",
        "LimitLoadToSessionType": "Background",
        "RunAtLoad": True,
        "LaunchOnlyOnce": True,
        "KeepAlive": False,
    }
    with tempfile.TemporaryDirectory(prefix="mac-manifest-") as directory:
        plist = Path(directory) / "job.plist"
        plist.write_bytes(plistlib.dumps(spec))
        result = _launch("bootstrap", f"user/{os.getuid()}", str(plist))
        if result.returncode:
            reason = result.stderr.decode(errors="replace").strip()[:250]
            raise OSError(f"launchctl bootstrap failed ({result.returncode}): {reason}")


def public(row: sqlite3.Row) -> dict:
    return {field: row[field] for field in PUBLIC_FIELDS}


def submit(path: Path, project_id: str, request_id: str) -> dict:
    job_id = uuid4().hex
    with closing(manifest_worker.connect(path)) as db:
        with db:
            db.execute("BEGIN IMMEDIATE")
            project = db.execute("SELECT * FROM projects WHERE id=?", (project_id,)).fetchone()
            if not project:
                raise LookupError
            previous = db.execute(
                "SELECT * FROM manifest_jobs WHERE project_id=? AND request_id=?",
                (project_id, request_id),
            ).fetchone()
            if previous:
                if previous["workspace"] != project["workspace_path"]:
                    raise LookupError
                return public(previous)
            root = Path(project["workspace_path"])
            if project["status"] != "active" or not root.is_absolute() or root == Path("/"):
                raise Busy
            try:
                db.execute("""
                    INSERT INTO manifest_jobs(id, project_id, workspace, request_id, state, heartbeat)
                    VALUES(?,?,?,?,'queued',?)
                """, (job_id, project_id, str(root), request_id, time.time()))
            except sqlite3.IntegrityError as exc:
                raise Busy from exc
        try:
            _bootstrap(path, job_id)
        except (OSError, subprocess.TimeoutExpired):
            logger.exception("Manifest job %s bootstrap did not confirm", job_id)
            # If launchd actually started the worker, its claim wins. A late
            # worker can never claim the failed row. No implicit retry.
            with db:
                db.execute("""
                    UPDATE manifest_jobs SET state=CASE WHEN state='cancelling'
                        THEN 'cancelled' ELSE 'failed' END, error='bootstrap_failed'
                    WHERE id=? AND pid IS NULL AND state IN ('queued','cancelling')
                """, (job_id,))
        return public(db.execute("SELECT * FROM manifest_jobs WHERE id=?", (job_id,)).fetchone())


def lookup(path: Path, project_id: str, job_id: str, *, cancel: bool = False) -> dict:
    with closing(manifest_worker.connect(path)) as db, db:
        if cancel:
            db.execute("""
                UPDATE manifest_jobs SET state='cancelling'
                WHERE id=? AND project_id=? AND state IN ('queued','running')
            """, (job_id, project_id))
        row = db.execute("""
            SELECT j.* FROM manifest_jobs j JOIN projects p ON j.project_id=p.id
            WHERE j.project_id=? AND j.id=? AND j.workspace=p.workspace_path
        """, (project_id, job_id)).fetchone()
        if not row:
            raise LookupError
        return public(row)


def reconcile(path: Path, project_id: str, *, startup: bool = False) -> None:
    """Read the durable progress, never spawn a replacement, collect each result once."""
    with closing(manifest_worker.connect(path)) as db:
        jobs = db.execute(
            "SELECT * FROM manifest_jobs WHERE project_id=? AND (collected=0 OR cleanup_after<=?)",
            (project_id, time.time()),
        ).fetchall()
        for job in jobs:
            job_id = job["id"]
            if job["state"] in ACTIVE:
                if job["heartbeat"] >= time.time() - 120:
                    if startup:
                        logger.info("Reattached manifest job %s pid=%s progress=%s/%s",
                                    job_id, job["pid"], job["checked"], job["total"])
                    continue
                with db:
                    db.execute("""
                        UPDATE manifest_jobs SET state='lost', error='heartbeat_expired'
                        WHERE id=? AND heartbeat=? AND state IN ('queued','running','cancelling')
                    """, (job_id, job["heartbeat"]))
                job = db.execute("SELECT * FROM manifest_jobs WHERE id=?", (job_id,)).fetchone()
                if job["state"] in ACTIVE:
                    continue

            if not job["collected"]:
                with db:
                    if not db.execute("""
                        UPDATE manifest_jobs SET collected=1, cleanup_after=0 WHERE id=? AND collected=0
                    """, (job_id,)).rowcount:
                        continue
                    db.execute("""
                        INSERT INTO event_logs(project_id, level, message, meta, created_at)
                        VALUES(?,?,?,?,strftime('%Y-%m-%d %H:%M:%f','now'))
                    """, (project_id, "INFO" if job["state"] in ("succeeded", "cancelled") else "WARNING",
                          "Manifest verification finished", json.dumps({"manifest_job": public(job)})))

            # The receipt and cleanup obligation commit together. A failed bootout
            # (or a restart between these steps) never republishes the result.
            with db:
                now = time.time()
                if not db.execute("""
                    UPDATE manifest_jobs SET cleanup_after=? WHERE id=? AND cleanup_after<=?
                """, (now + 60, job_id, now)).rowcount:
                    continue
            try:
                result = _launch("bootout", f"user/{os.getuid()}/{_label(job_id)}")
            except (OSError, subprocess.TimeoutExpired):
                logger.exception("Could not unload manifest job %s", job_id)
                continue
            if result.returncode in (0, 3, 113):  # unloaded, ESRCH, service not found
                with db:
                    db.execute("UPDATE manifest_jobs SET cleanup_after=NULL WHERE id=?", (job_id,))
            else:
                logger.warning("Manifest job cleanup %s returned %d", job_id, result.returncode)


async def monitor(path: Path, project_id: str) -> None:
    startup = True
    while True:
        try:
            await asyncio.to_thread(reconcile, path, project_id, startup=startup)
            startup = False
        except Exception:
            logger.exception("Could not collect manifest verification result")
        await asyncio.sleep(2)
