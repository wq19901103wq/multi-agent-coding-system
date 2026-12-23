#!/usr/bin/env python3
"""只读汇总当前项目目录下的 verify_shell 诊断。每个任务内按缺失项去重。"""
from __future__ import annotations

import argparse
import hashlib
import json
import sqlite3
import sys
from contextlib import closing
from pathlib import Path
from typing import Any

MAX_LIMIT = 10000
FEEDBACK_KEYS = ("observed_missing", "additional_warnings", "missed",
                 "repeated_after_warning", "resolved")


def environment_scope(workspace: str | Path) -> str:
    return hashlib.sha256(str(Path(workspace).resolve()).encode()).hexdigest()


def _feedback(shell: dict) -> dict[str, set[str]] | None:
    feedback = shell.get("feedback")
    if not isinstance(feedback, dict):
        return None
    result = {}
    for key in FEEDBACK_KEYS:
        values = feedback.get(key)
        if not isinstance(values, list) or any(not isinstance(v, str) or not v for v in values):
            return None
        result[key] = set(values)
    # Old or partial evidence cannot establish which checks actually warned.
    hits, misses = result["repeated_after_warning"], result["missed"]
    if (hits & misses or hits | misses != result["observed_missing"]
            or result["resolved"] & (result["observed_missing"] | result["additional_warnings"])):
        return None
    return result


def _followup(shell: dict, feedback: dict[str, set[str]] | None) -> str:
    warnings = shell["repeat_warnings"]
    if not feedback or not isinstance(warnings, list) or not all(isinstance(w, str) and w for w in warnings):
        return "unknown"
    if feedback["observed_missing"].intersection(warnings):
        return "same_missing"
    counts = shell["feedback"].get("verification")
    if not isinstance(counts, dict) or any(type(counts.get(key)) is not int or counts[key] < 0
                                          for key in ("passed", "failed")):
        return "unknown"
    errors = counts.get("errors", 0)
    if type(errors) is not int or errors < 0:
        return "unknown"
    if errors:
        return "tool_error"
    if counts["passed"]:
        return "some_check_passed"
    return "other_failures_only" if counts["failed"] else "no_verification"


def build_report(db: str | Path, project_id: str, limit: int = 100) -> dict[str, Any]:
    if not project_id:
        raise ValueError("--project-id 不能为空")
    if type(limit) is not int or not 1 <= limit <= MAX_LIMIT:
        raise ValueError(f"--limit 必须是 1 到 {MAX_LIMIT} 的正整数")
    uri = Path(db).expanduser().resolve().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True)) as conn:
        conn.execute("BEGIN")
        project = conn.execute("SELECT workspace_path FROM projects WHERE id = ?", (project_id,)).fetchone()
        if not project or not project[0]:
            raise ValueError("找不到项目工作目录")
        rows = conn.execute("""
            WITH scoped AS (
                SELECT id, created_at,
                       json_extract(result, '$.environment.verify_shell') AS diagnostic,
                       json_type(result, '$.retry_of') = 'text' AS retry,
                       row_number() OVER (
                           PARTITION BY task_name ORDER BY created_at DESC, id DESC
                       ) AS rank
                  FROM agent_sessions
                 WHERE project_id = ? AND status IN ('completed', 'failed', 'conflict')
                   AND json_valid(result)
                   AND json_extract(result, '$.environment_scope') = ?
                   AND json_type(result, '$.environment.verify_shell') = 'object'
            )
            SELECT diagnostic, retry FROM scoped WHERE rank = 1
            ORDER BY created_at DESC, id DESC LIMIT ?
        """, (project_id, environment_scope(project[0]), limit)).fetchall()

    all_observed: set[str] = set()
    fixed = extended = total = warnings = resolved = unknown = extra = retries = 0
    followup = dict.fromkeys(("same_missing", "some_check_passed", "other_failures_only",
                              "tool_error", "no_verification", "unknown"), 0)
    for diagnostic, retry in rows:
        shell = json.loads(diagnostic)
        extra += bool(shell.get("extra_checks"))
        retries += bool(retry)
        feedback = _feedback(shell)
        if shell.get("repeat_warnings"):
            followup[_followup(shell, feedback)] += 1
        if feedback is None:
            unknown += 1
            continue
        observed = feedback["observed_missing"]
        additional = feedback["additional_warnings"]
        hits = feedback["repeated_after_warning"]
        all_observed.update(observed)
        total += len(observed)
        fixed += len(hits - additional)
        extended += len(hits)
        warnings += len(additional)
        resolved += len(feedback["resolved"])

    return {
        "project_id": project_id,
        "repeat_warning_tasks": {"total": sum(followup.values()), **followup},
        "sample": {"tasks": len(rows), "with_extra_checks": extra, "without_extra_checks": len(rows) - extra,
                   "with_feedback": len(rows) - unknown, "unknown": unknown},
        "observed": {"unique_missing": len(all_observed), "original_check_missed": total - fixed,
                     "extended_check_missed": total - extended, "additional_warnings": warnings,
                     "failed_again_after_warning": extended, "recovered": resolved,
                     "unknown_tasks": unknown, "retry_tasks": retries},
        "coverage_same_observed_missing": {
            "fixed": {"covered": fixed, "total": total},
            "extended": {"covered": extended, "total": total},
            "failure_reduction_inference": "仅凭提前预警覆盖率和重试任务数，不可推断失败是否减少。",
        },
        "note": "仅统计当前项目目录的终态任务。每项任务内按缺失项去重。部分命令成功不能证明原验证已通过。",
    }


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="离线汇总 verify_shell Harness RSI 效果（只读数据库）")
    parser.add_argument("--db", required=True, help="SQLite 数据库路径")
    parser.add_argument("--project-id", required=True, help="项目 ID")
    parser.add_argument("--limit", type=int, default=100, help=f"最多扫描最近诊断记录，1–{MAX_LIMIT}，默认 100")
    parser.add_argument("--json", action="store_true", help="输出 JSON")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        report = build_report(args.db, args.project_id, args.limit)
    except (ValueError, OSError, sqlite3.Error):
        print("无法生成报告，请检查数据库、项目 ID 和样本上限。", file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        s, o, c = report["sample"], report["observed"], report["coverage_same_observed_missing"]
        print(f"Harness RSI 离线报告（项目 {report['project_id']}）")
        print(f"共 {s['tasks']} 项任务，其中 {s['with_extra_checks']} 项增加了检查，"
              f"{s['unknown']} 项反馈未知，{o['retry_tasks']} 项为显式重试。")
        print(f"观察到 {o['unique_missing']} 种缺失。固定检查漏报 {o['original_check_missed']} 次，"
              f"扩展检查漏报 {o['extended_check_missed']} 次。")
        print(f"额外预警 {o['additional_warnings']} 次，提醒后仍失败 {o['failed_again_after_warning']} 次，"
              f"重新检查已恢复 {o['recovered']} 次。")
        if c["fixed"]["total"]:
            print(f"对同一批实际缺失，固定检查预警 {c['fixed']['covered']}/{c['fixed']['total']}，"
                  f"扩展检查预警 {c['extended']['covered']}/{c['extended']['total']}。")
        else:
            print("暂无可计算预警覆盖率的实际缺失记录。")
        f = report["repeat_warning_tasks"]
        if f["total"]:
            print(f"{f['total']} 项任务收到了重复失败提示，其中 {f['same_missing']} 项仍遇到相同缺失，"
                  f"{f['some_check_passed']} 项有命令成功，{f['other_failures_only']} 项仅遇到其他失败，"
                  f"{f['tool_error']} 项遇到工具异常，{f['no_verification']} 项没有返回验证结果，"
                  f"{f['unknown']} 项情况未知。")
        print(c["failure_reduction_inference"])
        print(report["note"])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
