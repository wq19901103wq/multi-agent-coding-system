"""T4 only. Starts isolated uvicorn processes and real one-shot user launchd jobs."""
from contextlib import contextmanager
from hashlib import sha256
import json
import os
from pathlib import Path
import secrets
import socket
import sqlite3
import subprocess
import sys
import time

import httpx
import psutil
import pytest
from sqlmodel import Session, create_engine

from mac_system.models import Project
from mac_system.runtime_version import source_version

pytestmark = pytest.mark.skipif(
    sys.platform != "darwin" or os.getenv("MAC_TEST_MANIFEST_LAUNCHD") != "1",
    reason="requires an explicit macOS launchd pilot",
)


def wait_for(read, ready, timeout=35):
    deadline = time.monotonic() + timeout
    while True:
        value = read()
        if ready(value):
            return value
        if time.monotonic() > deadline:
            raise AssertionError(value)
        time.sleep(0.15)


def test_process_survives_mac_restart(tmp_path):
    root = tmp_path.resolve()
    work = root / "batch"
    work.mkdir()
    # Sparse inputs provide a long read without allocating a large artifact.
    size = 4 * 1024 * 1024
    digest = sha256(bytes(size)).hexdigest()
    files = []
    for index in range(96):
        name = f"part-{index}"
        with (work / name).open("xb") as stream:
            stream.truncate(size)
        files.append({"path": name, "sha256": digest})
    (work / "PUBLIC_MANIFEST.json").write_text(json.dumps({"files": files}))
    path = root / "test.db"
    url = f"sqlite:///{path}"
    engine = create_engine(url)
    Project.__table__.create(engine)
    with Session(engine) as session:
        session.add(Project(id="pilot", workspace_path=str(work)))
        session.commit()
    engine.dispose()
    token = secrets.token_hex(24)
    source = Path(__file__).resolve().parents[1] / "src"
    env = {
        "PATH": "/usr/bin:/bin:/usr/sbin:/sbin", "HOME": str(root),
        "PYTHONPATH": str(source), "PYTHONDONTWRITEBYTECODE": "1", "DATABASE_URL": url,
        "PROJECTS_DIR": str(root / "projects"), "MAC_MANIFEST_PILOT_PROJECT": "pilot",
        "CONTROL_API_TOKEN": token, "FEISHU_TRANSPORT": "disabled",
        "WECHAT_NOTIFICATIONS_ENABLED": "false",
    }
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    endpoint = "/projects/pilot/manifest-jobs"
    jobs = []
    evidence = {}

    @contextmanager
    def server():
        proc = subprocess.Popen(
            [sys.executable, "-m", "uvicorn", "mac_system.api.main:app",
             "--host", "127.0.0.1", "--port", str(port), "--no-access-log"],
            env=env, cwd=root,
        )
        try:
            with httpx.Client(base_url=f"http://127.0.0.1:{port}", trust_env=False,
                              headers={"X-Control-API-Token": token}, timeout=15) as client:
                def health():
                    assert proc.poll() is None
                    try:
                        return client.get("/health").raise_for_status().json()
                    except httpx.ConnectError:
                        return None

                info = wait_for(health, bool)
                assert info["runtime_version"] == source_version(source / "mac_system")
                assert client.get("/admin/projects").status_code == 200
                evidence["version"] = info["runtime_version"]
                yield client, proc.pid
        finally:
            if proc.poll() is None:
                proc.terminate()
                proc.wait(timeout=30)

    def submit(client, key):
        job = client.post(endpoint, json={"request_id": key}).raise_for_status().json()
        jobs.append(job["id"])
        assert job["state"] != "failed", job
        return endpoint + "/" + job["id"]

    def events():
        with sqlite3.connect(path.as_uri() + "?mode=ro", uri=True) as db:
            rows = db.execute("SELECT meta FROM event_logs WHERE project_id='pilot'").fetchall()
            return [obj["manifest_job"] for (meta,) in rows if "manifest_job" in (obj := json.loads(meta))]

    def snapshot(job):
        process = psutil.Process(job["pid"])
        assert process.ppid() == 1
        return [process.pid, process.create_time()]

    try:
        with server() as (client, old):
            link = submit(client, "batch")
            before = wait_for(lambda: client.get(link).json(), lambda j: j["checked"] >= 1)
            assert before["state"] == "running"
            identity = snapshot(before)
        assert not psutil.pid_exists(old)
        with sqlite3.connect(path.as_uri() + "?mode=ro", uri=True) as db:
            def count():
                return db.execute("SELECT checked FROM manifest_jobs WHERE id=?", (jobs[0],)).fetchone()[0]

            down = count()
            advanced = wait_for(count, lambda n: n > down)
        with server() as (client, new):
            assert old != new
            resumed = client.get(link).raise_for_status().json()
            assert resumed["state"] == "running" and resumed["checked"] >= advanced
            assert snapshot(resumed) == identity
            assert submit(client, "batch") == link
            print("T4 reattached", old, new, identity, before["checked"], down, advanced,
                  resumed["checked"], flush=True)
            # launchd Background can coalesce the worker's timers substantially.
            # The worker is healthy as long as it keeps updating its heartbeat.
            result, = wait_for(events, bool, timeout=240)
            assert result == client.get(link).json()
            assert result["state"] == "succeeded" and result["checked"] == result["total"] == len(files)
            other = submit(client, "stop")
            wait_for(lambda: client.get(other).json(), lambda j: j["checked"] > 0)
            assert client.delete(other).raise_for_status().json()["state"] == "cancelling"
            outcomes = wait_for(events, lambda rows: len(rows) >= 2)
            assert len(outcomes) == 2 and sum(j["id"] == result["id"] for j in outcomes) == 1
            cancelled, = [j for j in outcomes if j["id"] != result["id"]]
            assert cancelled["state"] == "cancelled" and cancelled["checked"] < len(files)
            with sqlite3.connect(path.as_uri() + "?mode=ro", uri=True) as db:
                wait_for(lambda: db.execute(
                    "SELECT COUNT(*) FROM manifest_jobs WHERE collected=1 AND cleanup_after IS NULL"
                ).fetchone()[0], lambda count: count == 2, timeout=10)
            evidence.update(service_pids=[old, new], worker=identity, job=result["id"],
                            progress=[before["checked"], down, advanced, resumed["checked"], result["checked"]],
                            results=outcomes)
        print("T4", json.dumps(evidence))
    finally:
        leftovers = []
        for job_id in set(jobs):
            label = f"user/{os.getuid()}/com.mac-system.manifest.{job_id}"
            if subprocess.run(["/bin/launchctl", "print", label], capture_output=True).returncode == 0:
                subprocess.run(["/bin/launchctl", "bootout", label], check=True, timeout=10)
                leftovers.append(job_id)
        if leftovers and sys.exc_info()[0] is None:
            pytest.fail("pilot left a registered launchd job")
