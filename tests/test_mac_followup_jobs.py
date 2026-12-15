from datetime import date
import importlib
import json
import sys

import pytest
from sqlmodel import Session, SQLModel, create_engine

from mac_system.core.deployment_acceptance import publish_deployment
from mac_system.models import DeploymentAcceptance, NotificationOutbox, Project, RootAgentSession


VERSION = "sha256:" + "a" * 64
OTHER_VERSION = "sha256:" + "b" * 64


@pytest.fixture
def scripts(monkeypatch):
    from pathlib import Path

    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "scripts"))
    return (importlib.import_module("run_mac_user_research"),
            importlib.import_module("run_mac_delivery_acceptance"))


def test_failed_research_keeps_work_pending_and_success_is_idempotent(tmp_path, monkeypatch, scripts):
    research, _ = scripts
    research.save(tmp_path / "project.json", {"project_id": "p", "pilot_start": "2026-12-05"})
    source = {"R1.1": {"kind": "message", "text": "看不到协作进度"}}
    monkeypatch.setattr(research, "research_sources", lambda *_: source)
    day = date(2026, 12, 5)
    proposal = {
        "updates": [{"id": "R1.1", "title": "协作进度不可见", "impact": "一次",
                     "status": "本周候选", "next_step": "核对原卡", "check": "查看子 Agent 进度",
                     "review_on": "2026-12-09", "refs": ["unknown"]}],
        "weekly": {"id": "R1.1", "why": "已有案例", "baseline": "一例", "options": []},
    }
    calls = []

    def analyze(*args):
        calls.append(args[2]["changed_refs"])
        return proposal

    monkeypatch.setattr(research, "model_call", analyze)
    with pytest.raises(ValueError, match="invalid research evidence"):
        research.run_research(tmp_path, tmp_path, day)
    assert not (tmp_path / "state.json").exists()
    proposal["updates"][0]["refs"] = ["R1.1"]
    assert research.run_research(tmp_path, tmp_path, day)["status"] == "updated"
    assert research.run_research(tmp_path, tmp_path, day)["status"] == "unchanged"
    assert calls == [["P:research-pilot", "R1.1"], ["P:research-pilot", "R1.1"]]
    assert len(list((tmp_path / "weekly").iterdir())) == 1


def test_new_runtime_evidence_revises_the_same_weekly_report(tmp_path, monkeypatch, scripts):
    research, _ = scripts
    day = date(2026, 12, 5)
    research.save(tmp_path / "project.json", {"project_id": "p", "pilot_start": day.isoformat()})
    monkeypatch.setattr(research, "project_documentation_sources", lambda *_: {
        "R1.1": {"kind": "message", "text": "重启了吗", "time": "2026-12-05T00:00:00+00:00"},
    })
    acceptance_ref = "A:restart"

    def analyze(_directory, _prompt, payload, _schema, _name):
        evidence = payload["sources"].get(acceptance_ref)
        status = "等待重启"
        refs = ["R1.1"]
        if evidence:
            assert payload["weekly_due"]
            assert payload["sources"]["P:research-pilot"]["status"] == "scan_started"
            assert evidence["deployment_record"] == ".mac/maintenance_launch/restart/status.json"
            assert evidence["deployment_stage"] == "service_verified_pending_feishu"
            assert evidence["t4"]["status"] == "passed"
            assert evidence["checks"]["thread_continuation"] == "blocked"
            status = "已重启，原会话续接待验收"
            refs.append(acceptance_ref)
        return {
            "updates": [{"id": "R1.1", "title": "重启验收", "impact": status, "status": "待验收",
                         "next_step": status, "check": "原飞书会话续接", "review_on": "2026-12-06", "refs": refs}],
            "weekly": {"id": "R1.1", "why": status, "baseline": status, "options": []},
        }

    monkeypatch.setattr(research, "model_call", analyze)
    assert research.run_research(tmp_path, tmp_path, day)["status"] == "updated"
    path = tmp_path / ".mac" / "delivery-acceptance" / "operations" / "restart" / "report.json"
    path.parent.mkdir(parents=True)
    report = {
        "project_id": "p", "deployment": {"stage": "service_verified_pending_feishu",
                                            "record": ".mac/maintenance_launch/restart/status.json"},
        "status": "pending_real_ui", "delivery": {"status": "sent_with_receipt"}, "owner_review": {},
        "t4": {"status": "passed", "expected_pid_matches": True, "health_ok": True, "admin_http": 200,
               "feishu_ws": {"default": "connected"}, "sampled_at": "first"},
        "t5": {"thread_continuation": {"status": "blocked"}},
    }
    research.save(path, report)
    assert research.run_research(tmp_path, tmp_path, day)["weekly_report"] == "2026-W49"
    weekly, = (tmp_path / "weekly").iterdir()
    assert "已重启，原会话续接待验收" in weekly.read_text()
    assert "等待重启" not in weekly.read_text()
    report["t4"]["sampled_at"] = "second"
    research.save(path, report)
    assert research.run_research(tmp_path, tmp_path, day)["status"] == "unchanged"


def test_delivered_and_reviewed_change_stays_pending_until_real_checks(scripts):
    _, acceptance = scripts
    deployment = {"server_pid": 42, "server_started_at": 123.0, "runtime_version": VERSION,
                  "maintenance": True, "required_ui": list(acceptance.UI_CHECKS)}
    runtime = {"listener_pid": 42, "listener_started_at": 123.0, "health_ok": True, "admin_http": 200,
               "feishu_ws": {"default": "connected"}, "runtime_version": VERSION}
    notice = {"id": "outbox", "status": "sent", "provider_message_id": "message"}
    review = {"status": "completed", "outcome": "no_change"}
    observed = {"result_card": {"status": "passed", "evidence": "Opened the received card"}}
    report = acceptance.build_report("p", deployment, notice, review, runtime, observed, {})
    assert report["t4"]["status"] == "passed"
    assert report["status"] == "pending_real_ui"
    assert report["t5"]["thread_continuation"]["status"] == "pending"
    assert report["t5"]["mobile_dashboard"]["status"] == "pending"
    observed["mobile_dashboard"] = {"status": "blocked", "evidence": "Mobile interface unavailable"}
    assert acceptance.build_report("p", deployment, notice, review, runtime, observed, {})["status"] == "pending_real_ui"
    observed["mobile_dashboard"] = {"status": "failed", "evidence": "Mobile link was unavailable"}
    assert acceptance.build_report("p", deployment, notice, review, runtime, observed, {})["status"] == "ui_failed"


@pytest.fixture
def handoff(tmp_path, monkeypatch, scripts):
    _, acceptance = scripts
    bind = create_engine(f"sqlite:///{tmp_path / 'acceptance.db'}")
    old_tables = [table for table in SQLModel.metadata.sorted_tables
                  if table is not DeploymentAcceptance.__table__]
    SQLModel.metadata.create_all(bind, tables=old_tables)
    with Session(bind) as session:
        for project_id in ("p", "other"):
            session.add(Project(id=project_id, workspace_path=str(tmp_path)))
        session.commit()
    state = tmp_path / "acceptance"
    state.mkdir()
    binding = {"project_id": "p", "discover_from": "2026-12-05T00:00:00+00:00"}
    acceptance.save(state / "project.json", binding)
    deployment = {"record": "deployment-evidence.json", "stage": "restarted_pending_acceptance",
                  "maintenance": True, "server_pid": 42, "server_started_at": 123.0,
                  "runtime_version": VERSION,
                  "required_ui": ["result_card", "thread_continuation"]}
    monkeypatch.setattr(acceptance, "ROOT", tmp_path)
    monkeypatch.setattr(acceptance, "STATE", state)
    monkeypatch.chdir(tmp_path)
    database = importlib.import_module("mac_system.database")
    monkeypatch.setattr(database, "_engine", bind)
    return acceptance, bind, state, binding, deployment


def test_all_lead_providers_use_the_same_database_handoff(handoff, monkeypatch, capsys):
    acceptance, bind, state, _, deployment = handoff
    (state / "project.json").unlink()
    (acceptance.ROOT / deployment["record"]).write_text("Fixture deployment record")
    providers = ("codex", "dsh", "claude_code", "kimi_code")
    with Session(bind) as session:
        for provider in providers:
            session.add(Project(id=provider, workspace_path=str(acceptance.ROOT)))
        session.commit()
        for provider in providers:
            session.add(RootAgentSession(id=f"lead-{provider}", project_id=provider, provider=provider))
        session.commit()

    def command(*args):
        monkeypatch.setattr(sys, "argv", ["acceptance", *args])
        assert acceptance.main() == 0
        return json.loads(capsys.readouterr().out)

    def register(project_id, version=VERSION):
        return command("register", "release", "--project", project_id,
                       "--deployment-evidence", deployment["record"], "--server-pid", "42",
                       "--server-started-at", "123", "--runtime-version", version, "--ui", "result_card")

    for provider in providers:
        assert register(provider)["status"] == "registered"
        status = command("status", "release", "--project", provider)
        assert status["status"] == "pending_runtime"
        assert status["deployment"]["required_ui"] == ["result_card"]
        assert status["observations"] == {}
    assert not (state / "projects").exists()
    assert command("status", "--project", "other")["operations"] == {}
    with pytest.raises(SystemExit, match="2"):
        command("status", "release", "--project", "other")
    assert "does not belong to this project" in capsys.readouterr().err

    runtime = {"listener_pid": 42, "listener_started_at": 123.0, "health_ok": True,
               "admin_http": 200, "feishu_ws": {"default": "connected"}, "runtime_version": VERSION}
    monkeypatch.setattr(acceptance, "observe_runtime", lambda: runtime)
    monkeypatch.setattr(acceptance, "assess_handoff", lambda _: {"checks": []})
    assert command()["projects"] == {
        provider: {"operations": {"release": "pending_real_ui"}} for provider in providers
    }
    for provider in providers:
        report = acceptance.load(state / "projects" / provider / "operations" / "release" / "report.json")
        assert report["project_id"] == provider
        assert report["t4"]["runtime_version_check"]["status"] == "matched"

    for provider in providers:
        with Session(bind) as session:
            assert session.get(DeploymentAcceptance, (provider, "release")).observations == {}
        command("observe", "release", "result_card", "passed", "--project", provider,
                "--evidence", f"Fixture card for {provider}")
        assert register(provider)["status"] == "registered"
        status = command("status", "release", "--project", provider)
        assert status["status"] == "passed"
        assert status["t5"]["result_card"]["evidence"] == f"Fixture card for {provider}"
    with pytest.raises(SystemExit, match="2"):
        register("codex", OTHER_VERSION)
    assert "different deployment" in capsys.readouterr().err


@pytest.mark.parametrize("notice_status", [None, "pending", "terminal_failed"])
def test_database_acceptance_is_independent_of_delivery_and_owner(handoff, monkeypatch, notice_status):
    acceptance, bind, state, binding, deployment = handoff
    publish_deployment(bind, "p", "deploy", deployment)
    publish_deployment(bind, "other", "deploy", {**deployment, "server_pid": 87})
    publish_deployment(bind, "other", "other-only", deployment)
    with Session(bind) as session:
        if notice_status is not None:
            session.add(NotificationOutbox(id="notice", project_id="p", recipient_id="chat",
                                           intent_type="maintenance", dedupe_key="maintenance:deploy:restored",
                                           status=notice_status))
        session.commit()
    runtime = {"listener_pid": 42, "listener_started_at": 123.0, "health_ok": True,
               "admin_http": 200, "feishu_ws": {"default": "connected"}, "runtime_version": VERSION}
    monkeypatch.setattr(acceptance, "observe_runtime", lambda: runtime)
    assert acceptance.collect(acceptance.ROOT, state, binding, bind) == {"deploy": "pending_real_ui"}

    for check in deployment["required_ui"]:
        monkeypatch.setattr(sys, "argv", ["acceptance", "observe", "deploy", check, "passed",
                                        "--evidence", f"Fixture for {check}"])
        assert acceptance.main() == 0
    path = state / "operations" / "deploy" / "report.json"
    report = acceptance.load(path)
    assert report["deployment"] == deployment
    assert report["status"] == "passed"
    assert report["delivery"]["status"] == (notice_status or "unverified")
    assert report["owner_review"] is None

    publish_deployment(bind, "p", "deploy", deployment)
    with pytest.raises(ValueError, match="different deployment"):
        publish_deployment(bind, "p", "deploy", {**deployment, "server_started_at": 456.0})
    with Session(bind) as session:
        row = session.get(DeploymentAcceptance, ("p", "deploy"))
        assert row.result == {key: report[key] for key in ("status", "t4", "t5")}
        assert row.observations == report["t5"]
        assert session.get(DeploymentAcceptance, ("other", "deploy")).result == {}
    path.write_text("{")
    runtime["listener_started_at"] = 999.0
    assert acceptance.collect(acceptance.ROOT, state, binding, bind) == {"deploy": "passed"}
    assert acceptance.load(path) == report


@pytest.mark.parametrize(("started_at", "version", "version_status"), [
    (999.0, VERSION, "matched"),
    (123.0, OTHER_VERSION, "mismatch"),
    (123.0, None, "observed_missing"),
])
def test_new_instance_or_version_cannot_supply_evidence_for_previous_deployment(
    handoff, monkeypatch, started_at, version, version_status
):
    acceptance, bind, state, binding, deployment = handoff
    publish_deployment(bind, "p", "deploy", deployment)
    runtime = {"listener_pid": 42, "listener_started_at": 123.0, "health_ok": True,
               "admin_http": 200, "feishu_ws": {"default": "connected"}, "runtime_version": VERSION}
    monkeypatch.setattr(acceptance, "observe_runtime", lambda: runtime)
    assert acceptance.collect(acceptance.ROOT, state, binding, bind) == {"deploy": "pending_real_ui"}
    runtime.update(listener_started_at=started_at, runtime_version=version)
    args = ["acceptance", "observe", "deploy", "result_card", "passed", "--evidence", "Wrong runtime"]
    monkeypatch.setattr(sys, "argv", args)
    for status in ("passed", "failed"):
        args[4] = status
        with pytest.raises(SystemExit, match="2"):
            acceptance.main()
    with Session(bind) as session:
        assert session.get(DeploymentAcceptance, ("p", "deploy")).observations == {}
    args[4] = "blocked"
    assert acceptance.main() == 0
    report = acceptance.load(state / "operations" / "deploy" / "report.json")
    assert report["status"] == "runtime_unverified"
    assert report["t4"]["expected_pid_matches"] == (started_at == 123.0)
    assert report["t4"]["runtime_version_check"]["status"] == version_status
    assert report["last_passed_t4"]["runtime_version_check"]["status"] == "matched"
    assert report["t5"]["result_card"]["status"] == "blocked"


def test_legacy_acceptance_keeps_history_without_recording_new_ui_results(handoff, monkeypatch):
    acceptance, bind, state, binding, deployment = handoff
    deployment.pop("runtime_version")
    t4 = {"listener_pid": 42, "listener_started_at": 123.0, "health_ok": True,
          "admin_http": 200, "feishu_ws": {"default": "connected"}, "status": "passed"}
    t5 = {name: {"status": "passed"} for name in deployment["required_ui"]}
    publish_deployment(bind, "p", "complete", deployment)
    with Session(bind) as session:
        row = session.get(DeploymentAcceptance, ("p", "complete"))
        row.observations = t5
        row.result = {"status": "passed", "t4": t4, "t5": t5}
        session.commit()

    directory = state / "operations" / "pending"
    directory.mkdir(parents=True)
    acceptance.save(directory / "deployment.json", deployment)
    monkeypatch.setattr(acceptance, "observe_runtime", lambda: {**t4, "runtime_version": VERSION})
    assert acceptance.collect(acceptance.ROOT, state, binding, bind) == {
        "complete": "passed", "pending": "runtime_unverified",
    }
    for operation in ("complete", "pending"):
        report = acceptance.load(state / "operations" / operation / "report.json")
        assert report["t4"]["runtime_version_check"]["status"] == "expected_missing"
    monkeypatch.setattr(sys, "argv", ["acceptance", "observe", "pending", "result_card", "passed",
                                    "--evidence", "Version is unknown"])
    with pytest.raises(SystemExit, match="2"):
        acceptance.main()
    assert not (directory / "ui-observations.json").exists()
    monkeypatch.setattr(sys, "argv", ["acceptance", "status", "pending"])
    assert acceptance.main() == 0


def test_scheduled_agent_claims_sqlite_handoff_without_changing_ui_observations(handoff, monkeypatch, capsys):
    import fcntl

    acceptance, bind, state, _, deployment = handoff
    publish_deployment(bind, "p", "deploy", deployment)
    with Session(bind) as session:
        row = session.get(DeploymentAcceptance, ("p", "deploy"))
        row.observations = {"result_card": {"status": "blocked", "evidence": "private UI evidence"}}
        session.commit()
    runtime = {"listener_pid": 42, "listener_started_at": 123.0, "health_ok": True,
               "admin_http": 200, "feishu_ws": {"default": "connected"}, "runtime_version": VERSION}
    monkeypatch.setattr(acceptance, "observe_runtime", lambda: runtime)
    monkeypatch.setattr(sys, "argv", ["acceptance"])
    role_file = acceptance.ROOT / "agent_roles" / "delivery_acceptance.toml"
    role_file.parent.mkdir()
    role_file.write_text('developer_instructions = "Fixture role"')
    calls = []

    def model(_directory, prompt, payload, _schema, _name):
        assert prompt.startswith("Fixture role")
        with (state / "lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            assert acceptance.claim_agent_check(bind, {"p": {"operations": {"deploy": "pending_real_ui"}}}) is None
        assert payload == {"project_id": "p", "operation_id": "deploy", "claim_id": payload["claim_id"],
                           "runtime_version_check": "matched", "t4_status": "passed",
                           "t5_status_by_check": {"result_card": "blocked", "thread_continuation": "pending"},
                           "feishu_ui_access": "unavailable_to_scheduled_agent"}
        calls.append(payload["claim_id"])
        return {"claim_id": payload["claim_id"],
                "checks": [{"name": name, "next_action": "Observe in Feishu"}
                           for name in payload["t5_status_by_check"]]}

    monkeypatch.setattr(acceptance, "model_call", model)
    assert acceptance.main() == 0
    first = json.loads(capsys.readouterr().out)
    assert first["agent"]["status"] == "reported"
    assert acceptance.main() == 0
    assert "agent" not in json.loads(capsys.readouterr().out)
    assert calls == [first["agent"]["claim_id"]]
    report = acceptance.load(state / "operations" / "deploy" / "report.json")
    with Session(bind) as session:
        row = session.get(DeploymentAcceptance, ("p", "deploy"))
        assert row.result["status"] == "pending_real_ui"
        assert row.result["agent"] == report["agent"]
        assert row.result["agent"]["received_at"]
        assert row.observations == {"result_card": {"status": "blocked", "evidence": "private UI evidence"}}


@pytest.mark.parametrize("first_outcome", ["failed", "expired", "stale"])
def test_agent_retry_and_runtime_change(handoff, monkeypatch, capsys, first_outcome):
    acceptance, bind, _, _, deployment = handoff
    publish_deployment(bind, "p", "deploy", deployment)
    runtime = {"listener_pid": 42, "listener_started_at": 123.0, "health_ok": True,
               "admin_http": 200, "feishu_ws": {"default": "connected"}, "runtime_version": VERSION}
    monkeypatch.setattr(acceptance, "observe_runtime", lambda: runtime)
    monkeypatch.setattr(sys, "argv", ["acceptance"])
    calls = []

    def assess(payload):
        calls.append(payload["claim_id"])
        if first_outcome == "stale":
            runtime["runtime_version"] = OTHER_VERSION
            return {"checks": []}
        raise RuntimeError("model failed")

    monkeypatch.setattr(acceptance, "assess_handoff", assess)
    if first_outcome == "expired":
        with Session(bind) as session:
            row = session.get(DeploymentAcceptance, ("p", "deploy"))
            row.result = {"agent": {"status": "running", "attempts": 1,
                                    "claimed_at": "2026-01-01T00:00:00+00:00", "claim_id": "lost"}}
            session.commit()
    for _ in range(3):
        assert acceptance.main() == 0
        capsys.readouterr()
    with Session(bind) as session:
        row = session.get(DeploymentAcceptance, ("p", "deploy"))
        if first_outcome == "stale":
            assert len(calls) == 1
            assert row.result["status"] == "runtime_unverified"
            assert row.result["agent"]["status"] == "stale"
            assert row.result["agent"]["received_at"]
        else:
            assert len(set(calls)) == (2 if first_outcome == "failed" else 1)
            assert row.result["agent"]["status"] == "failed"
            assert row.result["agent"]["attempts"] == 2
            assert "received_at" not in row.result["agent"]
        assert row.observations == {}
