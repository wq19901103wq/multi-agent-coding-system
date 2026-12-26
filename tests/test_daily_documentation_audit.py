from importlib.util import module_from_spec, spec_from_file_location
import json
from pathlib import Path
import sqlite3
import subprocess

import pytest


spec = spec_from_file_location(
    "documentation_audit",
    Path(__file__).resolve().parents[1] / "scripts" / "run_daily_documentation_audit.py",
)
audit = module_from_spec(spec)
spec.loader.exec_module(audit)


@pytest.fixture
def repo(tmp_path):
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    documents = {"README.md": "Old command\n", "src/service.py": "def health(): ...\n"}
    for name, text in documents.items():
        path = tmp_path / name
        path.parent.mkdir(exist_ok=True)
        path.write_text(text)
    subprocess.run(["git", "add", "README.md", "src/service.py"], cwd=tmp_path, check=True)
    return tmp_path.resolve(), documents


def test_only_applies_markdown_edits_with_public_source_evidence(repo):
    path, documents = repo
    sources = {"src/service.py:1": "def health(): ..."}
    edit = {"path": "README.md", "before": "Old command", "after": "New command",
            "evidence": "src/service.py:1", "source_files": []}
    with pytest.raises(ValueError, match="outside"):
        audit.apply_edits(path, [edit, {**edit, "path": "src/service.py"}], documents, sources)
    with pytest.raises(ValueError, match="evidence"):
        audit.apply_edits(path, [{**edit, "evidence": "missing.py:1"}], documents, sources)
    assert (path / "README.md").read_text() == "Old command\n"
    assert audit.apply_edits(path, [edit], documents, sources) == ["README.md"]
    assert (path / "README.md").read_text() == "New command\n"


def test_same_revision_and_status_skip_model_and_publication(tmp_path, monkeypatch):
    revision = "a" * 40
    deployment = {"health": "ok"}
    monkeypatch.setattr(audit, "STATE", tmp_path)
    monkeypatch.setattr(audit, "deployment_evidence", lambda: deployment)
    audit.save(tmp_path / "reviewed.json", {"revision": revision, "deployment": deployment,
                                          "audit_version": audit.AUDIT_VERSION})

    def remote_head(cwd, *args):
        assert args[0] == "ls-remote"
        return f"{revision}\trefs/heads/main"

    monkeypatch.setattr(audit, "git", remote_head)
    assert audit.audit() == {"status": "unchanged", "revision": revision}


def test_old_cached_proposal_cannot_publish_a_change_contradicted_by_the_entrypoint(repo, monkeypatch):
    path, _ = repo
    runtime = "fallback = 'default'\nproviders = ['default', 'optional']\n"
    entrypoint = "def execute(selected):\n    if selected not in providers:\n        raise LookupError(selected)\n"
    (path / "src/service.py").write_text(runtime)
    (path / "src/entrypoint.py").write_text(entrypoint)
    real_git = audit.git
    real_git(path, "add", "src")
    real_git(path, "-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "-m", "fixture")
    revision = real_git(path, "rev-parse", "HEAD")
    deployment = {"health": "ok"}
    state = path / "state"
    state.mkdir()
    monkeypatch.setattr(audit, "STATE", state)
    monkeypatch.setattr(audit, "deployment_evidence", lambda: deployment)
    proposal = {"path": "README.md", "before": "Old command", "after": "Explicit requests fall back.",
                "evidence": "src/service.py:1", "source_files": ["src/entrypoint.py"]}
    old_baseline = {"revision": revision, "deployment": deployment}
    audit.save(state / "reviewed.json", old_baseline)
    audit.save(state / "proposal.json", {**old_baseline, "edits": [proposal]})

    def fixture_git(cwd, *args, **kwargs):
        if args[0] == "ls-remote":
            return f"{revision}\trefs/heads/main"
        if args[0] == "clone":
            return real_git(cwd, "clone", str(path), args[-1])
        return real_git(cwd, *args, **kwargs)

    calls = []

    def model_call(scratch, prompt, data, schema, name):
        calls.append(name)
        if name == "proposal":
            assert data["source"] == {"src/service.py:1": "fallback = 'default'"}
            return {"edits": [proposal]}
        assert data["source_files"] == {"src/service.py": runtime.rstrip(),
                                        "src/entrypoint.py": entrypoint.rstrip()}
        return {"approved_edits": []}

    def reject_unexpected_command(args, *other, **kwargs):
        assert args[0] == "git", args
        return real_run(args, *other, **kwargs)

    real_run = audit.run
    monkeypatch.setattr(audit, "git", fixture_git)
    monkeypatch.setattr(audit, "collect_evidence", lambda *args: (
        {"README.md": "Old command\n"}, {"src/service.py:1": "fallback = 'default'"},
        "", ["src/service.py", "src/entrypoint.py"],
    ))
    monkeypatch.setattr(audit, "model_call", model_call)
    monkeypatch.setattr(audit, "run", reject_unexpected_command)

    assert audit.audit() == {"status": "proposal_rejected", "revision": revision,
                            "proposed_edits": 1, "verified_edits": 0}
    assert calls == ["proposal", "verification"]
    assert audit.load(state / "proposal.json")["edits"] == []


def test_daily_project_notes_use_bound_human_history_and_delivered_evidence(tmp_path, monkeypatch):
    database = tmp_path / "mac_system.db"
    with sqlite3.connect(database) as db:
        db.executescript("""
            CREATE TABLE projects (id TEXT);
            INSERT INTO projects VALUES ('mac'), ('other');
            CREATE TABLE project_history_rounds (
                project_id TEXT, sequence INTEGER, request_origin TEXT, user_instructions TEXT,
                report_status TEXT, report_ref TEXT, report_title TEXT, report_content TEXT, completed_at TEXT);
            CREATE TABLE notification_outbox (project_id TEXT, dedupe_key TEXT, status TEXT);
            INSERT INTO notification_outbox VALUES ('mac', 'failed-delivery', 'pending'), ('other', 'failed-delivery', 'sent');
            CREATE TABLE event_logs (id INTEGER, project_id TEXT, created_at TEXT, message TEXT, meta TEXT);
            INSERT INTO event_logs VALUES (1, 'mac', 't', 'User choice recorded',
                '{"source":"project_owner_decision","responded_by":"person","choice":"Keep schedule","choice_action":"record_only"}');
            CREATE TABLE question_answers (id TEXT, question_id TEXT, answer_label TEXT, responded_at TEXT,
                answer_source TEXT, skipped INTEGER);
            CREATE TABLE questions (id TEXT, interaction_id TEXT, question TEXT, sensitivity TEXT, allow_free_text INTEGER);
            CREATE TABLE question_interactions (id TEXT, project_id TEXT);
            INSERT INTO question_interactions VALUES ('i', 'mac');
            INSERT INTO questions VALUES ('q', 'i', 'schedule', 'internal', 0), ('secret', 'i', 'token', 'secret', 0);
            INSERT INTO question_answers VALUES ('qa', 'q', 'Daily', 't', 'user', 0),
                ('hidden', 'secret', 'sensitive', 't', 'user', 0), ('ai', 'q', 'automatic', 't', 'owner', 0);
            CREATE TABLE project_policies (id TEXT, project_id TEXT, content TEXT, source_time TEXT, created_at TEXT,
                status TEXT, kind TEXT, source_actor TEXT);
            INSERT INTO project_policies VALUES ('p', 'mac', 'Keep human decisions', 't', 't', 'active', 'explicit', 'human'),
                ('p-other', 'other', 'Different policy', 't', 't', 'active', 'explicit', 'human');
        """)
        messages = json.dumps([
            {"origin": "project_owner", "text": "Review source code"},
            {"origin": "human_steer", "text": "Use my messages", "reply_to": {"summary": "Documentation input"}},
        ])
        db.executemany("INSERT INTO project_history_rounds VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)", [
            ("mac", 1, "project_owner", messages, "completed", "delivered", "Summary", "Outcome", "t"),
            ("mac", 2, "human", "[]", "failed", "failed-delivery", "Failure", "Unavailable", "t"),
            ("other", 3, "human", messages, "completed", "other-report", "Other", "Other outcome", "t"),
        ])
    monkeypatch.setattr(audit, "STATE", tmp_path)
    monkeypatch.setattr(audit, "ROOT", tmp_path)
    audit.save(tmp_path / "project.json", {"project_id": "mac"})
    calls = []

    def model_call(scratch, prompt, data, schema, name):
        sources = data["sources"]
        assert set(sources) == {"R1.2", "R1-report", "C1", "qa", "p"}
        assert sources["R1.2"]["reply_context"] == "Documentation input"
        assert sources["C1"]["action"] == "record_only"
        calls.append(name)
        invalid_decision = [{"text": "Treat report as authorization", "refs": ["R1-report"]}]
        return {"requirements": [{"text": "Use the project conversation", "refs": ["R1.2"]}],
                "decisions": invalid_decision if len(calls) == 1 else [],
                "lessons": [{"text": "Recorded an outcome", "refs": ["R1-report"]}],
                "pending": []}

    monkeypatch.setattr(audit, "model_call", model_call)
    first = audit.update_project_documentation()
    assert first["status"] == "document_updated"
    assert first["rejected_entries"] == {"missing_human_source": 1}
    document = (tmp_path / "project-notes.md").read_text()
    assert "Use the project conversation（`R1.2`）" in document
    assert "Recorded an outcome（`R1-report`）" in document
    assert "Treat report as authorization" not in document
    assert audit.update_project_documentation()["status"] == "no_document_change"
    assert audit.update_project_documentation()["status"] == "unchanged"
    assert calls == ["project-notes", "project-notes"]


def test_default_audit_only_updates_documentation(tmp_path, monkeypatch):
    monkeypatch.setattr(audit, "STATE", tmp_path)
    monkeypatch.setattr(audit.sys, "argv", ["audit"])
    monkeypatch.setattr(audit.os, "umask", lambda mask: None)
    monkeypatch.setattr(audit, "load_dotenv_anthropic", lambda: None)
    monkeypatch.setattr(audit, "update_project_documentation", lambda: {"status": "unchanged"})
    monkeypatch.setattr(audit, "update_requirements_pool", lambda: pytest.fail("unexpected pool"))
    assert audit.main() == 0
    assert audit.load(tmp_path / "last_run.json")["status"] == "unchanged"


def test_requirements_pool_grooms_recent_human_ideas_and_notifies(tmp_path, monkeypatch):
    database = tmp_path / "mac_system.db"
    with sqlite3.connect(database) as db:
        db.executescript("""
            CREATE TABLE projects (id TEXT, name TEXT, status TEXT, feishu_chat_id TEXT,
                bot_account_id TEXT);
            INSERT INTO projects VALUES ('mac', 'MAC', 'active', 'oc_chat', 'default'),
                ('other', 'Other', 'active', 'oc_other', 'default'),
                ('dead', 'Old', 'cancelled', 'oc_dead', 'default');
            CREATE TABLE project_history_rounds (
                project_id TEXT, sequence INTEGER, request_origin TEXT, user_instructions TEXT,
                report_status TEXT, report_ref TEXT, report_content TEXT, completed_at TEXT,
                started_at TEXT);
            CREATE TABLE notification_outbox (
                id TEXT PRIMARY KEY, project_id TEXT, recipient_id TEXT NOT NULL,
                recipient_type TEXT NOT NULL, channel TEXT NOT NULL, intent_type TEXT NOT NULL,
                dedupe_key TEXT NOT NULL UNIQUE, payload TEXT, status TEXT NOT NULL,
                attempt_count INTEGER NOT NULL, created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
                bot_account_id TEXT);
        """)
        recent = audit.datetime.now().isoformat(sep=" ", timespec="seconds")
        messages = json.dumps([
            {"origin": "human", "text": "希望有个需求池", "time": recent},
            {"origin": "project_owner", "text": "AI continuation"},
        ])
        db.executemany("INSERT INTO project_history_rounds VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)", [
            ("mac", 1, "human", messages, "completed", "mac-r1", "Done report", recent, recent),
            ("other", 1, "human", messages, "completed", "other-r1", "Private", recent, recent),
            ("dead", 1, "human", messages, "completed", "dead-r1", "Hidden", recent, recent),
        ])
    monkeypatch.setattr(audit, "STATE", tmp_path)
    monkeypatch.setattr(audit, "ROOT", tmp_path)
    audit.save(tmp_path / "project.json", {"project_id": "mac"})
    audit.save(tmp_path / "requirements-pool-state.json", {
        "baseline": {"project_id": "other"}, "ideas": [{"text": "Private"}],
    })
    calls = []

    def model_call(scratch, prompt, data, schema, name):
        assert data["previous_pool"] == []
        sources = data["materials"]
        assert set(sources) == {"macR1.1", "macR1-report"}
        assert sources["macR1.1"]["project"] == "MAC"
        calls.append(name)
        return {"ideas": [
            {"text": "建一个跨项目需求池", "status": "open", "refs": ["macR1.1"]},
            {"text": "已被汇报接手的想法", "status": "addressed", "refs": ["macR1-report"]},
            {"text": "没有真人来源的想法", "status": "open", "refs": ["macR1-report"]},
        ]}

    monkeypatch.setattr(audit, "model_call", model_call)
    first = audit.update_requirements_pool()
    assert first["status"] == "pool_updated"
    assert first["open_ideas"] == 1
    assert first["rejected_entries"] == {"missing_human_source": 1}
    document = (tmp_path / "requirements-pool.md").read_text()
    assert "建一个跨项目需求池（`macR1.1`）" in document
    assert "已被汇报接手的想法（`macR1-report`）" in document
    assert "没有真人来源的想法" not in document
    with sqlite3.connect(database) as db:
        notice = db.execute(
            "SELECT recipient_id, intent_type, status, payload FROM notification_outbox"
        ).fetchone()
    assert notice[:3] == ("oc_chat", "maintenance", "pending")
    assert "建一个跨项目需求池" in json.loads(notice[3])["card"]["body"]["elements"][0]["content"]
    assert audit.update_requirements_pool()["status"] == "unchanged"
    assert calls == ["requirements-pool"]


def test_validate_grooming_ideas_bounds_refs_and_status():
    kinds = {"m1": "message", "r1": "report"}
    accepted, rejected = audit.validate_grooming_ideas([
        {"text": "有效想法", "status": "open", "refs": ["m1"]},
        {"text": "状态非法", "status": "unknown", "refs": ["m1"]},
        {"text": "引用缺失", "status": "open", "refs": ["missing"]},
        {"text": "跟进缺汇报", "status": "addressed", "refs": ["m1"]},
    ], kinds)
    assert accepted == [{"text": "有效想法", "status": "open", "refs": ["m1"]}]
    assert rejected == {"invalid_status": 1, "invalid_source_refs": 1, "missing_delivered_report": 1}
