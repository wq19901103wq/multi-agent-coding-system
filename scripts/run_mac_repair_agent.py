#!/usr/bin/env python3
"""Scan MAC faults once and optionally produce an isolated repair proposal."""

import argparse
import ast
from collections import Counter
from contextlib import closing
from datetime import datetime, timedelta, timezone
from difflib import unified_diff
import fcntl
import hashlib
from importlib.util import module_from_spec, spec_from_file_location
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
from tempfile import TemporaryDirectory
from time import monotonic
import warnings
from urllib.error import HTTPError, URLError

from run_daily_documentation_audit import load, model_call, save
import service_watchdog as watchdog


ROOT = Path(__file__).resolve().parents[1]
AMBIGUOUS_PROGRESS = "feishu_progress_unconfirmed_post"
WECHAT_CONTEXT = "wechat_context_rejected"
FAULT_NAMES = {
    "continuation_exhausted": "原会话重试耗尽",
    "outbox_terminal_failed": "消息投递终止",
    AMBIGUOUS_PROGRESS: "飞书进度卡缺少回执，送达情况未知",
    WECHAT_CONTEXT: "微信会话已失效",
}
PROGRESS_FINDING = {
    "diagnosis": "飞书进度卡发送后缺少回执、可用更新目标和原始去重编号，无法确认是否已送达。",
    "plan": "不要补发这条旧卡。核对事发版本是否在首次发送前保存 UUID，检查后续状态卡回执。"
            "有更新卡片就取消旧进度，仍需重试时只在有效期内复用已有 UUID。",
    "regression": "tests/test_feishu_progress_recovery.py",
    "reference": "docs/mac-repair-agent.md#飞书进度卡回放",
}
RULES = {
    "continuation_exhausted": (
        ("src/mac_system/agents/codex_runtime.py", "CodexAppServerThread.run_turn"),
        ("tests/test_root_runtime.py", "test_continuation_controls_and_terminal_events"),
    ),
    "outbox_terminal_failed": (
        ("src/mac_system/core/project_service.py", "ProjectService.finish_notification"),
        ("tests/test_wechat_notifications.py", "test_delivery_failure_semantics"),
    ),
}
# Only a fixed class leaves SQLite. An expired claim does not identify
# whether the remote service actually accepted the POST.
OUTBOX_FAULTS = """
    SELECT seq, updated_at, CASE
        WHEN NOT json_valid(payload) THEN 'outbox_terminal_failed'
        WHEN channel = 'wechat' AND json_extract(payload, '$.context_rejected') = 1
             THEN 'wechat_context_rejected'
        WHEN channel = 'feishu' AND intent_type = 'progress' AND provider_message_id IS NULL
             AND last_error IN ('delivery claim expired during a card post; delivery outcome is ambiguous',
                                'service restarted during a card post; delivery outcome is ambiguous')
             AND coalesce(json_extract(payload, '$.delivery_uuid'), '') = ''
             AND coalesce(json_extract(payload, '$.update_message_id'), '') = ''
             THEN 'feishu_progress_unconfirmed_post'
        ELSE 'outbox_terminal_failed' END AS kind
    FROM (SELECT rowid AS seq, updated_at, channel, payload, intent_type, status, last_error, provider_message_id
          FROM notification_outbox {scope})
    WHERE status = 'terminal_failed' AND updated_at >= ? AND updated_at < ?
"""
EXHAUSTED_FAULTS = """
        SELECT seq, created_at, 'continuation_exhausted' FROM (
            SELECT rowid AS seq, created_at, message, meta FROM event_logs {scope}
        )
        WHERE created_at >= ? AND created_at < ?
          AND message = 'Root Agent event: mac/continuationRetry'
          AND CASE WHEN length(meta) <= 65536 AND json_valid(meta)
                   THEN json_extract(meta, '$.payload.phase') = 'exhausted'
                    AND json_extract(meta, '$.payload.attempt') > 0
                    AND json_extract(meta, '$.payload.stopReason')
                        IN ('attempt_limit', 'attempts_exhausted', 'wait_budget')
                   ELSE 0 END
"""
SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "required": ["decision", "edits"],
    "properties": {
        "decision": {"enum": ["candidate", "insufficient_evidence"]},
        "edits": {
            "type": "array", "maxItems": 2,
            "items": {
                "type": "object", "additionalProperties": False,
                "required": ["path", "before", "after"],
                "properties": {key: {"type": "string"} for key in ("path", "before", "after")},
            },
        },
    },
}
PROMPT = (
    "Use the aggregate fault and named excerpts to assess whether there is a reproducible "
    "MAC defect. Exhaustion and delivery failure can also be expected external failures. "
    "If evidence is insufficient, return insufficient_evidence and no edits. Otherwise "
    "return one minimal literal before/after replacement per path. Keep each edit inside "
    "the named function and cover the failure class in the test. Do not add data access, "
    "network calls, deployment changes, or tool execution. When present, previous describes "
    "the last proposal for this fault. A match means the excerpts now contain that change, "
    "not that it was deployed. Look for remaining gaps and do not repeat that fix."
)


def last_reports(state):
    """Only completed local observations advance the scan boundary."""
    reports = {}
    for kind in RULES:
        path = state / f"last-{kind}.json"
        if path.exists():
            reports[kind] = json.loads(path.read_text(encoding="utf-8"))
    return reports


def scan(database, now, previous=None):
    start = now - timedelta(hours=24)
    counts = dict.fromkeys((*RULES, AMBIGUOUS_PROGRESS, WECHAT_CONTEXT), 0)
    with closing(sqlite3.connect(f"{database.resolve().as_uri()}?mode=ro",
                                 uri=True, timeout=1)) as db:
        deadline = monotonic() + 2
        db.set_progress_handler(lambda: monotonic() >= deadline, 1000)

        def since_for(kind):
            prior = (previous or {}).get(kind)
            since = max(start, datetime.fromisoformat(prior["through"])) if prior else start
            return since.replace(tzinfo=None).isoformat(" ", timespec="microseconds")

        end = now.replace(tzinfo=None).isoformat(" ", timespec="microseconds")
        begin = start.replace(tzinfo=None).isoformat(" ", timespec="microseconds")
        # Bound the diagnostic sample only. Delivery uses its own durable cursor.
        since = {kind: since_for(kind) for kind in RULES}
        for query in (EXHAUSTED_FAULTS, OUTBOX_FAULTS):
            sample = query.format(scope="ORDER BY rowid DESC LIMIT 2048")
            for _, observed, kind in db.execute(sample, (begin, end)):
                if observed >= since.get(kind, begin):
                    counts[kind] += 1
    return counts


def git(repo, *args):
    environment = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    environment.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull)
    return subprocess.run(
        ["git", "--no-replace-objects", "--no-lazy-fetch", "-C", str(repo), *args],
        check=True, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=10,
        env=environment,
    ).stdout


def excerpt(source, symbol):
    node = ast.parse(source)
    for name in symbol.split("."):
        node = next(
            item for item in node.body
            if isinstance(item, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef))
            and item.name == name
        )
    start = min([node.lineno, *(item.lineno for item in node.decorator_list)]) - 1
    lines = source.splitlines(keepends=True)
    return ("".join(lines[:start]), "".join(lines[start:node.end_lineno]),
            "".join(lines[node.end_lineno:]))


def load_utility(name, path):
    spec = spec_from_file_location(
        name, ROOT / "src/mac_system" / path
    )
    module = module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def load_redactor():
    return load_utility("mac_repair_redaction", "utils/redaction.py").redact_text


def snapshot(repo, revision, kind, redact):
    sources = {}
    for path, symbol in RULES[kind]:
        blob = f"{revision}:{path}"
        if int(git(repo, "cat-file", "-s", blob)) > 512_000:
            raise ValueError("oversize snapshot")
        source = git(repo, "cat-file", "blob", blob).decode()
        if not source.endswith("\n") or "\r" in source:
            raise ValueError("unsupported line endings")
        parts = excerpt(source, symbol)
        if len(parts[1]) > 18_000 or redact(parts[1]) != parts[1]:
            raise ValueError("excerpt unavailable")
        sources[path] = (symbol, parts)
    return sources


def fingerprint(excerpts):
    return hashlib.sha256(json.dumps(list(excerpts)).encode()).hexdigest()


def blind_trial(packet, directory):
    """Run one isolated assessment of a previously sanitized, frozen case.

    The caller supplies the reviewed evidence. Never augment it from the live
    database, known diagnoses, earlier drafts, or the current checkout.
    """
    redact = load_redactor()
    if not packet.strip() or redact(packet) != packet:
        raise ValueError("invalid trial input")
    fields = ("diagnosis", "unknowns", "proposal", "regression")
    schema = {
        "type": "object", "required": list(fields), "additionalProperties": False,
        "properties": {name: {"type": "string"} for name in fields},
    }
    directory.mkdir(mode=0o700, exist_ok=False)
    receipt = directory / "receipt.json"
    started = monotonic()
    trace = dict(outcome="started", started=datetime.now(timezone.utc).isoformat(),
                 input_sha256=hashlib.sha256(packet.encode()).hexdigest())
    save(receipt, trace)
    trace.update(outcome="failed", stage="configuration", reason="setup_failed")
    try:
        with TemporaryDirectory(dir=directory) as scratch:
            result = model_call(Path(scratch), packet, {}, schema, "assessment", trace=trace)
        trace.update(stage="schema", reason="wrong_shape")
        if not isinstance(result, dict) or set(result) != set(fields):
            if isinstance(result, dict):
                trace["missing"] = sorted(set(fields) - result.keys())
                trace["extra_count"] = len(result.keys() - set(fields))
            raise ValueError("invalid trial answer")
        for field in fields:
            value = result[field]
            if not isinstance(value, str) or not value.strip():
                trace.update(reason="invalid_field", field=field)
                raise ValueError("invalid trial answer")
            if redact(value) != value:
                trace.update(reason="sensitive_field", field=field)
                raise ValueError("unsafe trial answer")
        trace.update(stage="storage", reason="draft_write_failed")
        save(directory / "draft.json", result)
        trace.update(stage="complete", outcome="draft")
        trace.pop("reason")
        return result
    finally:
        trace.update(ended=datetime.now(timezone.utc).isoformat(),
                     elapsed_ms=round((monotonic() - started) * 1000))
        save(receipt, trace)


def candidate(response, sources, redact):
    if not isinstance(response, dict) or set(response) != {"decision", "edits"}:
        raise ValueError("invalid proposal")
    edits = response["edits"]
    if response["decision"] == "insufficient_evidence" and edits == []:
        return "", None
    if response["decision"] != "candidate" or not isinstance(edits, list) or len(edits) != 2:
        raise ValueError("invalid proposal")
    patches = {}
    replacements = {}
    for edit in edits:
        if not isinstance(edit, dict) or set(edit) != {"path", "before", "after"}:
            raise ValueError("invalid edit")
        path, before, after = (edit[key] for key in ("path", "before", "after"))
        if not all(isinstance(value, str) for value in (path, before, after)):
            raise ValueError("invalid edit")
        if path not in sources or path in patches or not before or before == after:
            raise ValueError("invalid edit")
        symbol, (prefix, original, suffix) = sources[path]
        if (original.count(before) != 1 or len(after) > 8000
                or any(ord(char) < 32 and char not in "\n\t" for char in after)):
            raise ValueError("invalid replacement")
        replacement = original.replace(before, after, 1)
        updated = prefix + replacement + suffix
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", SyntaxWarning)
            compile(updated, path, "exec", dont_inherit=True)
        if excerpt(updated, symbol) != (prefix, replacement, suffix):
            raise ValueError("edit leaves named function")
        replacements[path] = replacement
        patches[path] = "".join(unified_diff(
            (prefix + original + suffix).splitlines(keepends=True),
            updated.splitlines(keepends=True), f"a/{path}", f"b/{path}",
        ))
    patch = "".join(patches[path] for path in sources)
    if redact(patch) != patch:
        raise ValueError("proposal contains sensitive text")
    return patch, fingerprint(replacements[path] for path in sources)


def propose(repo, state, counts, *, through, previous):
    state = state.resolve()
    top = Path(git(repo, "rev-parse", "--show-toplevel").decode().strip()).resolve()
    if state.is_relative_to(top) or state.is_relative_to(ROOT):
        raise ValueError("state must be outside the source trees")
    revision = git(top, "rev-parse", "--verify", "HEAD^{commit}").decode().strip()
    if not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", revision):
        raise ValueError("invalid revision")
    redact = load_redactor()
    version_dir = state / revision
    if version_dir.is_symlink():
        raise ValueError("invalid state directory")
    version_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    for kind in RULES:
        count = counts.get(kind, 0)
        if not count:
            continue
        claim = version_dir / kind
        if claim.exists():
            continue
        try:
            sources = snapshot(top, revision, kind, redact)
        except (ValueError, SyntaxError, StopIteration, subprocess.SubprocessError):
            return {"result": "snapshot_unavailable", "kind": kind, "revision": revision}
        try:
            claim.mkdir(mode=0o700)
        except FileExistsError:
            continue

        report = {
            "result": "model_failed", "kind": kind, "count": count, "revision": revision,
            "through": through.isoformat(),
            "test_path": RULES[kind][1][0], "test_function": RULES[kind][1][1],
        }
        prior = previous.get(kind)
        if prior:
            # No log text, prior model response or old patch enters the next prompt.
            outcome = prior["result"]
            if outcome not in {"candidate", "insufficient_evidence", "proposal_rejected", "model_failed"}:
                raise ValueError("invalid previous result")
            report["previous"] = {"result": outcome}
            if outcome == "candidate":
                report["previous"]["matches_current_code"] = (
                    prior["fingerprint"] == fingerprint(parts[1] for _, parts in sources.values())
                )
        trace = report["trace"] = {}
        try:
            with TemporaryDirectory(dir=claim) as temporary:
                data = {
                    "kind": kind, "count": count,
                    **({"previous": report["previous"]} if prior else {}),
                    "excerpts": [
                        {"path": path, "function": symbol, "source": parts[1]}
                        for path, (symbol, parts) in sources.items()
                    ],
                }
                response = model_call(Path(temporary), PROMPT, data, SCHEMA, "proposal", trace=trace)
        except Exception as exc:
            # Keep transport evidence without the URL, response or credentials.
            cause = exc if isinstance(exc, URLError) else exc.__context__
            if isinstance(cause, HTTPError):
                report["failure"] = f"http_{cause.code}"
            elif isinstance(cause, URLError):
                report["failure"] = "transport"
            else:
                report["failure"] = trace.get("reason", "unclassified")
        else:
            try:
                patch, digest = candidate(response, sources, redact)
            except (ValueError, SyntaxError, StopIteration, RecursionError):
                report["result"] = "proposal_rejected"
                trace.update(stage="schema", reason="invalid_proposal")
            else:
                trace.update(stage="complete")
                trace.pop("reason", None)
                report["result"] = "insufficient_evidence"
                if patch:
                    staged = claim / "candidate.tmp"
                    staged.write_text(patch, encoding="utf-8")
                    staged.rename(claim / "candidate.patch")
                    report["result"] = "candidate"
                    report["fingerprint"] = digest
        receipt = json.dumps(report, indent=2) + "\n"
        (claim / "diagnosis.json").write_text(receipt, encoding="utf-8")
        latest = claim / "last.tmp"
        latest.write_text(receipt, encoding="utf-8")
        latest.replace(state / f"last-{kind}.json")
        return report
    return {"result": "already_claimed"}


def delivery_updates(db, watching, new):
    """Follow the original durable IDs, even after a failure leaves the scan window."""
    if new:
        # A continuation may change native turn. Bind only a unique history
        # round on the same project and thread containing the exhausted event.
        events = [seq for seq, _, kind in new if kind == "continuation_exhausted"]
        if events and db.execute("SELECT 1 FROM sqlite_master WHERE name='project_history_rounds'").fetchone():
            for (target,) in db.execute("""
                SELECT min(r.id) FROM event_logs e JOIN project_history_rounds r
                  ON r.project_id=e.project_id AND r.native_thread_id=json_extract(e.meta,'$.thread_id')
                 AND r.started_at<=e.created_at AND (r.completed_at IS NULL OR r.completed_at>=e.created_at)
                WHERE e.rowid IN (SELECT value FROM json_each(?))
                GROUP BY e.rowid HAVING count(*)=1
            """, (json.dumps(events),)):
                watching[target] = "continuation_exhausted"
        notices = {seq: kind for seq, _, kind in new if kind != "continuation_exhausted"}
        if notices:
            for seq, target in db.execute("""
                SELECT rowid, id FROM notification_outbox WHERE rowid IN (SELECT value FROM json_each(?))
            """, (json.dumps(list(notices)),)):
                watching[target] = notices[seq]
    for is_round in (True, False):
        ids = [key for key, kind in watching.items() if (kind == "continuation_exhausted") == is_round]
        if not ids:
            continue
        query = ("""SELECT id FROM project_history_rounds WHERE report_status IN ('completed','delivered')
                     AND report_ref='report:' || native_turn_id AND completed_at IS NOT NULL"""
                 if is_round else
                 """SELECT id FROM notification_outbox WHERE status='sent' AND trim(provider_message_id)!=''""")
        for (target,) in db.execute(query + " AND id IN (SELECT value FROM json_each(?))", (json.dumps(ids),)):
            yield watching.pop(target)


def accepted_fix(db, repo, kind, proposal):
    """A local patch or a quiet window cannot attest a production fix."""
    if not db.execute("SELECT 1 FROM sqlite_master WHERE name='deployment_acceptance'").fetchone():
        return False
    try:
        actual = fingerprint(excerpt((repo / path).read_text(), symbol)[1] for path, symbol in RULES[kind])
    except (OSError, SyntaxError, StopIteration, RuntimeError):
        return False
    if actual != proposal["fingerprint"]:
        return False
    version = load_utility("mac_version", "runtime_version.py").source_version(repo / "src/mac_system")
    return db.execute("""
        SELECT 1 FROM deployment_acceptance
        WHERE json_extract(deployment,'$.runtime_version')=?
          AND json_extract(deployment,'$.server_started_at')>?
          AND json_extract(result,'$.status')='passed'
          AND json_extract(result,'$.t4.runtime_version')=?
          AND json_extract(result,'$.t4.status')='passed' LIMIT 1
    """, (version, datetime.fromisoformat(proposal["through"]).timestamp(), version)).fetchone() is not None


def wechat_session(root):
    """Read only the configured pair's conversation, without consuming its inbox."""
    directory = Path.home() / ".mcp-wechat-server"
    for line in (root / ".env").read_text().splitlines():
        name, sep, value = line.strip().removeprefix("export ").partition("=")
        if sep and name.strip() == "WECHAT_CREDENTIALS_DIR":
            directory = root / Path(value.strip().strip('"').strip("'")).expanduser()
    account = load(directory / "account.json")
    account["baseUrl"] = (account.get("baseUrl") or watchdog.WECHAT_BASE_URL).rstrip("/") + "/"
    if account["baseUrl"] != watchdog.WECHAT_BASE_URL or not all(
        account.get(k) for k in ("botToken", "botId", "userId")
    ):
        raise ValueError("Invalid WeChat account")
    bot, owner = account["botId"], account["userId"]
    # Same identity as wechat_inbox._path. Only the main service reads getupdates.
    binding = fingerprint([bot, owner])
    inbox = load(directory / f"mac-inbox-{binding}.json")
    context = inbox.get("context")
    contact = int(inbox.get("context_time") or 0) if context else 0
    if not context:
        context = load(directory / "state.json").get("contextTokens", {}).get(f"{bot}:{owner}")
    return account, binding, context, contact


def send_wechat(root, text, *, client_id, binding=None):
    account, current, context, _ = wechat_session(root)
    if binding and binding != current:
        raise ValueError("WeChat account changed")
    if not context:
        raise ValueError("WeChat conversation unavailable")
    response = watchdog._wechat_post(account, "sendmessage", {
        "msg": {"from_user_id": "", "to_user_id": account["userId"], "client_id": client_id,
                "message_type": 2, "message_state": 2, "context_token": context,
                "item_list": [{"type": 1, "text_item": {"text": text}}]},
        "base_info": {"channel_version": "1.0.0"},
    }, timeout=20)
    codes = [response[k] for k in ("ret", "errcode") if k in response]
    receipt = response.get("message_id")
    confirmed = ((type(receipt) is int and receipt > 0)
                 or (isinstance(receipt, str) and receipt.strip()))
    if (not codes and not confirmed) or any(type(v) is not int or v != 0 for v in codes):
        raise ValueError("WeChat send rejected or unconfirmed")
    return current


def wechat_changes(db, record, now):
    """Read every new event and every updated terminal notice in one snapshot."""
    db.execute("BEGIN")
    high = db.execute("SELECT coalesce(max(rowid),0) FROM event_logs").fetchone()[0]
    cursor = record.get("event_cursor", 0)
    day = (now - timedelta(hours=24)).replace(tzinfo=None).isoformat(" ")
    end = now.replace(tzinfo=None).isoformat(" ", timespec="microseconds")
    # Events are appended. Do not discard a late commit just because its
    # creation time precedes the last scan or this scan's start time.
    bounds = ("", "9999") if "event_cursor" in record else (day, end)
    events = db.execute(EXHAUSTED_FAULTS.format(scope="WHERE rowid > ?"), (cursor, *bounds))
    new = list(events)
    record["event_cursor"] = high
    # Outbox rows change in place. Use the status index and overlap scans,
    # extending back to the last checkpoint after downtime.
    last = datetime.fromisoformat(record.get("through", now.isoformat()))
    start = max(record.get("since", ""), min(day, last.replace(tzinfo=None).isoformat(" ")))
    seen = set(record.get("seen", ()))
    current = {}
    for row in db.execute(OUTBOX_FAULTS.format(scope=""), (start, end)):
        current[fingerprint(row)] = row
    new.extend(row for key, row in current.items() if key not in seen)
    record.update(through=now.isoformat(), seen=list(current))
    return new


def migrate_context_notices(pending, watching):
    """Retire per-message watches. Only unsent legacy alerts need a replacement."""
    old = [key for key, kind in watching.items() if kind == WECHAT_CONTEXT]
    for key in old:
        del watching[key]
    queued = []
    for key, text in list(pending.items()):
        if not isinstance(text, str) or not text.startswith("【MAC 修复助手 · 发现故障】"):
            continue
        lines = text.splitlines()
        for line in lines[1:]:
            match = re.fullmatch(r"微信会话已失效 × (\d+)", line)
            if match:
                lines.remove(line)
                prompt = "请给微信机器人发一条消息以恢复会话。"
                if prompt in lines:
                    lines.remove(prompt)
                if len(lines) > 1:
                    pending[key] = "\n".join(lines)
                else:
                    del pending[key]
                queued.extend([key if key not in pending else None] * int(match[1]))
                break
    # The old FIFO removed delivered messages from the front, but kept all watches.
    return dict(zip(reversed(old), reversed(queued)))


def context_notices(db, root, record, new):
    """Keep one pending notice per outage, across reminders and scanner restarts."""
    pending = record["pending"]
    legacy = migrate_context_notices(pending, record["watching"])
    rejected = [seq for seq, _, kind in new if kind == WECHAT_CONTEXT]
    notices = [item for item in pending.values() if isinstance(item, dict)]
    if not (legacy or rejected or notices):
        return
    account, binding, _, contact = wechat_session(root)
    owner = account["userId"]
    outage = next((item for item in notices if item["binding"] == binding and not item.get("ready")), None)
    # A reminder suppressed after a known rejection is not another disconnect.
    failures = list(db.execute("""
        SELECT updated_at, id FROM notification_outbox
        WHERE channel='wechat' AND recipient_id=? AND status='terminal_failed'
          AND (id IN (SELECT value FROM json_each(?))
               OR (rowid IN (SELECT value FROM json_each(?))
                   AND last_error IS NOT 'WeChat context rejected. Awaiting a new inbound message'))
    """, (owner, json.dumps(list(legacy)), json.dumps(rejected))))
    if not failures and not outage:
        return binding
    # A single scan may span both recovery and a second genuine rejection.
    start = min([stamp for stamp, _ in failures] + ([outage["since"]] if outage else []))
    timeline = [(stamp, False, target) for stamp, target in failures]
    timeline.extend((stamp, True, None) for (stamp,) in db.execute("""
        SELECT updated_at FROM notification_outbox
        WHERE channel='wechat' AND recipient_id=? AND status='sent'
          AND trim(provider_message_id)!='' AND updated_at>?
    """, (owner, start)))
    if contact:
        inbound = datetime.fromtimestamp(contact / 1000, timezone.utc).replace(tzinfo=None)
        timeline.append((inbound.isoformat(" ", timespec="microseconds"), True, None))
    receipt = record.get("last_sent", {})
    if receipt.get("binding") == binding:
        sent = datetime.fromisoformat(receipt["at"]).replace(tzinfo=None)
        timeline.append((sent.isoformat(" ", timespec="microseconds"), True, None))
    for stamp, recovered, target in sorted(timeline, key=lambda event: event[:2]):
        if recovered:
            if outage and datetime.fromisoformat(stamp) > datetime.fromisoformat(outage["since"]):
                outage["ready"] = True
                outage = None
        elif not outage:
            key = legacy.get(target)
            if not key or key in pending:
                key = "mac-repair-" + fingerprint([WECHAT_CONTEXT, binding, stamp])[:24]
            pending[key] = outage = {"binding": binding, "since": stamp}
    return binding


def notify_wechat(args, now):
    """One private receipt file. No writes to MAC and no calls into its runtime."""
    state = args.state_dir.resolve()
    if state.is_relative_to(ROOT) or state.is_relative_to(args.repo.resolve()):
        raise ValueError("state must be outside the source trees")
    state.mkdir(mode=0o700, parents=True, exist_ok=True)
    path = state / "wechat.json"
    with (state / "wechat.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        record = load(path)
        if record.get("through", "") >= now.isoformat():
            return {"status": "superseded"}
        pending = record.setdefault("pending", {})
        watching = record.setdefault("watching", {})
        local_time = now.astimezone().strftime("%m-%d %H:%M")

        def queue(title, lines):
            if lines:
                key = "mac-repair-" + fingerprint([title, now.isoformat(), *lines])[:24]
                pending[key] = "\n".join([f"【MAC 修复助手 · {title}】{local_time}", *lines])

        with closing(sqlite3.connect(f"{args.database.resolve().as_uri()}?mode=ro",
                                     uri=True, timeout=1)) as db:
            new = wechat_changes(db, record, now)
            binding = context_notices(db, args.wechat, record, new)
            new = [item for item in new if item[2] != WECHAT_CONTEXT]
            restored = Counter(delivery_updates(db, watching, new))
            verified = record.setdefault("verified", {})
            fixes = []
            for kind, proposal in last_reports(state).items():
                if (proposal["result"] == "candidate" and verified.get(kind) != proposal["revision"]
                        and accepted_fix(db, args.repo, kind, proposal)):
                    verified[kind] = proposal["revision"]
                    fixes.append(kind)
        counts = Counter(item[2] for item in new)
        details = [f"{FAULT_NAMES[kind]} × {count}" for kind, count in counts.items()]
        if counts[AMBIGUOUS_PROGRESS]:
            details.append("已保留原记录，不补发送达情况不明的旧进度卡。")
        queue("发现故障", details)
        queue("确认恢复", [
            f"{FAULT_NAMES[kind]} × {count}，" +
            ("原轮次已交付结果" if kind == "continuation_exhausted" else "原消息已取得发送回执")
            for kind, count in restored.items()
        ])
        for kind in fixes:
            queue("修复已验收", [FAULT_NAMES[kind], "候选改动与测试匹配，发布版本已通过验收。"])
        save(path, record)
        sent = 0
        for key, notice in list(pending.items()):
            try:
                if isinstance(notice, dict):
                    if not notice.get("ready") or notice["binding"] != binding:
                        continue
                    since = datetime.fromisoformat(notice["since"]).replace(tzinfo=timezone.utc)
                    text = ("【MAC 修复助手 · 确认恢复】\n"
                            f"{since.astimezone():%m-%d %H:%M} 发现微信会话中断。"
                            "微信会话已恢复，无需再次发消息。")
                    delivered_to = send_wechat(args.wechat, text, client_id=key, binding=binding)
                else:
                    delivered_to = send_wechat(args.wechat, notice, client_id=key)
            except Exception:
                # Never persist a provider error, URL or credential. Preserve ordering.
                return {"status": "pending", "sent": sent, "pending": len(pending)}
            del pending[key]
            sent += 1
            record["last_sent"] = {"id": key, "at": datetime.now(timezone.utc).isoformat(),
                                   "binding": delivered_to}
            save(path, record)
        return {"status": "pending" if pending else "ok", "sent": sent, "pending": len(pending)}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database", type=Path, default=ROOT / "mac_system.db")
    parser.add_argument("--repo", type=Path, default=ROOT)
    parser.add_argument("--state-dir", type=Path,
                        default=Path.home() / ".local/state/mac-repair-agent")
    parser.add_argument("--propose", action="store_true")
    parser.add_argument("--wechat", nargs="?", const=ROOT, type=Path, metavar="SERVICE_ROOT",
                        help="Notify the WeChat owner configured in the service root's .env")
    args = parser.parse_args(argv)
    try:
        previous = last_reports(args.state_dir) if args.propose else {}
        now = datetime.now(timezone.utc)
        counts = scan(args.database, now, previous)
    except (OSError, sqlite3.Error, KeyError, TypeError, ValueError):
        print(json.dumps({"result": "scan_failed"}))
        return 1
    report = {"result": "scan_only", "counts": counts}
    if args.wechat:
        try:
            report["wechat"] = notify_wechat(args, now)
        except Exception as exc:
            report["wechat"] = {"status": "failed", "error": type(exc).__name__}
    if counts[AMBIGUOUS_PROGRESS]:
        report["local_diagnosis"] = {AMBIGUOUS_PROGRESS: PROGRESS_FINDING}
    if args.propose and any(counts[kind] for kind in RULES):
        try:
            report.update(propose(args.repo, args.state_dir, counts,
                                  through=now, previous=previous))
        except (OSError, ValueError, subprocess.SubprocessError):
            report["result"] = "proposal_setup_failed"
    print(json.dumps(report, ensure_ascii=False))
    return int(report.get("wechat", {}).get("status") in {"pending", "failed"} or report["result"] in {
        "model_failed", "proposal_rejected", "snapshot_unavailable", "proposal_setup_failed",
    })


if __name__ == "__main__":
    raise SystemExit(main())
