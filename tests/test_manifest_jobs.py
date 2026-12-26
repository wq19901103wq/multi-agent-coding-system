from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from hashlib import sha256
import json
from pathlib import Path
import plistlib
from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest
from sqlmodel import Session, create_engine

from mac_system.api import dependencies, manifest_routes
from mac_system.config import Settings
from mac_system.core import manifest_jobs as jobs, manifest_worker as worker
from mac_system.models import EventLog, Project


@pytest.fixture
def pilot(tmp_path, monkeypatch):
    root = tmp_path.resolve() / "workspace"
    root.mkdir()
    path = root.parent / "service.db"
    settings = Settings(_env_file=None, DATABASE_URL=f"sqlite:///{path}",
                        MAC_MANIFEST_PILOT_PROJECT="p", CONTROL_API_TOKEN="test")
    engine = create_engine(settings.database_url)
    Project.__table__.create(engine)
    EventLog.__table__.create(engine)
    with Session(engine) as session:
        session.add(Project(id="p", workspace_path=str(root)))
        session.commit()
    engine.dispose()
    jobs.initialize(path)
    launches = []

    def launch(command, *args):
        if command == "bootstrap":
            launches.append(plistlib.loads(Path(args[-1]).read_bytes()))
        return SimpleNamespace(returncode=0, stderr=b"")

    monkeypatch.setattr(jobs, "_launch", launch)
    monkeypatch.setattr(dependencies, "get_settings", lambda: settings)
    monkeypatch.setattr(manifest_routes, "get_settings", lambda: settings)
    return path, root, launches, settings


def manifest(root, name="part", digest=sha256(b"data").hexdigest()):
    (root / worker.MANIFEST).write_text(
        json.dumps({"files": [{"path": name, "sha256": digest}]})
    )


def test_api_is_opt_in_scoped_and_idempotent(pilot):
    path, root, launches, settings = pilot
    app = FastAPI()
    app.include_router(manifest_routes.router)
    client = TestClient(app)
    url = "/projects/p/manifest-jobs"
    body = {"request_id": "release-1"}
    assert client.post(url, json=body).status_code == 401
    client.headers["X-Control-API-Token"] = "test"
    settings.manifest_pilot_project = ""
    assert client.post(url, json=body).status_code == 404
    settings.manifest_pilot_project = "p"
    assert client.post(url, json={**body, "command": "anything"}).status_code == 422
    job = client.post(url, json=body).json()
    assert job["state"] == "queued"
    assert client.post(url, json=body).json() == job
    assert client.post(url, json={"request_id": "other"}).status_code == 409
    assert len(launches) == 1
    assert launches[0]["KeepAlive"] is False and launches[0]["LaunchOnlyOnce"]
    assert launches[0]["LimitLoadToSessionType"] == "Background"
    assert launches[0]["ProgramArguments"][1:] == [
        "-I", "-S", str(Path(worker.__file__).resolve()), str(path), job["id"]
    ]
    link = url + "/" + job["id"]
    assert client.delete(link.replace("/p/", "/q/")).status_code == 404
    assert client.get(link).json() == job
    assert client.delete(link).json()["state"] == "cancelling"
    with closing(worker.connect(path)) as db:
        worker.run(db, job["id"])
    assert client.get(link).json()["state"] == "cancelled"


def test_restart_collects_finished_job_once_and_never_reruns(pilot):
    path, root, launches, _ = pilot
    (root / "part").write_bytes(b"data")
    manifest(root)
    with ThreadPoolExecutor(max_workers=2) as pool:
        first, other = pool.map(lambda _: jobs.submit(path, "p", "a"), range(2))
    assert first == other
    job = first["id"]
    jobs.reconcile(path, "p", startup=True)
    with closing(worker.connect(path)) as db:
        worker.run(db, job)
        (root / "part").write_bytes(b"changed")
        worker.run(db, job)
        with ThreadPoolExecutor(max_workers=2) as pool:
            list(pool.map(lambda _: jobs.reconcile(path, "p", startup=True), range(2)))
        events = db.execute("SELECT meta FROM event_logs WHERE project_id='p'").fetchall()
    assert len(events) == 1
    result = json.loads(events[0][0])["manifest_job"]
    assert result == jobs.submit(path, "p", "a")
    assert result["state"] == "succeeded" and result["checked"] == result["total"] == 1
    assert len(launches) == 1


@pytest.mark.parametrize("name", ["part", "../outside", "link/file", "symlink", "/outside", ".env"])
def test_bad_digest_and_unsafe_input_cannot_pass(pilot, name):
    path, root, _, _ = pilot
    (root / "part").write_bytes(b"wrong")
    (root.parent / "file").write_bytes(b"data")
    (root / "link").symlink_to(root.parent)
    (root / "symlink").symlink_to(root.parent / "file")
    manifest(root, name)
    job = jobs.submit(path, "p", "a")["id"]
    with closing(worker.connect(path)) as db:
        worker.run(db, job)
    result = jobs.lookup(path, "p", job)
    assert result["state"] == "failed"
    assert result["mismatches"] == int(name == "part")
    assert result["error"] == ("mismatch" if name == "part" else "invalid_or_unreadable_input")


def test_stale_claim_and_rebound_project_are_not_replayed(pilot):
    path, root, launches, _ = pilot
    job = jobs.submit(path, "p", "stale")["id"]
    with closing(worker.connect(path)) as db:
        with db:
            db.execute("UPDATE manifest_jobs SET heartbeat=0")
        jobs.reconcile(path, "p", startup=True)
        worker.run(db, job)
        assert jobs.lookup(path, "p", job)["state"] == "lost"
        job = jobs.submit(path, "p", "rebound")["id"]
        with db:
            db.execute("UPDATE projects SET workspace_path='other'")
        worker.run(db, job)
        assert db.execute("SELECT state FROM manifest_jobs WHERE id=?", (job,)).fetchone()[0] == "cancelled"
    with pytest.raises(LookupError):
        jobs.lookup(path, "p", job)
    assert len(launches) == 2


def test_bootstrap_failure_is_terminal(pilot, monkeypatch):
    path, _, _, _ = pilot
    monkeypatch.setattr(jobs, "_launch", lambda *args: SimpleNamespace(returncode=5, stderr=b"failure"))
    result = jobs.submit(path, "p", "once")
    assert result["state"] == "failed" and result["error"] == "bootstrap_failed"
    assert jobs.submit(path, "p", "once") == result


@pytest.mark.parametrize("failure", [5, OSError("temporary failure")])
def test_cleanup_retry_survives_restart_without_redelivery(pilot, monkeypatch, failure):
    path, root, launches, _ = pilot
    (root / "part").write_bytes(b"data")
    manifest(root)
    job = jobs.submit(path, "p", "a")["id"]
    attempts = []

    def unload(command, target):
        assert command == "bootout" and target.endswith(job)
        attempts.append(target)
        if len(attempts) == 1:
            if isinstance(failure, OSError):
                raise failure
            return SimpleNamespace(returncode=failure)
        return SimpleNamespace(returncode=113)

    monkeypatch.setattr(jobs, "_launch", unload)
    with closing(worker.connect(path)) as db:
        worker.run(db, job)
        jobs.reconcile(path, "p")
        jobs.reconcile(path, "p", startup=True)
        assert len(attempts) == 1
        assert db.execute("SELECT COUNT(*) FROM event_logs").fetchone()[0] == 1
        with db:
            assert db.execute("UPDATE manifest_jobs SET cleanup_after=0 WHERE cleanup_after>0").rowcount == 1
        jobs.reconcile(path, "p", startup=True)
        assert len(attempts) == 2 and len(launches) == 1
        assert db.execute("SELECT cleanup_after FROM manifest_jobs").fetchone()[0] is None
        assert db.execute("SELECT COUNT(*) FROM event_logs").fetchone()[0] == 1
