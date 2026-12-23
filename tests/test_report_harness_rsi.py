import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

from scripts.report_harness_rsi import build_report, environment_scope


class HarnessRsiReportTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        base = Path(self.temp.name)
        self.db = base / "test.sqlite3"
        self.workspace = base / "project"
        self.workspace.mkdir()
        with sqlite3.connect(self.db) as conn:
            conn.executescript("""
                CREATE TABLE projects (id TEXT PRIMARY KEY, workspace_path TEXT);
                CREATE TABLE agent_sessions (
                    id TEXT PRIMARY KEY, project_id TEXT, task_name TEXT, status TEXT,
                    created_at TEXT, result TEXT
                );
            """)
            conn.execute("INSERT INTO projects VALUES (?, ?)", ("p1", str(self.workspace)))

    def add_session(self, session_id, task, result, *, status="completed", project="p1", when="2026-01-01"):
        with sqlite3.connect(self.db) as conn:
            conn.execute("INSERT INTO agent_sessions VALUES (?, ?, ?, ?, ?, ?)",
                         (session_id, project, task, status, when, json.dumps(result)))

    def receipt(self, *, feedback=None, extra=None, scope=None):
        return {"environment_scope": scope or environment_scope(self.workspace), "environment": {
            "verify_shell": {"feedback": feedback, "extra_checks": extra}}}

    def test_counts_current_scope_deduplicates_tasks_and_marks_missing_feedback_unknown(self):
        self.add_session("1", "task-a", self.receipt(feedback={
            "observed_missing": ["pytest", "node"], "missed": ["node"],
            "additional_warnings": ["pytest"], "repeated_after_warning": ["pytest"],
            "resolved": []}, extra=["pytest"]))
        # A later receipt for same task replaces the earlier task-level evidence.
        self.add_session("2", "task-a", self.receipt(feedback={
            "observed_missing": ["pytest"], "missed": [], "additional_warnings": [],
            "repeated_after_warning": ["pytest"], "resolved": ["ruff"]}, extra=["ruff"]), when="2026-02-01")
        self.add_session("3", "task-b", self.receipt(feedback=None, extra=["ruff"]))
        self.add_session("4", "foreign", self.receipt(feedback={"observed_missing": ["node"]},
                           extra=["node"], scope="other-directory-hash"))
        self.add_session("5", "running", self.receipt(feedback={"observed_missing": ["node"]}), status="running")
        self.add_session("6", "other", self.receipt(), project="p2", when="2026-05-01")
        report = build_report(self.db, "p1", limit=2)
        self.assertEqual(report["sample"], {"tasks": 2, "with_extra_checks": 2,
                                            "without_extra_checks": 0, "with_feedback": 1, "unknown": 1})
        self.assertEqual(report["observed"]["unique_missing"], 1)
        self.assertEqual(report["observed"]["recovered"], 1)
        self.assertEqual(report["observed"]["unknown_tasks"], 1)
        self.assertEqual(report["coverage_same_observed_missing"]["fixed"]["total"], 1)
        self.assertIn("不可推断", report["coverage_same_observed_missing"]["failure_reduction_inference"])

    def test_coverage_counts_actual_warnings_per_task(self):
        from mac_system.agents.environment_doctor import feedback

        for task, missing, extra, observed in [
            ("first", [], [], {"ruff"}),
            ("warn", ["ruff"], ["ruff"], {"ruff"}),
            ("static", ["pytest"], [], {"pytest"}),
            ("only-warning", ["ruff"], ["ruff"], set()),
        ]:
            receipt = self.receipt(extra=extra)
            shell = receipt["environment"]["verify_shell"]
            shell["missing_on_path"] = missing
            shell["feedback"] = feedback(receipt["environment"], observed)
            if task == "warn":
                receipt["retry_of"] = "first"
            self.add_session(task, task, receipt, status="failed" if observed else "completed")
        self.add_session("partial", "partial", self.receipt(feedback={"observed_missing": ["private"]}))
        report = build_report(self.db, "p1")
        coverage = report["coverage_same_observed_missing"]
        self.assertEqual(coverage["fixed"], {"covered": 1, "total": 3})
        self.assertEqual(coverage["extended"], {"covered": 2, "total": 3})
        self.assertEqual(report["observed"]["unique_missing"], 2)
        self.assertEqual(report["observed"]["additional_warnings"], 2)
        self.assertEqual(report["observed"]["original_check_missed"], 2)
        self.assertEqual(report["observed"]["extended_check_missed"], 1)
        self.assertEqual(report["observed"]["retry_tasks"], 1)
        self.assertEqual(report["sample"]["unknown"], 1)
        self.assertNotIn("private", json.dumps(report))

    def test_empty_sample_and_limit_validation(self):
        report = build_report(self.db, "p1")
        self.assertEqual(report["sample"]["tasks"], 0)
        self.assertEqual(report["coverage_same_observed_missing"]["extended"], {"covered": 0, "total": 0})
        for limit in (0, -1, 10001):
            with self.assertRaises(ValueError):
                build_report(self.db, "p1", limit)

    def test_preexisting_or_incomplete_evidence_cannot_prove_improvement(self):
        for key, counts in [("legacy", None), ("malformed", {"failed": 0, "passed": True})]:
            fb = {"observed_missing": [], "missed": [], "repeated_after_warning": [],
                  "additional_warnings": ["ruff"], "resolved": []}
            if counts is not None:
                fb["verification"] = counts
            receipt = self.receipt(feedback=fb, extra=["ruff"])
            if counts is not None:
                receipt["environment"]["verify_shell"]["repeat_warnings"] = ["ruff"]
            self.add_session(key, key, receipt)
        report = build_report(self.db, "p1")
        self.assertEqual(report["repeat_warning_tasks"]["total"], 1)
        self.assertEqual(report["repeat_warning_tasks"]["unknown"], 1)
        self.assertEqual(report["repeat_warning_tasks"]["some_check_passed"], 0)
        self.assertEqual(report["repeat_warning_tasks"]["no_verification"], 0)

    def test_tool_error_is_not_a_skipped_verification(self):
        fb = {"observed_missing": [], "missed": [], "repeated_after_warning": [],
              "additional_warnings": ["ruff"], "resolved": [],
              "verification": {"failed": 0, "passed": 0, "errors": 1}}
        receipt = self.receipt(feedback=fb, extra=["ruff"])
        receipt["environment"]["verify_shell"]["repeat_warnings"] = ["ruff"]
        self.add_session("err", "err", receipt)
        outcomes = build_report(self.db, "p1")["repeat_warning_tasks"]
        self.assertEqual(outcomes["tool_error"], 1)
        self.assertEqual(outcomes["no_verification"], 0)

    def test_database_is_opened_read_only(self):
        build_report(self.db, "p1")
        with sqlite3.connect(self.db) as conn:
            self.assertEqual(conn.execute("PRAGMA integrity_check").fetchone()[0], "ok")


if __name__ == "__main__":
    unittest.main()
