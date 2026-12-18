"""Offline repair-agent tests using only synthetic events and a local Git snapshot."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime, timedelta, timezone
from io import BytesIO
import json
import os
from pathlib import Path
import sqlite3
import sys
from threading import Event
import unittest
from unittest.mock import patch
from tempfile import TemporaryDirectory

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
try:
    import run_mac_repair_agent as repair
    import run_daily_documentation_audit as audit
    import service_watchdog as watchdog
finally:
    sys.path.pop(0)


class RepairTest(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.database = self.root / "sample.db"
        self.repo = self.root / "repo"
        self.state = self.root / "state"
        self.now = datetime.now(timezone.utc)
        with closing(sqlite3.connect(self.database)) as db, db:
            db.executescript("""
                CREATE TABLE event_logs (created_at, message, meta);
                CREATE TABLE notification_outbox (updated_at, status, last_error, channel, payload,
                                                  intent_type, provider_message_id);
            """)

    def insert_event(self, phase, when=None, reason="attempt_limit"):
        metadata = json.dumps({"payload": {"phase": phase, "notes": "garden diary",
                                          "attempt": 2, "stopReason": reason}})
        with closing(sqlite3.connect(self.database)) as db, db:
            db.execute(
                "INSERT INTO event_logs VALUES (?, ?, ?)",
                ((when or self.now).replace(tzinfo=None).isoformat(" "),
                 "Root Agent event: mac/continuationRetry", metadata),
            )

    def init_repo(self):
        self.repo.mkdir()
        paths = self.paths = [path for path, _ in repair.RULES["continuation_exhausted"]]
        sources = [
            "class CodexAppServerThread:\n    def run_turn(self):\n        return 'before'\n",
            "from mac_system.agents.codex_runtime import CodexAppServerThread\n\n"
            "def test_continuation_controls_and_terminal_events():\n"
            "    assert CodexAppServerThread().run_turn() == 'before'\n",
        ]
        for name, source in zip(paths, sources):
            path = self.repo / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(source, encoding="utf-8")
        repair.git(self.repo, "init", "-q", "--template=")
        repair.git(self.repo, "add", "--", *paths)
        repair.git(
            self.repo, "-c", "user.name=Offline Test", "-c", "user.email=offline@example.invalid",
            "-c", "commit.gpgsign=false", "-c", "core.hooksPath=/dev/null",
            "commit", "-qm", "local fixture",
        )
        self.counts = {"continuation_exhausted": 1, "outbox_terminal_failed": 0}

    def propose(self):
        return repair.propose(self.repo, self.state, self.counts, through=self.now, previous={})

    def test_blind_trial_uses_only_frozen_input_and_preserves_one_receipt(self):
        packet = "One anonymized incident and historical code."
        response = dict(diagnosis="observed", unknowns="unknown", proposal="review", regression="test")
        with patch.object(repair, "model_call", return_value=response) as model:
            self.assertEqual(repair.blind_trial(packet, self.state), response)
            with self.assertRaises(FileExistsError):
                repair.blind_trial(packet, self.state)
        model.assert_called_once()
        self.assertEqual(model.call_args.args[1:3], (packet, {}))
        self.assertEqual(json.loads((self.state / "draft.json").read_text()), response)
        receipt = json.loads((self.state / "receipt.json").read_text())
        self.assertEqual(receipt["outcome"], "draft")
        self.assertNotIn("reason", receipt)

    def test_blind_trial_never_publishes_incomplete_output_or_sends_secrets(self):
        with patch.object(repair, "model_call", return_value={"diagnosis": "only"}) as model:
            with self.assertRaises(ValueError):
                repair.blind_trial("api_key=" + "sample", self.state)
            model.assert_not_called()
            with self.assertRaises(ValueError):
                repair.blind_trial("example", self.state)
            with self.assertRaises(FileExistsError):
                repair.blind_trial("example", self.state)
            model.assert_called_once()
        self.assertFalse((self.state / "draft.json").exists())

    def test_trial_failure_receipts_are_distinct_and_do_not_store_model_data(self):
        secret = "garden diary"
        valid = dict(diagnosis="a", unknowns="b", proposal="c", regression="d")

        def content(text):
            return json.dumps({"content": [{"type": "text", "text": text}],
                               "stop_reason": "max_tokens"}).encode()

        cases = [
            (b"", "envelope", "empty_response"),
            (b"<html>garden diary</html>", "envelope", "invalid_json"),
            (b'{"error":"garden diary"}', "envelope", "provider_error"),
            (b'{"choices":[]}', "envelope", "missing_content"),
            (b'{"content":[{"type":"thinking","thinking":"garden diary"}]}', "content", "no_text_blocks"),
            (content("  "), "content", "empty_text"),
            (content(secret), "answer_json", "no_object"),
            (content('{"diagnosis":"garden diary'), "answer_json", "incomplete_object"),
            (content("prefix {garden diary}"), "answer_json", "invalid_json"),
            (content(json.dumps({secret: secret})), "schema", "wrong_shape"),
            (content(json.dumps(dict(valid, proposal=""))), "schema", "invalid_field"),
            (content(json.dumps(dict(valid, proposal="api_key=private"))), "schema", "sensitive_field"),
            (b"x" * 4_000_001, "envelope", "response_too_large"),
        ]
        for index, (raw, stage, reason) in enumerate(cases):
            directory = self.root / str(index)
            response = BytesIO(raw)
            response.status = 200
            response.headers = {"Content-Type": "text/html; private=garden diary" if raw.startswith(b"<")
                                else "application/json"}
            with self.subTest(reason=reason), patch.dict(os.environ, {"ANTHROPIC_AUTH_TOKEN": secret}), \
                    patch.object(audit, "urlopen", return_value=response) as send:
                with self.assertRaises((RuntimeError, ValueError)):
                    repair.blind_trial("sample packet", directory)
                send.assert_called_once()
                self.assertEqual([p.name for p in directory.iterdir()], ["receipt.json"])
                saved = (directory / "receipt.json").read_text()
                for private in (secret, "sample packet", "api_key=private"):
                    self.assertNotIn(private, saved)
                info = json.loads(saved)
                self.assertEqual((info["outcome"], info["stage"], info["reason"]), ("failed", stage, reason))
                self.assertEqual(info["http_status"], 200)
                self.assertEqual(info["response_bytes_read"], len(raw))
                self.assertEqual(info["content_type"], "text/html" if raw.startswith(b"<") else "application/json")
                if stage == "answer_json":
                    self.assertEqual(info["stop_reason"], "max_tokens")
                    self.assertIn("error_offset", info)

    def test_trial_transport_failure_does_not_look_like_a_parse_failure(self):
        for error, reason in [
            (repair.HTTPError("https://example.invalid/", 429, "private error", {}, None), "http_error"),
            (repair.URLError(TimeoutError("private error")), "timeout"),
        ]:
            directory = self.root / reason
            with patch.dict(os.environ, {"ANTHROPIC_AUTH_TOKEN": "fixture"}), \
                    patch.object(audit, "urlopen", side_effect=error) as send:
                with self.assertRaises(RuntimeError):
                    repair.blind_trial("example", directory)
                with self.assertRaises(FileExistsError):
                    repair.blind_trial("example", directory)
                send.assert_called_once()
            saved = (directory / "receipt.json").read_text()
            self.assertNotIn("private error", saved)
            info = json.loads(saved)
            self.assertEqual((info["stage"], info["reason"]), ("transport", reason))
            if reason == "http_error":
                self.assertEqual(info["http_status"], 429)

    def test_untraced_model_call_keeps_the_existing_audit_result_contract(self):
        data = {"content": [{"type": "text", "text": 'output: {"edits": []}'}]}
        with patch.dict(os.environ, {"ANTHROPIC_AUTH_TOKEN": "fixture"}), \
                patch.object(audit, "urlopen", return_value=BytesIO(json.dumps(data).encode())):
            result = audit.model_call(self.root, "test", {}, {}, "ordinary")
        self.assertEqual(json.loads((self.root / "ordinary.json").read_text()), result)
        self.assertEqual(result, {"edits": []})

    def response(self):
        return {"decision": "candidate", "edits": [
            {"path": self.paths[0], "before": "return 'before'", "after": "return 'after'"},
            {"path": self.paths[1], "before": "== 'before'", "after": "== 'after'"},
        ]}

    def test_idle_explicit_proposal_and_default_scan_make_no_call(self):
        options = ["--database", str(self.database), "--state-dir", str(self.state)]
        with patch.object(repair, "model_call") as model, patch("builtins.print") as output:
            self.assertEqual(repair.main(options + ["--propose"]), 0)
            self.insert_event("exhausted")
            self.assertEqual(repair.main(options), 0)
            self.assertEqual(json.loads(output.call_args.args[0])["counts"]["continuation_exhausted"], 1)
        model.assert_not_called()
        self.assertFalse(self.state.exists())

    def test_bounded_scan_filters_phase_time_and_malformed_rows(self):
        recent = self.now - timedelta(minutes=1)
        self.insert_event("exhausted", recent)
        self.insert_event("waiting", recent)
        self.insert_event("exhausted", recent, reason="error_changed")
        self.insert_event("exhausted", self.now - timedelta(hours=25))
        self.insert_event("exhausted", self.now + timedelta(hours=1))
        timestamp = recent.replace(tzinfo=None).isoformat(" ")
        with closing(sqlite3.connect(self.database)) as db, db:
            db.execute("INSERT INTO event_logs VALUES (?, ?, ?)", (
                timestamp, "Root Agent event: mac/continuationRetry", "ordinary prose",
            ))
            db.execute("INSERT INTO notification_outbox VALUES (?, ?, ?, ?, ?, NULL, NULL)", (
                timestamp, "terminal_failed", "garden diary", "feishu", "{}",
            ))
        self.assertEqual(repair.scan(self.database, self.now), {
            "continuation_exhausted": 1, "outbox_terminal_failed": 1, "wechat_context_rejected": 0,
            repair.AMBIGUOUS_PROGRESS: 0,
        })
        with closing(sqlite3.connect(self.database)) as db, db:
            db.executemany("INSERT INTO event_logs VALUES (?, ?, ?)",
                           [(timestamp, "ordinary event", "{}")] * 2048)
        self.assertEqual(repair.scan(self.database, self.now)["continuation_exhausted"], 0)

    def test_rejected_context_is_visible_without_spending_a_model_call(self):
        timestamp = (self.now - timedelta(minutes=1)).replace(tzinfo=None).isoformat(" ")
        with closing(sqlite3.connect(self.database)) as db, db:
            db.execute("INSERT INTO notification_outbox VALUES (?, ?, ?, ?, ?, NULL, NULL)", (
                timestamp, "terminal_failed", "garden diary", "wechat", '{"context_rejected":true}',
            ))
        with patch.object(repair, "model_call") as model, patch("builtins.print") as output:
            self.assertEqual(repair.main(["--database", str(self.database),
                                          "--state-dir", str(self.state), "--propose"]), 0)
        counts = json.loads(output.call_args.args[0])["counts"]
        self.assertEqual(counts["wechat_context_rejected"], 1)
        self.assertEqual(counts["outbox_terminal_failed"], 0)
        model.assert_not_called()
        self.assertFalse(self.state.exists())

    def test_ambiguous_progress_is_diagnosed_locally_even_when_model_is_down(self):
        when = (self.now - timedelta(minutes=1)).replace(tzinfo=None).isoformat(" ")
        error = "delivery claim expired during a card post; delivery outcome is ambiguous"
        with closing(sqlite3.connect(self.database)) as db, db:
            db.execute("INSERT INTO notification_outbox VALUES (?, ?, ?, ?, ?, ?, ?)", (
                when, "terminal_failed", error, "feishu", '{"card":"garden diary"}', "progress", None,
            ))
        with patch.object(repair, "model_call") as model, patch("builtins.print") as output:
            self.assertEqual(repair.main(["--database", str(self.database),
                                          "--state-dir", str(self.state), "--propose"]), 0)
        model.assert_not_called()
        report = json.loads(output.call_args.args[0])
        self.assertNotIn("garden diary", str(report))
        self.assertEqual(report["counts"][repair.AMBIGUOUS_PROGRESS], 1)
        self.assertEqual(report["counts"]["outbox_terminal_failed"], 0)
        advice = report["local_diagnosis"][repair.AMBIGUOUS_PROGRESS]
        self.assertIn("不要补发", advice["plan"])
        self.assertTrue((repair.ROOT / advice["regression"]).is_file())
        # Do not apply the same advice to a report, keyed post, PATCH or receipt.
        with closing(sqlite3.connect(self.database)) as db, db:
            db.executemany("INSERT INTO notification_outbox VALUES (?, 'terminal_failed', ?, 'feishu', ?, ?, ?)",
                           [(when, error, payload, kind, ack) for payload, kind, ack in [
                               ('{}', 'report', None), ('{"delivery_uuid":"key"}', 'progress', None),
                               ('{"update_message_id":"msg"}', 'progress', None), ('{}', 'progress', 'ack'),
                               ('invalid', 'progress', None),
                           ]])
        counts = repair.scan(self.database, self.now)
        self.assertEqual((counts[repair.AMBIGUOUS_PROGRESS], counts["outbox_terminal_failed"]), (1, 5))

    def test_missing_database_is_not_created(self):
        missing = self.root / "missing.db"
        with patch("builtins.print") as output:
            self.assertEqual(repair.main(["--database", str(missing), "--propose"]), 1)
        self.assertEqual(json.loads(output.call_args.args[0]), {"result": "scan_failed"})
        self.assertFalse(missing.exists())

    def wechat_scan(self, *extra, expected=0):
        options = ["--database", str(self.database), "--state-dir", str(self.state),
                   "--repo", str(self.repo), "--wechat", *extra]
        with patch("builtins.print") as output:
            self.assertEqual(repair.main(options), expected)
        return json.loads(output.call_args.args[0])

    def test_wechat_detection_retries_in_order_and_confirms_exact_message_only(self):
        when = self.now.replace(tzinfo=None).isoformat(" ")
        with closing(sqlite3.connect(self.database)) as db, db:
            db.execute("ALTER TABLE notification_outbox ADD COLUMN id")
            db.execute("""INSERT INTO notification_outbox VALUES
                (?, 'terminal_failed', 'delivery claim expired during a card post; delivery outcome is ambiguous',
                 'feishu', '{"text":"garden diary"}', 'progress', NULL, 'original')""", (when,))
        with patch.object(repair, "send_wechat", side_effect=[TimeoutError("garden diary"), None, None]) as send:
            first = self.wechat_scan(expected=1)
            self.assertEqual(first["wechat"]["pending"], 1)
            self.assertIn("发现故障", send.call_args.args[1])
            self.assertIn("送达情况未知", send.call_args.args[1])
            with closing(sqlite3.connect(self.database)) as db, db:
                db.execute("UPDATE notification_outbox SET status='sent' WHERE id='original'")
                db.execute("""INSERT INTO notification_outbox VALUES
                    (?, 'sent', NULL, 'feishu', '{}', 'progress', 'receipt', 'other')""", (when,))
            self.assertEqual(self.wechat_scan()["wechat"]["sent"], 1)
            self.assertEqual(send.call_args_list[0], send.call_args_list[1])
            with closing(sqlite3.connect(self.database)) as db, db:
                db.execute("UPDATE notification_outbox SET provider_message_id='ack' WHERE id='original'")
            self.assertEqual(self.wechat_scan()["wechat"]["sent"], 1)
            self.assertIn("确认恢复", send.call_args.args[1])
            self.assertNotEqual(send.call_args.kwargs, send.call_args_list[0].kwargs)
            self.assertEqual(self.wechat_scan()["wechat"]["sent"], 0)
            self.assertEqual(send.call_count, 3)
        self.assertNotIn("garden diary", str((first, send.call_args_list, (self.state / "wechat.json").read_text())))

    def test_wechat_catches_up_beyond_diagnostic_sample_and_tracks_both_recoveries(self):
        with closing(sqlite3.connect(self.database)) as db, db:
            db.executescript("""
                ALTER TABLE notification_outbox ADD COLUMN id;
                INSERT INTO notification_outbox VALUES
                    ('2020','pending',NULL,'feishu','{}','report',NULL,'original');
                ALTER TABLE event_logs ADD COLUMN project_id;
                CREATE TABLE project_history_rounds
                    (id, project_id, native_thread_id, started_at, completed_at, report_status,
                     native_turn_id, report_ref);
                INSERT INTO project_history_rounds VALUES
                    ('round','p','thread','2020',NULL,'pending',NULL,NULL);
            """)
        with patch.object(repair, "send_wechat", return_value="binding") as send:
            self.assertEqual(self.wechat_scan()["wechat"]["sent"], 0)
            when = datetime.now(timezone.utc).replace(tzinfo=None).isoformat(" ")
            with closing(sqlite3.connect(self.database)) as db, db:
                db.execute("UPDATE notification_outbox SET status='terminal_failed',updated_at=?", (when,))
                db.execute("""INSERT INTO event_logs VALUES (?, 'Root Agent event: mac/continuationRetry',
                    '{"thread_id":"thread","payload":{"phase":"exhausted","attempt":1,"stopReason":"attempt_limit"}}',
                    'p')""", (when,))
                db.executemany("INSERT INTO event_logs VALUES (?, 'normal','{}','p')", [(when,)] * 2049)
                db.executemany("""INSERT INTO notification_outbox VALUES
                    (?, 'sent',NULL,'feishu','{}','progress','ack',?)""", [(when, str(i)) for i in range(2049)])
            report = self.wechat_scan()
            self.assertFalse(any(report["counts"].values()))
            self.assertEqual(report["wechat"]["sent"], 1)
            self.assertIn("原会话重试耗尽", send.call_args.args[1])
            self.assertIn("消息投递终止", send.call_args.args[1])
            self.assertEqual(self.wechat_scan()["wechat"]["sent"], 0)
            with closing(sqlite3.connect(self.database)) as db, db:
                db.execute("""UPDATE project_history_rounds SET report_status='completed',
                              completed_at='2030', native_turn_id='t', report_ref='report:t'""")
                db.execute("UPDATE notification_outbox SET status='sent',provider_message_id='ack' WHERE id='original'")
            self.assertEqual(self.wechat_scan()["wechat"]["sent"], 1)
            self.assertIn("原轮次已交付结果", send.call_args.args[1])
            self.assertIn("原消息已取得发送回执", send.call_args.args[1])
            self.assertEqual(send.call_count, 2)

    def test_wechat_tracks_original_round_after_retry_without_crossing_threads(self):
        self.insert_event("exhausted")
        with closing(sqlite3.connect(self.database)) as db, db:
            db.executescript("""
                ALTER TABLE event_logs ADD COLUMN project_id;
                UPDATE event_logs SET project_id='p', meta=json_set(meta,'$.thread_id','original');
                CREATE TABLE project_history_rounds
                    (id, project_id, native_thread_id, started_at, completed_at, report_status,
                     native_turn_id, report_ref);
                INSERT INTO project_history_rounds VALUES
                    ('round','p','original','2020',NULL,'pending',NULL,NULL),
                    ('other','p','different','2020','2030','completed','x','report:x');
            """)
        with patch.object(repair, "send_wechat", return_value="binding") as send, patch.object(
                repair, "model_call") as model:
            self.assertEqual(self.wechat_scan()["wechat"]["sent"], 1)
            self.assertIn("原会话重试耗尽", send.call_args.args[1])
            with closing(sqlite3.connect(self.database)) as db, db:
                db.execute("""UPDATE project_history_rounds SET report_status='failed', completed_at='2030',
                              native_turn_id='t', report_ref='report:t' WHERE id='round'""")
            self.assertEqual(self.wechat_scan()["wechat"]["sent"], 0)
            with closing(sqlite3.connect(self.database)) as db, db:
                db.execute("UPDATE project_history_rounds SET report_status='completed' WHERE id='round'")
            self.assertEqual(self.wechat_scan()["wechat"]["sent"], 1)
            self.assertIn("原轮次已交付结果", send.call_args.args[1])
            self.assertEqual(self.wechat_scan()["wechat"]["sent"], 0)
            model.assert_not_called()

    def test_wechat_code_fix_requires_matching_deployed_source_and_acceptance(self):
        self.init_repo()
        self.insert_event("exhausted")
        with patch.object(repair, "send_wechat", return_value="binding") as send, patch.object(
                repair, "model_call", return_value=self.response()) as model:
            report = self.wechat_scan("--propose")
            self.assertEqual(report["result"], "candidate")
            self.assertEqual(send.call_count, 1)
            self.assertIn("发现故障", send.call_args.args[1])
            path = self.state / report["revision"] / report["kind"] / "candidate.patch"
            repair.git(self.repo, "apply", str(path))
            package = self.repo / "src/mac_system"
            (package / "__init__.py").touch()
            version = repair.load_utility("mac_version", "runtime_version.py").source_version(package)
            self.assertEqual(self.wechat_scan()["wechat"]["sent"], 0)
            with closing(sqlite3.connect(self.database)) as db, db:
                db.execute("CREATE TABLE deployment_acceptance (deployment,result)")
                db.execute("INSERT INTO deployment_acceptance VALUES (?,?)", (
                    json.dumps({"runtime_version": version, "server_started_at": self.now.timestamp() + 1}),
                    json.dumps({"status": "pending_real_ui", "t4": {"status": "passed", "runtime_version": version}}),
                ))
            self.assertEqual(self.wechat_scan()["wechat"]["sent"], 0)
            with closing(sqlite3.connect(self.database)) as db, db:
                db.execute("UPDATE deployment_acceptance SET result=json_set(result,'$.status','passed')")
            drift = package / "unrelated.py"
            drift.touch()
            self.assertEqual(self.wechat_scan()["wechat"]["sent"], 0)
            drift.unlink()
            self.assertEqual(self.wechat_scan()["wechat"]["sent"], 1)
            self.assertIn("修复已验收", send.call_args.args[1])
            self.assertEqual(self.wechat_scan()["wechat"]["sent"], 0)
            model.assert_called_once()

    def test_repair_sender_reuses_bound_context_without_consuming_inbox(self):
        host = self.root / "service"
        host.mkdir()
        (host / ".env").write_text(f"WECHAT_CREDENTIALS_DIR={self.root}\n")
        (self.root / "account.json").write_text(json.dumps(
            {"botId": "bot", "userId": "owner", "botToken": "private"}))
        name = repair.fingerprint(["bot", "owner"])
        inbox = self.root / f"mac-inbox-{name}.json"
        inbox.write_text('{"context":"current"}')
        with patch.object(watchdog, "_wechat_post", side_effect=[{}, {"ret": -2}, {"message_id": 1}]) as post:
            for _ in range(2):
                with self.assertRaises(ValueError):
                    repair.send_wechat(host, "alert", client_id="stable")
            repair.send_wechat(host, "alert", client_id="stable")
            for call in post.call_args_list:
                self.assertEqual(call.args[1], "sendmessage")
                msg = call.args[2]["msg"]
                self.assertEqual((msg["to_user_id"], msg["context_token"], msg["client_id"]),
                                 ("owner", "current", "stable"))
        self.assertEqual(inbox.read_text(), '{"context":"current"}')
        self.insert_event("exhausted")
        with patch.object(watchdog, "_wechat_post", return_value={"ret": 0}) as post:
            self.assertEqual(self.wechat_scan(str(host))["wechat"]["sent"], 1)
            self.assertEqual(post.call_args.args[2]["msg"]["to_user_id"], "owner")

    def setup_wechat_context(self):
        with closing(sqlite3.connect(self.database)) as db, db:
            db.executescript("""
                ALTER TABLE notification_outbox ADD COLUMN id;
                ALTER TABLE notification_outbox ADD COLUMN recipient_id;
            """)
        (self.root / ".env").write_text("WECHAT_CREDENTIALS_DIR=.\n")
        self.account = self.root / "account.json"
        self.account.write_text('{"botId":"bot","userId":"owner","botToken":"private"}')
        self.inbox = self.root / f"mac-inbox-{repair.fingerprint(['bot', 'owner'])}.json"
        self.inbox.write_text('{"context":"old","context_time":1}')
        self.start = self.now - timedelta(minutes=10)
        self.receipts = self.state / "wechat.json"

    def context_event(self, name, seconds, outcome="reject", recipient="owner"):
        stamp = (self.start + timedelta(seconds=seconds)).replace(tzinfo=None).isoformat(" ")
        error = {"skip": "WeChat context rejected. Awaiting a new inbound message",
                 "reject": "WeChat send rejected or unconfirmed: {'ret': -2}"}.get(outcome)
        with closing(sqlite3.connect(self.database)) as db, db:
            db.execute("INSERT INTO notification_outbox VALUES (?,?,?,?,?,?,?,?,?)", (
                stamp, "terminal_failed" if error else "sent", error, "wechat",
                '{"context_rejected":true}' if error else '{}', "reminder",
                "ack" if outcome == "sent" else None, name, recipient,
            ))

    def test_wechat_outage_waits_for_its_own_contact_and_retries_one_current_notice(self):
        self.setup_wechat_context()
        self.context_event("first", 0)
        self.context_event("other", 1, "sent", recipient="someone-else")
        self.context_event("older", -1, "sent")
        self.context_event("unconfirmed", 2, "unconfirmed")
        with patch.object(watchdog, "_wechat_post", side_effect=[TimeoutError(), {"ret": 0}]) as post, \
                patch.object(repair, "model_call") as model:
            self.assertEqual(self.wechat_scan(str(self.root), expected=1)["wechat"]["pending"], 1)
            for index in range(21):
                self.context_event(f"skip{index}", 3 + index, "skip")
            self.context_event("foreign", 30, recipient="someone-else")
            report = self.wechat_scan(str(self.root), "--propose", expected=1)
            self.assertEqual(report["wechat"]["pending"], 1)
            self.assertEqual(report["counts"]["wechat_context_rejected"], 23)
            self.assertEqual(json.loads(self.receipts.read_text())["watching"], {})
            post.assert_not_called()
            model.assert_not_called()
            # Same offsets as the 13:38:03 rejection and the 13:46:04.422 inbound.
            contact = int(self.start.timestamp() * 1000) + 481422
            self.inbox.write_text(json.dumps({"context": "renewed", "context_time": contact}))
            self.assertEqual(self.wechat_scan(str(self.root), expected=1)["wechat"]["pending"], 1)
            self.context_event("different-id", 492, "sent")
            self.assertEqual(self.wechat_scan(str(self.root))["wechat"]["sent"], 1)
            self.assertEqual(post.call_args_list[0], post.call_args_list[1])
            message = post.call_args.args[2]["msg"]
            self.assertEqual(message["context_token"], "renewed")
            text = message["item_list"][0]["text_item"]["text"]
            self.assertIn("微信会话已恢复", text)
            self.assertNotIn("请给", text)
            self.assertNotIn("已失效", text)
            self.context_event("late-skip", 400, "skip")
            self.assertEqual(self.wechat_scan(str(self.root))["wechat"]["sent"], 0)
            self.assertEqual(post.call_count, 2)
        for private in ("private", "renewed", "someone-else", "owner"):
            self.assertNotIn(private, self.receipts.read_text())

    def test_wechat_outages_split_at_confirmed_delivery_and_keep_the_bound_account(self):
        self.setup_wechat_context()
        self.context_event("first", 0)
        self.context_event("same", 10)
        self.context_event("ack1", 20, "sent")
        self.context_event("second", 30)
        self.context_event("ack2", 40, "sent")
        with patch.object(watchdog, "_wechat_post", side_effect=[TimeoutError(), {"ret": 0}, {"ret": 0}]) as post:
            self.assertEqual(self.wechat_scan(str(self.root), expected=1)["wechat"]["pending"], 2)
            original = self.account.read_text()
            self.account.write_text(original.replace('"bot"', '"new-bot"'))
            self.assertEqual(self.wechat_scan(str(self.root), expected=1)["wechat"]["pending"], 2)
            self.assertEqual(post.call_count, 1)
            self.account.write_text(original)
            self.assertEqual(self.wechat_scan(str(self.root))["wechat"]["sent"], 2)
            ids = [call.args[2]["msg"]["client_id"] for call in post.call_args_list]
            self.assertEqual(ids[0], ids[1])
            self.assertNotEqual(ids[1], ids[2])
            self.assertEqual(self.wechat_scan(str(self.root))["wechat"]["sent"], 0)

    def test_wechat_legacy_queue_keeps_unrelated_alert_and_retires_sent_watches(self):
        self.setup_wechat_context()
        self.context_event("already-notified", -30)
        self.context_event("ack", -20, "sent")
        self.context_event("rejected", 0)
        self.context_event("skipped", 60, "skip")
        self.context_event("recovered", 492, "sent")
        self.state.mkdir()
        with closing(sqlite3.connect(self.database)) as db:
            record = {}
            repair.wechat_changes(db, record, self.now)
        header = "【MAC 修复助手 · 发现故障】12-18 13:38"
        expired = "\n微信会话已失效 × 1\n请给微信机器人发一条消息以恢复会话。"
        other = header + "\n消息投递终止 × 1"
        record.update(pending={"keep-id": other + expired, "remove-id": header + expired},
                      watching=dict.fromkeys(["already-notified", "rejected", "skipped"], repair.WECHAT_CONTEXT))
        self.receipts.write_text(json.dumps(record))
        with patch.object(watchdog, "_wechat_post", return_value={"ret": 0}) as post:
            self.assertEqual(self.wechat_scan(str(self.root))["wechat"]["sent"], 2)
            first, second = [call.args[2]["msg"] for call in post.call_args_list]
            self.assertEqual(first["client_id"], "keep-id")
            self.assertEqual(first["item_list"][0]["text_item"]["text"], other)
            self.assertIn("会话已恢复", second["item_list"][0]["text_item"]["text"])
            self.assertEqual(self.wechat_scan(str(self.root))["wechat"]["sent"], 0)
            self.assertEqual(json.loads(self.receipts.read_text())["watching"], {})

    def test_proposal_uses_committed_excerpts_and_leaves_tree_untouched(self):
        self.init_repo()
        self.insert_event("exhausted")
        source = self.repo / self.paths[0]
        committed = source.read_text()
        dirty = committed.replace("before", "garden diary")
        source.write_text(dirty)
        options = ["--database", str(self.database), "--repo", str(self.repo),
                   "--state-dir", str(self.state), "--propose"]

        def model(scratch, prompt, data, schema, name, *, trace):
            self.assertEqual(set(data), {"kind", "count", "excerpts"})
            self.assertEqual(data["count"], 1)
            self.assertNotIn("garden diary", json.dumps(data))
            self.assertIn("return 'before'", data["excerpts"][0]["source"])
            # An exclusive connection can open while the proposal is in progress.
            with closing(sqlite3.connect(self.database, timeout=0)) as db:
                db.execute("BEGIN EXCLUSIVE")
            (scratch / "temporary.json").write_text("temporary material")
            return self.response()

        with patch.object(repair, "model_call", side_effect=model) as mocked:
            with patch("builtins.print") as output:
                self.assertEqual(repair.main(options), 0)
                report = json.loads(output.call_args.args[0])
            self.assertEqual(report["result"], "candidate")
            self.assertEqual(self.propose()["result"], "already_claimed")
            mocked.assert_called_once()
        self.assertEqual(source.read_text(), dirty)
        claim = self.state / report["revision"] / report["kind"]
        self.assertEqual({path.name for path in claim.iterdir()}, {"candidate.patch", "diagnosis.json"})
        repair.git(self.repo, "apply", "--cached", "--check", str(claim / "candidate.patch"))
        self.assertEqual(source.read_text(), dirty)

    def test_feedback_uses_only_new_incidents_and_exact_candidate_match(self):
        self.init_repo()
        self.insert_event("exhausted", self.now - timedelta(minutes=1))
        with patch.object(repair, "model_call", return_value=self.response()):
            first = self.propose()
        kind = first["kind"]
        prior = repair.last_reports(self.state)
        # Apply the synthetic fixture only, inside this test's temporary Git repo.
        patch_path = self.state / first["revision"] / kind / "candidate.patch"
        repair.git(self.repo, "apply", "--index", str(patch_path))
        repair.git(self.repo, "-c", "user.name=Offline Test", "-c", "user.email=offline@example.invalid",
                   "commit", "-qm", "adopt fixture")
        later = self.now + timedelta(minutes=2)
        self.assertEqual(repair.scan(self.database, later, prior)[kind], 0)
        self.insert_event("exhausted", self.now + timedelta(minutes=1))
        counts = repair.scan(self.database, later, prior)
        self.assertEqual(counts[kind], 1)
        with patch.object(repair, "model_call", return_value={
            "decision": "insufficient_evidence", "edits": [],
        }) as model:
            report = repair.propose(self.repo, self.state, counts, through=later, previous=prior)
        self.assertEqual(report["result"], "insufficient_evidence")
        data = model.call_args.args[2]
        self.assertEqual(data["previous"], {"result": "candidate", "matches_current_code": True})
        self.assertNotIn("garden diary", json.dumps(data))
        self.assertNotIn("return 'before'", json.dumps(data))

    def test_concurrent_and_failed_calls_keep_the_claim(self):
        self.init_repo()
        started, release = Event(), Event()

        def model(*args, **kwargs):
            started.set()
            if not release.wait(10):
                raise AssertionError("fake model was left waiting")
            try:
                raise repair.HTTPError("https://example.invalid/", 429, "garden diary", {}, None)
            except OSError as error:
                raise RuntimeError(f"model request failed: {error}") from error

        with patch.object(repair, "model_call", side_effect=model) as mocked:
            with ThreadPoolExecutor(max_workers=1) as executor:
                future = executor.submit(self.propose)
                try:
                    self.assertTrue(started.wait(10))
                    self.assertEqual(self.propose()["result"], "already_claimed")
                finally:
                    release.set()
                report = future.result()
            self.assertEqual(report["result"], "model_failed")
            self.assertEqual(report["failure"], "http_429")
            self.assertEqual(self.propose()["result"], "already_claimed")
            mocked.assert_called_once()
        diagnosis = self.state / report["revision"] / report["kind"] / "diagnosis.json"
        self.assertNotIn("garden diary", diagnosis.read_text())

    def test_rejects_wrong_path_missing_anchor_syntax_and_scope_escape(self):
        self.init_repo()
        redact = repair.load_redactor()
        revision = repair.git(self.repo, "rev-parse", "HEAD").decode().strip()
        sources = repair.snapshot(self.repo, revision, "continuation_exhausted", redact)
        for field, value in [
            ("path", "../outside.py"),
            ("before", "missing"),
            ("after", "return ("),
            ("after", "return 'after'\n\ndef outside():\n    pass"),
        ]:
            with self.subTest(field=field, value=value):
                response = self.response()
                response["edits"][0][field] = value
                with self.assertRaises((SyntaxError, ValueError)):
                    repair.candidate(response, sources, redact)
        self.assertEqual(repair.candidate(
            {"decision": "insufficient_evidence", "edits": []}, sources, redact,
        ), ("", None))
        with patch.object(repair, "model_call") as model:
            with self.assertRaises(ValueError):
                repair.propose(self.repo, self.repo / "state", self.counts, through=self.now, previous={})
        model.assert_not_called()
