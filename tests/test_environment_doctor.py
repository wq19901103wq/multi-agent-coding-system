import asyncio
import json
from datetime import datetime, timedelta

import pytest
from sqlmodel import Session, select

from mac_system.agents import environment_doctor as doctor, verification_shell
from mac_system.agents.root_runtime import ToolContext
from mac_system.core.delegation import RSI_KEY, environment_scope, learned_checks, recent_failures
from mac_system.models import AgentSession, Project
from scripts.report_harness_rsi import build_report
from tests.test_root_agent import _dispatch_fixture, _job, _worker_call, root_context as root_context


def test_only_regular_root_markers_and_distinct_shell_paths(tmp_path, monkeypatch):
    project = tmp_path / "project"
    project.mkdir()
    for name in ("package.json", "pnpm-lock.yaml", "Cargo.toml", "go.mod", "Gemfile"):
        (project / name).write_text("private data $(touch unexpected)")
    (project / "requirements.txt").symlink_to(project / "package.json")
    (project / "yarn.lock").mkdir()
    (project / "yarn.lock" / "pyproject.toml").touch()
    for tool in ("node", "git"):
        (tmp_path / tool).touch(mode=0o755)
    monkeypatch.setenv("PATH", str(tmp_path))
    monkeypatch.setattr(verification_shell, "search_path", lambda: str(project))
    report = doctor.preview(project, offline=True, native=True)
    assert report["tools_by_file"] == {"package.json": "node", "pnpm-lock.yaml": "pnpm",
                                       "Cargo.toml": "cargo", "go.mod": "go", "Gemfile": "bundle"}
    missing = ["bundle", "cargo", "go", "pnpm", "rg"]
    assert report["verify_shell"]["missing_on_path"] == sorted(missing + ["git", "node"])
    assert report["native_shell"] == {"status": "unverified", "missing_on_launch_path": missing}
    assert report["node_modules"] == "no local directory"
    assert "private data" not in str(report) and str(tmp_path) not in str(report)
    (project / "node_modules").mkdir()
    assert "node_modules" not in doctor.preview(project, offline=True, native=False)


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["timeout", "exit", "noise", "truncated"])
async def test_failed_probe_is_unknown_and_does_not_forward_output(tmp_path, monkeypatch, failure):
    (tmp_path / "uv.lock").touch()

    async def probe(work, command, timeout):
        assert 0 < timeout <= 0.5
        if failure == "timeout":
            raise ValueError("private details")
        return {"exit_code": int(failure == "exit"), "truncated": failure == "truncated",
                "output": "private details" if failure == "noise" else "missing"}

    monkeypatch.setattr(verification_shell, "verify_shell", probe)
    report = await doctor.check_worker(tmp_path, snapshot=True, offline=True, native=False, timeout=0.5)
    assert report["verify_shell"]["python3_modules"] == {"pytest": "unknown"}
    assert "private" not in str(report["verify_shell"])


@pytest.mark.asyncio
@pytest.mark.parametrize("writer", [False, True])
async def test_diagnosis_before_provider_and_in_receipt(root_context, monkeypatch, writer):
    session, engine = root_context
    await engine.multi_agent_mode("proj-root", "rsi on")
    probes = []
    prompts = []

    async def probe(work, command, timeout):
        assert work != workspace and not (work / ".git").exists()
        assert (work / "pyproject.toml").exists() and not (work / "go.mod").exists()
        assert "-I" in command and "find_spec" in command and "private" not in command
        assert 0 < timeout <= 2
        probes.append(work)
        return {"exit_code": 0, "truncated": False, "output": "missing\n"}

    async def run(name, worktree, system_prompt, mcp_endpoint, **kwargs):
        assert probes == [worktree] and mcp_endpoint["verify_shell"]
        prompts.append(system_prompt)
        if writer:
            (worktree / "fix.py").write_text("value = 1\n")
        return "done"

    monkeypatch.setattr(verification_shell, "AVAILABLE", True)
    monkeypatch.setattr(verification_shell, "verify_shell", probe)
    workspace, roster, send = _dispatch_fixture(root_context, "codex", run)
    (workspace / "pyproject.toml").write_text("private data")
    (workspace / ".gitignore").write_text("go.mod\n")
    (workspace / "go.mod").touch()
    worker = engine.runtime.providers["new_worker"]
    worker.delegation_tools = ("read_files", "shell")
    worker.verification_via_mcp = not writer
    preview = roster({}, ToolContext("thread", "turn", "roster", "list_agents"))["environment"]
    assert preview["tools_by_file"]["go.mod"] == "go" and ".git" in preview["private_copy"]
    assert "verify_shell" in preview and ("native_shell" in preview) == writer and not probes
    job = _job("repair" if writer else "review", "new_worker", *(["fix.py"] if writer else []))
    await send("start", {**job, "requires": ["shell"]}, action="start")
    reply = await send("collect", task_name=job["task_name"], action="result", wait_seconds=5)
    assert reply["success"], reply
    report = reply["results"][0]["environment"]
    assert report["tools_by_file"] == {"pyproject.toml": "python3"}
    assert report["verify_shell"]["python3_modules"] == {"pytest": "missing"}
    assert "excluded" in report["git_metadata"] and ("native_shell" in report) == writer
    assert len(prompts) == 1 and json.dumps(report) in prompts[0] and "private data" not in prompts[0]
    assert session.exec(select(AgentSession)).one().result["environment"] == report


@pytest.mark.asyncio
async def test_text_and_native_review_do_not_run_offline_probe(root_context, monkeypatch):
    _, engine = root_context
    await engine.multi_agent_mode("proj-root", "rsi on")

    async def run(name, system_prompt, mcp_endpoint, **kwargs):
        assert "verify_shell" not in system_prompt and "verify_shell" not in mcp_endpoint
        return "done"

    workspace, _, send = _dispatch_fixture(root_context, "codex", run)
    (workspace / "pytest.ini").touch()
    engine.runtime.providers["new_worker"].delegation_tools = ("shell",)
    monkeypatch.setattr(verification_shell, "verify_shell", lambda *args: pytest.fail("unexpected probe"))
    reply = await send("both", {**_job("text", "new_worker"), "requires": []},
                       {**_job("review", "new_worker"), "requires": ["shell"]})
    assert reply["success"], reply
    text, native = reply["results"]
    assert "environment" not in text
    report = native["environment"]
    assert report["native_shell"]["status"] == "unverified"
    assert "git_metadata" not in report and "verify_shell" not in report


@pytest.mark.asyncio
@pytest.mark.skipif(not verification_shell.AVAILABLE, reason="requires macOS sandbox-exec")
async def test_real_offline_lookup_ignores_project_startup_and_local_pytest(tmp_path):
    (tmp_path / "requirements.txt").touch()
    before = await doctor.check_worker(tmp_path, snapshot=True, offline=True, native=False, timeout=5)
    (tmp_path / "sitecustomize.py").write_text("print('unexpected startup')\n")
    (tmp_path / "pytest.py").write_text("raise RuntimeError('unexpected import')\n")
    after = await doctor.check_worker(tmp_path, snapshot=True, offline=True, native=False, timeout=5)
    assert before == after
    assert after["verify_shell"]["python3_modules"]["pytest"] in {"found", "missing"}


@pytest.mark.parametrize("command,code,output,expected", [
    ("ruff check .", 127, "/bin/sh: ruff: command not found", "ruff"),
    ("rg example", 127, "/bin/sh: rg: command not found", "rg"),
    ("python3 -m pytest", 1, "/bin/python3: No module named pytest", "python:pytest"),
    ("echo ruff", 127, "/bin/sh: ruff: command not found", None),
    ("ruff check .", 1, "/bin/sh: ruff: command not found", None),
    ("ruff check .", 127, "/bin/sh: mypy: command not found", None),
    ("python3 bad.py", 1, "ModuleNotFoundError: No module named 'private_module'", None),
    ("python3 bad.py", 1, "ModuleNotFoundError: No module named 'httpx.auth'", None),
    ("python3 bad.py", 0, "ModuleNotFoundError: No module named 'httpx'", None),
])
def test_only_direct_allowlisted_failures_nominate_checks(command, code, output, expected):
    result = {"exit_code": code, "output": output, "truncated": False}
    assert doctor.missing_dependency(command, result) == expected
    assert doctor.missing_dependency(command, dict(result, truncated=True)) is None


@pytest.mark.asyncio
async def test_learned_checks_are_revalidated_scoped_and_retired(root_context, monkeypatch, tmp_path):
    session, engine = root_context
    await engine.multi_agent_mode("proj-root", "rsi on")
    prompts = {}
    path = tmp_path / "offline-bin"
    path.mkdir()
    module_state = "missing"
    commands = {"ruff check private-file": (127, "/bin/sh: ruff: command not found"),
                "python3 private-file": (1, "private traceback\nModuleNotFoundError: No module named 'httpx'")}

    async def shell(work, command, timeout):
        if command in commands:
            code, output = commands[command]
        else:
            assert "find_spec" in command and command.endswith("httpx")
            code, output = 0, module_state
        return {"exit_code": code, "output": output, "truncated": False}

    async def run(name, system_prompt, task_prompt, mcp_endpoint, **kwargs):
        prompts[task_prompt] = system_prompt
        if task_prompt in ("Perform first", "Perform disabled", "Perform warned"):
            for command in commands:
                response = await _worker_call(mcp_endpoint, "verify_shell", command=command)
                assert not response["isError"]
        return "reviewed"

    monkeypatch.setattr(verification_shell, "AVAILABLE", True)
    monkeypatch.setattr(verification_shell, "verify_shell", shell)
    monkeypatch.setattr(verification_shell, "search_path", lambda: str(path))
    workspace, _, _ = _dispatch_fixture(root_context, "codex", run)
    worker = engine.runtime.providers["new_worker"]
    worker.verification_via_mcp = True
    worker.delegation_tools = ("shell",)

    async def turn(name):
        # Rebind both tools. Only receipts in the database survive across calls.
        engine.store.set_turn("proj-root", turn_id=name, status="running")
        roster, dispatch = engine._delegation_tools(session.get(Project, "proj-root"))
        listing = roster.handler({}, ToolContext("thread", name, name, "list_agents"))
        job = {**_job(name, "new_worker"), "requires": ["shell"]}
        reply = await dispatch.handler({"tasks": [job]}, ToolContext("thread", name, name, "delegate_tasks"))
        assert reply["success"], reply
        report = reply["results"][0]["environment"]["verify_shell"]
        row = engine.store.get_agent("proj-root", name)
        assert ("environment_scope" in row.result) == engine.settings.environment_learning
        preview = listing["environment"]["verify_shell"]
        assert preview.get("extra_checks") == report.get("extra_checks")
        assert "private" not in str(report)
        return report

    both = ["python:httpx", "ruff"]
    first = await turn("first")
    assert "extra_checks" not in first and first["feedback"]["missed"] == both
    assert learned_checks(engine.bind, "another-project", workspace) == ()
    assert learned_checks(engine.bind, "proj-root", tmp_path) == ()
    monkeypatch.setattr(engine.settings, "environment_learning", False)
    disabled = await turn("disabled")
    assert "extra_checks" not in disabled and "feedback" not in disabled
    monkeypatch.setattr(engine.settings, "environment_learning", True)
    warned = await turn("warned")
    assert warned["extra_checks"] == warned["feedback"]["additional_warnings"] == both
    assert warned["feedback"]["repeated_after_warning"] == both
    assert warned["feedback"]["verification"] == {"failed": 2, "passed": 0, "errors": 0}
    assert "repeat_warnings" not in warned
    assert (await turn("repeat"))["repeat_warnings"] == both
    assert "Avoid repeating the same blocked check" in prompts["Perform repeat"]
    assert "python:httpx" in prompts["Perform warned"] and "private-file" not in prompts["Perform warned"]
    assert "private traceback" not in prompts["Perform warned"]
    module_state = "unknown"
    (path / "ruff").touch(mode=0o755)
    partial = await turn("partial")
    assert partial["feedback"]["resolved"] == ["ruff"]
    assert partial["python3_modules"]["httpx"] == "unknown"
    assert "repeat_warnings" not in partial
    assert "Avoid repeating the same blocked check" not in prompts["Perform partial"]
    module_state = "found"
    recovered = await turn("recovered")
    assert recovered["extra_checks"] == recovered["feedback"]["resolved"] == ["python:httpx"]
    assert "extra_checks" not in await turn("later")


@pytest.mark.asyncio
@pytest.mark.parametrize("root_context", ["pooled"], indirect=True)
async def test_rsi_project_toggle_survives_rebind_and_defers_during_turn(root_context, monkeypatch, tmp_path):
    session, engine = root_context
    seen = {}

    async def shell(work, command, timeout):
        return {"exit_code": 127, "output": "/bin/sh: ruff: command not found", "truncated": False}

    async def run(name, task_prompt, system_prompt, mcp_endpoint, **kwargs):
        seen[task_prompt] = "Environment hints" in system_prompt
        assert not (await _worker_call(mcp_endpoint, "verify_shell", command="ruff check ."))["isError"]
        return "ok"

    monkeypatch.setattr(verification_shell, "AVAILABLE", True)
    monkeypatch.setattr(verification_shell, "verify_shell", shell)
    monkeypatch.setattr(verification_shell, "search_path", lambda: str(tmp_path))
    workspace, _, _ = _dispatch_fixture(root_context, "codex", run)
    worker = engine.runtime.providers["new_worker"]
    worker.verification_via_mcp = True
    worker.delegation_tools = ("shell",)
    other = Project(id="other", name="other", task_type="feature", description="other",
                    current_state="ACTIVE", execution_status="idle", workspace_path=str(workspace),
                    context={"orchestration_mode": "root_agent"})
    session.add(other)
    session.commit()
    engine.store.ensure("other", provider="codex")
    engine.store.set_native_thread("other", "other-thread")
    engine.store.set_turn("other", turn_id="other-turn", status="running")

    async def dispatch(project_id, name, enabled):
        # Bind a fresh engine and session, including after changing the saved setting.
        with Session(engine.bind) as fresh:
            rebound = type(engine)(fresh, engine.runtime, engine.settings)
            rebound._agent_config = engine._agent_config
            row = rebound.store.ensure(project_id)
            project = fresh.get(Project, project_id)
            roster, tool = rebound._delegation_tools(project)
            ctx = ToolContext(row.native_thread_id, row.active_turn_id, name, tool.name)
            assert ("environment" in roster.handler({}, ctx)) is enabled
            job = dict(_job(name, "new_worker"), requires=["shell"])
            reply = await tool.handler({"tasks": [job]}, ctx)
            assert reply["success"], reply
            assert seen["Perform " + name] is enabled
            assert ("environment" in reply["results"][0]) is enabled
            record = rebound.store.get_agent(project_id, name).result
            assert ("environment_scope" in record) is enabled
            assert ("environment" in record) is enabled
            return record

    async def next_turn(turn):
        engine.store.set_turn("proj-root", turn_id=None, status="idle")
        await engine._apply_turn_settings(session.get(Project, "proj-root"), engine.store.ensure("proj-root"))
        engine.store.set_turn("proj-root", turn_id=turn, status="running")

    await engine.multi_agent_mode("proj-root", "rsi on")
    assert engine.store.ensure("proj-root").next_turn_settings["context"][RSI_KEY] is True
    await dispatch("proj-root", "before", False)
    await next_turn("enabled")
    await dispatch("proj-root", "learn", True)
    await dispatch("other", "control", False)
    assert learned_checks(engine.bind, "other", workspace) == ()
    await engine.multi_agent_mode("proj-root", "rsi off")
    row = await dispatch("proj-root", "pending", True)
    assert row["environment"]["verify_shell"]["extra_checks"] == ["ruff"]
    await next_turn("disabled")
    await dispatch("proj-root", "after", False)
    assert build_report(engine.bind.url.database, "proj-root")["sample"]["tasks"] == 2
    assert build_report(engine.bind.url.database, "other")["sample"]["tasks"] == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["timeout", "provider", "tool"])
async def test_diagnostic_before_failure_survives(root_context, monkeypatch, failure):
    session, engine = root_context
    await engine.multi_agent_mode("proj-root", "rsi on")

    async def shell(work, command, timeout):
        if failure == "tool":
            raise ValueError("verification unavailable")
        return {"exit_code": 127, "output": "/bin/sh: ruff: command not found", "truncated": False}

    async def run(name, mcp_endpoint, **kwargs):
        reply = await _worker_call(mcp_endpoint, "verify_shell", command="ruff check local-file")
        if failure == "tool":
            assert reply["isError"]
            return "blocked"
        assert not reply["isError"]
        if failure == "timeout":
            raise asyncio.TimeoutError()
        raise RuntimeError("worker disconnected")

    monkeypatch.setattr(verification_shell, "AVAILABLE", True)
    monkeypatch.setattr(verification_shell, "verify_shell", shell)
    workspace, _, send = _dispatch_fixture(root_context, "codex", run)
    worker = engine.runtime.providers["new_worker"]
    worker.verification_via_mcp = True
    worker.delegation_tools = ("shell",)
    await send("start", dict(_job(failure, "new_worker"), requires=["shell"]), action="start")
    result = await send("collect", task_name=failure, action="result", wait_seconds=5)
    assert result["success"] is (failure == "tool"), result
    record = engine.store.get_agent("proj-root", failure).result
    assert record["environment_scope"] == environment_scope(workspace)
    fb = record["environment"]["verify_shell"]["feedback"]
    assert "local-file" not in str(fb) and "unavailable" not in str(fb)
    assert fb["verification"]["errors"] == int(failure == "tool")
    assert learned_checks(engine.bind, "proj-root", workspace) == (() if failure == "tool" else ("ruff",))


def test_learning_window_expires_and_ignores_unrelated_tasks(root_context, tmp_path):
    session, engine = root_context
    workspace = tmp_path / "project"
    root = engine.store.ensure("proj-root")
    now = datetime.utcnow()

    def add(name, seconds, scope, missing=None):
        event = {"observed_missing": [missing], "repeated_after_warning": [missing]} if missing else {}
        result = {"environment_scope": scope, "environment": {"verify_shell": {"feedback": event}}}
        session.add(AgentSession(id=name, project_id=root.project_id, root_agent_session_id=root.id,
                                 objective="test", task_name=name, provider="codex", access="read_only",
                                 status="completed", created_at=now - timedelta(seconds=seconds),
                                 result=result if scope else {}))

    here = environment_scope(workspace)
    add("old", 8 * 86400, here, "mypy")
    add("local", 500, here, "ruff")
    for i in range(22):
        add(f"unrelated-{i}", 100 + i, "elsewhere" if i % 2 else None, "pytest")
    session.commit()
    assert recent_failures(engine.bind, "proj-root", workspace) == {"ruff": True}
    for i in range(20):
        add(f"local-{i}", i, here)
    session.commit()
    assert learned_checks(engine.bind, "proj-root", workspace) == ()


@pytest.mark.asyncio
@pytest.mark.parametrize("root_context", ["pooled"], indirect=True)
@pytest.mark.skipif(not verification_shell.AVAILABLE, reason="requires macOS sandbox-exec")
async def test_repeat_advice_from_real_shell_to_report(root_context, monkeypatch, tmp_path):
    session, engine = root_context
    await engine.multi_agent_mode("proj-root", "rsi on")
    prompts = {}
    # Use the actual offline shell. Only the worker's choice of command is scripted.
    commands = {"first": "ruff --version", "warned": "ruff --version", "same": "ruff --version",
                "independent": "test -f example.txt", "other": "false", "skipped": None, "invalid": None}

    async def run(name, task_prompt, system_prompt, mcp_endpoint, **kwargs):
        step = task_prompt.split()[-1]
        prompts[step] = system_prompt
        if step == "invalid":
            rejected = await _worker_call(mcp_endpoint, "verify_shell")
            assert rejected["isError"] and "command" in str(rejected)
        elif command := commands[step]:
            reply = await _worker_call(mcp_endpoint, "verify_shell", command=command)
            assert not reply["isError"]
        return "done"

    offline = tmp_path / "offline-bin"
    offline.mkdir()
    monkeypatch.setattr(verification_shell, "search_path", lambda: str(offline))
    workspace, _, _ = _dispatch_fixture(root_context, "codex", run)
    (workspace / "example.txt").touch()
    worker = engine.runtime.providers["new_worker"]
    worker.verification_via_mcp = True
    worker.delegation_tools = ("shell",)
    reports = {}
    for step in commands:
        engine.store.set_turn("proj-root", turn_id=step, status="running")
        _, dispatch = engine._delegation_tools(session.get(Project, "proj-root"))
        ctx = ToolContext("thread", step, step, dispatch.name)
        job = dict(_job(step, "new_worker"), requires=["shell"])
        reply = await dispatch.handler({"tasks": [job]}, ctx)
        assert reply["success"], reply
        reports[step] = reply["results"][0]["environment"]["verify_shell"]
    assert reports["first"]["feedback"]["missed"] == ["ruff"]
    assert reports["warned"]["feedback"]["additional_warnings"] == ["ruff"]
    assert {s for s, p in prompts.items() if "Avoid repeating the same blocked check" in p} == {
        "same", "independent", "other", "skipped", "invalid"}
    assert reports["invalid"]["feedback"]["verification"] == {"passed": 0, "failed": 0, "errors": 1}
    assert reports["skipped"]["feedback"]["verification"] == {"passed": 0, "failed": 0, "errors": 0}
    report = build_report(engine.bind.url.database, "proj-root")
    coverage = report["coverage_same_observed_missing"]
    assert coverage["fixed"] == {"covered": 0, "total": 3}
    assert coverage["extended"] == {"covered": 2, "total": 3}
    assert report["repeat_warning_tasks"] == {
        "total": 5, "same_missing": 1, "some_check_passed": 1, "other_failures_only": 1,
        "no_verification": 1, "tool_error": 1, "unknown": 0}
    assert "example.txt" not in json.dumps(report)


@pytest.mark.asyncio
@pytest.mark.skipif(not verification_shell.AVAILABLE, reason="requires macOS sandbox-exec")
async def test_real_missing_command_adds_warning_over_static_baseline(tmp_path, monkeypatch):
    monkeypatch.setattr(verification_shell, "search_path", lambda: str(tmp_path))
    command = "ruff --version"
    result = await verification_shell.verify_shell(tmp_path, command, 5)
    candidate = doctor.missing_dependency(command, result)
    assert candidate == "ruff", result
    baseline = doctor.preview(tmp_path, offline=True, native=False)
    updated = await doctor.check_worker(tmp_path, snapshot=True, offline=True, native=False,
                                        timeout=5, learned=(candidate, "python:os.system", "../private"))
    assert "ruff" not in baseline["verify_shell"]["missing_on_path"]
    assert updated["verify_shell"]["extra_checks"] == ["ruff"]
    assert doctor.feedback(updated, set())["additional_warnings"] == ["ruff"]
