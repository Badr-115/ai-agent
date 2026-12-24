"""Offline acceptance tests for durable metadata and bounded read-only resume."""
import argparse
import io
import json
import subprocess
import sys
from types import SimpleNamespace
from contextlib import redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import main
from agents.coding_agent import CodingAgent, ScriptedProvider
from core.protocol import AgentStep
from core.journal import RunJournal, JournalError
from tools.registry import ToolRegistry
from tools.workspace import Workspace, WorkspaceError

GOAL = "Inspect the sample and do not persist this secret-marker"


def step(action, **kwargs):
    return AgentStep(action=action, reason="test", **kwargs)


class JournalTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        (self.root / "sample.txt").write_text("private-content-marker", encoding="utf-8")

    def open(self, **kwargs):
        return RunJournal.open(self.root, GOAL, max_steps=4, **kwargs)

    async def test_checkpoint_and_unknown_provider_usage(self):
        with self.open() as journal:
            report = await CodingAgent(ScriptedProvider([
                step("read_file", path="sample.txt"), step("finish", summary="secret-marker"),
            ]), ToolRegistry(Workspace(self.root)), max_steps=4, journal=journal).run(GOAL)
            journal.finish(report.status)
            run_id = journal.data.run_id
        checkpoint = RunJournal.inspect(self.root, run_id)
        self.assertEqual(checkpoint["status"], "inspected")
        self.assertEqual(checkpoint["metrics"]["model_attempts"], 2)
        self.assertEqual(checkpoint["tool_events"][0]["tool"], "read_file")
        self.assertEqual(len(checkpoint["tool_events"]), 1)
        self.assertIsNone(checkpoint["metrics"]["total_tokens"])
        self.assertIsNone(report.metrics.total_tokens)
        self.assertEqual(report.run_id, run_id)
        self.assertGreaterEqual(report.metrics.model_ms, 0)
        self.assertEqual(report.metrics.tool_calls, 1)
        self.assertNotIn("secret-marker", json.dumps(checkpoint))
        self.assertNotIn("private-content-marker", json.dumps(checkpoint))

    async def test_resume_preserves_budget_without_replaying(self):
        with self.open() as journal:
            run_id = journal.data.run_id
            journal.reserve_model()  # interrupted before its outcome was confirmed
        with self.open(resume_id=run_id) as journal:
            provider = ScriptedProvider([step("read_file", path="sample.txt"), step("finish")])
            report = await CodingAgent(provider, ToolRegistry(Workspace(self.root)),
                                       max_steps=4, journal=journal).run(GOAL)
            journal.finish(report.status)
            self.assertEqual(provider.index, 2)
            self.assertEqual(report.metrics.model_attempts, 3)
            self.assertEqual(report.metrics.model_responses, 2)
        with self.assertRaises(JournalError):
            with self.open(resume_id=run_id):
                pass

    def test_concurrent_resume_is_rejected(self):
        with self.open() as journal:
            with self.assertRaises(JournalError):
                with self.open(resume_id=journal.data.run_id):
                    pass

    def test_no_resume_after_writes_or_tests_and_no_budget_reset(self):
        for flags in [{"allow_writes": True}, {"allow_checks": True}]:
            with self.open(**flags) as journal:
                run_id = journal.data.run_id
                journal.reserve_model()
            with self.assertRaises(JournalError):
                with self.open(resume_id=run_id):
                    pass
        with self.open() as journal:
            run_id = journal.data.run_id
            for _ in range(4): journal.reserve_model()
        with self.assertRaises(JournalError):
            with self.open(resume_id=run_id):
                pass

    def test_wrong_goal_and_protected_metadata(self):
        with self.open() as journal:
            run_id = journal.data.run_id
        with self.assertRaises(JournalError):
            with RunJournal.open(self.root, "a different goal", max_steps=4, resume_id=run_id):
                pass
        ws = Workspace(self.root)
        with self.assertRaises(WorkspaceError):
            ws.read_file(f".agent-runs/{run_id}.json")
        self.assertNotIn(".agent-runs", ws.list_files())
        with self.assertRaises(JournalError):
            RunJournal.inspect(self.root, "../sample.txt")

    def test_symlink_directory_rejected(self):
        with TemporaryDirectory() as other:
            (self.root / ".agent-runs").symlink_to(other, target_is_directory=True)
            with self.assertRaises(JournalError):
                with self.open(): pass
            self.assertEqual(list(Path(other).iterdir()), [])

    async def test_cli_journal_and_resume_without_paid_provider(self):
        args = argparse.Namespace(workspace=self.root, goal=GOAL, apply=False,
            allow_checks=False, approve_each=False, max_steps=4, model=None,
            keep_unverified=False, journal=True, resume=None)
        with patch("providers.gemini_provider.GeminiProvider", return_value=ScriptedProvider([
            step("read_file", path="sample.txt"), step("finish")])):
            buf = io.StringIO()
            with redirect_stdout(buf):
                self.assertEqual(await main.execute(args), 0)
        result = json.loads(buf.getvalue())
        self.assertEqual(RunJournal.inspect(self.root, result["run_id"])["status"], "inspected")

    async def test_provider_reported_tokens_not_invented(self):
        class Metered(ScriptedProvider):
            async def generate_structured(self, *args, **kwargs):
                result = await super().generate_structured(*args, **kwargs)
                self.last_usage = {"input_tokens": 12, "output_tokens": 3, "total_tokens": 17}
                return result
        report = await CodingAgent(Metered([step("finish")]), ToolRegistry(Workspace(self.root))).run(GOAL)
        self.assertEqual(report.metrics.input_tokens, 12)
        self.assertEqual(report.metrics.output_tokens, 3)
        self.assertEqual(report.metrics.total_tokens, 17)
        self.assertEqual(report.metrics.usage_samples, 1)
        self.assertEqual(report.metrics.total_token_samples, 1)

    def test_abrupt_process_exit_releases_lock_and_preserves_budget(self):
        code = """import os, sys
from pathlib import Path
from core.journal import RunJournal
with RunJournal.open(Path(sys.argv[1]), sys.argv[2], max_steps=4) as j:
    j.reserve_model()
    print(j.data.run_id, flush=True)
    os._exit(17)
"""
        child = subprocess.run([sys.executable, "-c", code, str(self.root), GOAL],
                               capture_output=True, text=True, check=False)
        self.assertEqual(child.returncode, 17, child.stderr)
        run_id = child.stdout.strip()
        result = subprocess.run([sys.executable, "main.py", "--workspace", str(self.root),
                                 "--inspect-run", run_id], capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)["metrics"]["model_attempts"], 1)
        with self.open(resume_id=run_id) as journal:
            self.assertEqual(journal.data.metrics.model_attempts, 1)
            journal.reserve_model()
            self.assertEqual(journal.data.metrics.model_attempts, 2)

    async def test_gemini_sdk_usage_metadata_mapping_offline(self):
        from providers.gemini_provider import GeminiProvider
        class FakeModels:
            async def generate_content(self, **kwargs):
                return SimpleNamespace(parsed=step("finish"), text=None,
                    usage_metadata=SimpleNamespace(prompt_token_count=12,
                        candidates_token_count=3, total_token_count=19))
        p = GeminiProvider.__new__(GeminiProvider)
        p.model_name = "offline-fake"
        p.client = SimpleNamespace(aio=SimpleNamespace(models=FakeModels()))
        report = await CodingAgent(p, ToolRegistry(Workspace(self.root))).run(GOAL)
        self.assertEqual(report.metrics.total_tokens, 19)
        self.assertEqual(report.metrics.output_tokens, 3)

    def test_legacy_writer_cannot_overwrite_journal(self):
        from agents.autonomous_engineer import FullyAutonomousBuilder
        old = FullyAutonomousBuilder.__new__(FullyAutonomousBuilder)
        old.workspace = self.root
        with self.open() as journal:
            with self.assertRaises(ValueError):
                old.create_file(f".AGENT-RUNS/{journal.data.run_id}.json", "corrupt")
            (self.root / "alias").symlink_to(self.root / ".agent-runs", target_is_directory=True)
            with self.assertRaises(ValueError):
                old.create_file(f"alias/{journal.data.run_id}.json", "corrupt")

    async def test_failed_journal_write_rolls_back_unverified_source(self):
        args = argparse.Namespace(workspace=self.root, goal=GOAL, apply=True,
            allow_checks=False, approve_each=False, max_steps=4, model=None,
            keep_unverified=False, journal=True, resume=None)
        provider = ScriptedProvider([step("preview_file", path="sample.txt", content="changed"),
                                     step("write_file", path="sample.txt", content="changed")])
        original = RunJournal.record_tool
        def fail_on_write(journal, step_no, tool, ok, elapsed):
            if tool == "write_file":
                raise OSError("simulated checkpoint failure after file write")
            return original(journal, step_no, tool, ok, elapsed)
        with patch("providers.gemini_provider.GeminiProvider", return_value=provider), \
                patch.object(RunJournal, "record_tool", fail_on_write):
            with self.assertRaises(OSError):
                await main.execute(args)
        self.assertEqual((self.root / "sample.txt").read_text(), "private-content-marker")
