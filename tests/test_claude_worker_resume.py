"""Offline coverage for Claude worker session resume wiring."""

import asyncio
import json
import unittest
from pathlib import Path
from unittest.mock import patch

from mac_system.agents.claude_worker import ClaudeCodeRuntime
from mac_system.agents.runtime import WorkerSession


SESSION = "123e4567-e89b-12d3-a456-426614174000"


class _Stdin:
    def __init__(self):
        self.data = []

    def write(self, data):
        self.data.append(data)

    async def drain(self):
        pass

    def close(self):
        pass


class _Process:
    def __init__(self, events):
        self.stdin = _Stdin()
        self.stdout = asyncio.StreamReader()
        self.stderr = asyncio.StreamReader()
        self.returncode = 0
        self.pid = 123
        self.stdout.feed_data(
            ("\n".join(json.dumps(event) for event in events) + "\n").encode()
        )
        self.stdout.feed_eof()
        self.stderr.feed_eof()

    async def wait(self):
        return 0

    def kill(self):
        pass


class _Guard:
    total_budget_exceeded = False
    max_total_active_seconds = 900.0
    total_active_seconds = 0.0

    def __init__(self, *args, **kwargs):
        pass

    def poll(self):
        return []

    def cleanup(self):
        pass


class ClaudeWorkerResumeTests(unittest.IsolatedAsyncioTestCase):
    async def _run(self, worker_session=None, mcp_endpoint=None):
        runtime = ClaudeCodeRuntime(Path("claude"))
        events = [
            {"type": "system", "subtype": "init", "session_id": SESSION},
            {"type": "result", "result": "ok"},
        ]
        process = _Process(events)
        with (
            patch(
                "mac_system.agents.claude_worker.asyncio.create_subprocess_exec",
                return_value=process,
            ) as spawn,
            patch("mac_system.agents.claude_worker._DetachedToolProcessGuard", _Guard),
        ):
            result = await runtime._run_session(
                agent_type="worker",
                task_prompt="do work",
                system_prompt_file=Path("/tmp/system-prompt"),
                worktree=Path("/tmp/worktree"),
                output_schema=None,
                allowed_tools=["Read"] if mcp_endpoint else [],
                readonly_dirs=[],
                timeout_seconds=5,
                mcp_endpoint=mcp_endpoint,
                worker_session=worker_session,
            )
        return result, spawn.call_args.args, process

    @staticmethod
    def _mcp_endpoint():
        return {
            "url": "http://localhost/mcp",
            "headers": [{"value": "Bearer test-token"}],
        }

    async def test_first_delegation_stores_init_session_id(self):
        stored = []
        session = WorkerSession(None, stored.append)
        result, command, _ = await self._run(session, self._mcp_endpoint())
        self.assertTrue(result.success)
        self.assertEqual(stored, [SESSION])
        self.assertNotIn("--resume", command)

    async def test_resume_uses_exact_host_validated_id(self):
        stored = []
        session = WorkerSession(SESSION, stored.append)
        result, command, _ = await self._run(session, self._mcp_endpoint())
        self.assertTrue(result.success)
        resume_index = command.index("--resume")
        self.assertEqual(
            command[resume_index + 1],
            "123e4567-e89b-12d3-a456-426614174000",
        )
        self.assertNotIn("--continue", command)
        self.assertEqual(stored, [SESSION])

    async def test_different_session_is_not_accepted(self):
        session = WorkerSession("123e4567-e89b-12d3-a456-426614174001", lambda _: None)
        with self.assertRaisesRegex(ValueError, "unexpected session"):
            await self._run(session, self._mcp_endpoint())

    async def test_non_delegated_execution_has_no_resume_behavior(self):
        result, command, _ = await self._run()
        self.assertTrue(result.success)
        self.assertNotIn("--resume", command)
        self.assertNotIn("--continue", command)


if __name__ == "__main__":
    unittest.main()
