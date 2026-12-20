"""Unit tests for the provider-policy recovery ladder (src/specular/policy_recovery.py)."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

SRC = Path(__file__).resolve().parents[2] / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from specular import policy_recovery  # noqa: E402
from specular.adapters.utils.policy import POLICY_BLOCKED_RC  # noqa: E402
from specular.policy_recovery import Ladder, Step  # noqa: E402


def walk(
    ladder: Ladder,
    budget: int,
    *,
    session: bool = True,
    can_compact: bool = True,
    changed: bool = True,
) -> list[Step]:
    """Every step the ladder takes while each attempt is blocked again."""
    steps: list[Step] = []
    tick = [0]

    def snapshot() -> policy_recovery.Snapshot:
        if changed:
            tick[0] += 1
        return {"0/notes.md": (tick[0], 1)}

    while True:
        step = ladder.plan(
            spent=len(steps),
            budget=budget,
            session=session,
            can_compact=can_compact,
            snapshot=snapshot,
        )
        if step is None:
            return steps
        ladder.begin(step, snapshot() if step is Step.FRESH else None)
        steps.append(step)


class TestLadder(unittest.TestCase):
    def test_default_budget_walk_matches_the_agreed_schedule(self) -> None:
        ladder = Ladder()
        steps = walk(ladder, 40)

        self.assertEqual(len(steps), 40)
        cycle = [Step.CONTINUE] * 5 + [Step.COMPACT] * 2 + [Step.FRESH]
        self.assertEqual(steps, (cycle * 5)[:40])
        fresh_units = [index + 1 for index, step in enumerate(steps) if step is Step.FRESH]
        self.assertEqual(fresh_units, [8, 16, 24, 32, 40])
        self.assertEqual(ladder.conversation, 5)

    def test_without_compaction_a_conversation_is_five_continuations(self) -> None:
        steps = walk(Ladder(), 12, can_compact=False)

        self.assertEqual(steps, ([Step.CONTINUE] * 5 + [Step.FRESH]) * 2)

    def test_without_a_session_compaction_is_skipped(self) -> None:
        steps = walk(Ladder(), 6, session=False)

        self.assertEqual(steps, [Step.CONTINUE] * 5 + [Step.FRESH])

    def test_failed_compaction_moves_straight_to_a_fresh_conversation(self) -> None:
        ladder = Ladder(continuations=5, compactions=1)
        ladder.compaction_failed()

        step = ladder.plan(spent=6, budget=40, session=True, can_compact=True, snapshot=dict)

        self.assertIs(step, Step.FRESH)

    def test_two_unchanged_fresh_conversations_end_recovery(self) -> None:
        ladder = Ladder()
        steps = walk(ladder, 40, can_compact=False, changed=False)

        # Original conversation, then fresh conversations 1 and 2; neither changed anything.
        self.assertEqual(steps, ([Step.CONTINUE] * 5 + [Step.FRESH]) * 2 + [Step.CONTINUE] * 5)
        self.assertTrue(ladder.stalled_out())

    def test_a_changed_conversation_resets_the_stall_count(self) -> None:
        ladder = Ladder(conversation=1, continuations=5, compactions=2, stalled=1)
        ladder.baseline = {"0/a": (1, 1)}

        step = ladder.plan(spent=10, budget=40, session=True, can_compact=True, snapshot=lambda: {"0/a": (2, 1)})

        self.assertIs(step, Step.FRESH)
        self.assertEqual(ladder.stalled, 0)

    def test_unknown_progress_after_a_restart_counts_as_progress(self) -> None:
        ladder = Ladder(conversation=2, continuations=5, compactions=2, stalled=1)

        step = ladder.plan(spent=20, budget=40, session=True, can_compact=True, snapshot=dict)

        self.assertIs(step, Step.FRESH)
        self.assertEqual(ladder.stalled, 0)

    def test_the_original_conversation_never_counts_as_stalled(self) -> None:
        ladder = Ladder(continuations=5, compactions=2)
        ladder.baseline = {}

        self.assertIs(ladder.plan(spent=7, budget=40, session=True, can_compact=True, snapshot=dict), Step.FRESH)
        self.assertEqual(ladder.stalled, 0)

    def test_spent_budget_ends_recovery_before_any_step(self) -> None:
        self.assertIsNone(Ladder().plan(spent=3, budget=3, session=True, can_compact=True, snapshot=dict))
        self.assertIsNone(Ladder().plan(spent=0, budget=0, session=True, can_compact=True, snapshot=dict))

    def test_research_context_starts_at_the_second_fresh_conversation_and_rotates(self) -> None:
        texts = [Ladder(conversation=n).research_context() for n in range(6)]

        self.assertEqual(texts[:2], ["", ""])
        self.assertIn("This task is part of Specular", texts[2])
        self.assertIn("standard formal-methods practice", texts[3])
        self.assertIn("software-reliability work", texts[4])
        self.assertEqual(texts[5], texts[2])
        for text in texts[2:]:
            self.assertTrue(text.startswith("\n\n## Context for this task\n"))
            self.assertNotIn("authoriz", text.lower())

    def test_step_labels_name_the_next_position(self) -> None:
        self.assertEqual(
            policy_recovery.step_label(Step.CONTINUE, Ladder(continuations=2)),
            "continuing the same session (3/5)",
        )
        self.assertEqual(
            policy_recovery.step_label(Step.COMPACT, Ladder(continuations=5)),
            "compacting the session before continuing (1/2)",
        )
        self.assertEqual(policy_recovery.step_label(Step.FRESH, Ladder()), "starting fresh conversation 1")
        self.assertEqual(
            policy_recovery.step_label(Step.FRESH, Ladder(conversation=3)),
            "starting fresh conversation 4 with research context 3",
        )

    def test_cursor_round_trip_drops_only_the_process_local_baseline(self) -> None:
        ladder = Ladder(conversation=2, continuations=3, compactions=1, stalled=1, fresh_pending=True)
        ladder.baseline = {"0/a": (1, 1)}

        restored = Ladder.from_cursor(ladder.cursor())

        self.assertEqual(restored, ladder)
        self.assertIsNone(restored.baseline)

    def test_malformed_cursor_values_fall_back_to_zero(self) -> None:
        restored = Ladder.from_cursor({"policy_conversation": -1, "policy_stalled": True, "policy_fresh_pending": 1})

        self.assertEqual(restored, Ladder())

    def test_only_native_compactors_are_eligible(self) -> None:
        for agent in ("agy", "claude-code", "codex", "copilot-cli", "opencode", "pi"):
            self.assertTrue(policy_recovery.can_compact(agent))
        self.assertFalse(policy_recovery.can_compact("cursor-cli"))

    def test_sandboxed_agents_are_not_compacted(self) -> None:
        for sandbox in ("on", "ON", "On", "off", ""):
            with self.subTest(sandbox=sandbox), mock.patch.dict(os.environ, {"SPECULAR_SANDBOX": sandbox}):
                sandboxed = sandbox.lower() == "on"
                for agent in ("agy", "claude-code", "codex", "copilot-cli", "opencode"):
                    self.assertEqual(policy_recovery.can_compact(agent), not sandboxed, agent)
                self.assertTrue(policy_recovery.can_compact("pi"))
                for agent in ("cursor-cli", "kiro-cli"):
                    self.assertFalse(policy_recovery.can_compact(agent), agent)


class TestWorkspaceSnapshot(unittest.TestCase):
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)

    def write(self, relative: str, text: str = "x") -> Path:
        path = self.root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
        return path

    def test_launcher_files_and_hidden_paths_never_count_as_progress(self) -> None:
        log = self.root / "spec-validation.log"
        runtime = [log, log.with_suffix(".usage.json"), policy_recovery.compaction_receipt(log)]
        self.write("spec/bug-report.md")
        before = policy_recovery.workspace_snapshot([self.root], runtime)

        for relative in (
            "spec-validation.log",
            "spec-validation.attempt-3.log",
            "spec-validation.usage.attempt-2.json",
            "spec-validation.policy-compaction.attempt-4.json",
            "index.md",
            "summary.md",
            ".tlc-tasks/jobs/1/tlc.log",
            "spec/.notes/scratch.md",
        ):
            self.write(relative)

        self.assertEqual(policy_recovery.workspace_snapshot([self.root], runtime), before)
        self.assertEqual(list(before), ["0/spec/bug-report.md"])

    def test_agent_file_changes_count_as_progress(self) -> None:
        report = self.write("spec/bug-report.md", "draft")
        before = policy_recovery.workspace_snapshot([self.root], [])

        time.sleep(0.01)
        report.write_text("draft with one more finding")

        self.assertNotEqual(policy_recovery.workspace_snapshot([self.root], []), before)

    def test_each_root_is_observed_separately(self) -> None:
        cwd = self.root / ".agent-cwd" / "turn01_A"
        (cwd / "repro").mkdir(parents=True)
        (cwd / "repro" / "test.go").write_text("package repro\n")

        snapshot = policy_recovery.workspace_snapshot([self.root, cwd], [])

        self.assertEqual(list(snapshot), ["1/repro/test.go"])


class TestCompactThenRun(unittest.TestCase):
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.resume = self.root / "turn.resume.json"
        self.resume.write_text(json.dumps({"adapter": "pi", "session_id": "s-1", "cwd": str(self.root)}))
        self.receipt = self.root / "turn.policy-compaction.attempt-2.json"
        self.usage = self.root / "turn.usage.json"
        self.marker = self.root / "agent-ran"

    def compactor(self, receipt: dict[str, object]) -> Path:
        script = self.root / "compact.py"
        script.write_text(
            "import json, sys\n"
            "state, receipt = sys.argv[1], sys.argv[2]\n"
            "assert json.load(open(state))['session_id'] == 's-1'\n"
            f"json.dump({receipt!r}, open(receipt, 'w'))\n"
        )
        return script

    def run_wrapper(self, compactor: Path) -> subprocess.CompletedProcess[str]:
        agent = (
            "import json, pathlib, sys\n"
            f"pathlib.Path({str(self.marker)!r}).write_text('ran')\n"
            f"pathlib.Path({str(self.usage)!r}).write_text(json.dumps("
            "{'agent': 'pi', 'total_cost_usd': 0.5, 'usage': {'total_tokens': 100, 'cached_input_tokens': 10}}))\n"
            "sys.exit(76)\n"
        )
        command = policy_recovery.compact_command(
            [sys.executable, "-c", agent],
            adapter_name="pi",
            resume_state=self.resume,
            receipt=self.receipt,
            claude_alias="",
            usage=self.usage,
            root=self.root,
        )
        command[command.index(f"--compactor={self.root / 'tools/context_control/compact.py'}")] = (
            f"--compactor={compactor}"
        )
        return subprocess.run(
            command,
            capture_output=True,
            text=True,
            env={**os.environ, "SPECULAR_WORK_DIR": str(self.root)},
            check=False,
        )

    def test_installed_compaction_before_setup(self) -> None:
        bundle = self.root / "specular_cli/_runtime"
        script = bundle / "tools/context_control/compact.py"
        script.parent.mkdir(parents=True)
        self.compactor({"status": "completed"}).rename(script)
        with mock.patch.dict(os.environ, SPECULAR_HOME=str(self.root / "empty")):
            command = policy_recovery.compact_command(
                [sys.executable, "-c", "pass"],
                adapter_name="pi",
                resume_state=self.resume,
                receipt=self.receipt,
                claude_alias="",
                usage=self.usage,
                root=bundle,
            )
            result = subprocess.run(command, capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertTrue(policy_recovery.compaction_completed(self.receipt))

    def test_completed_compaction_runs_the_agent_and_adds_its_usage(self) -> None:
        compactor = self.compactor(
            {
                "status": "completed",
                "pi_usage": {"input": 40, "output": 5, "cacheRead": 0, "cost": {"total": 0.25}},
            }
        )

        result = self.run_wrapper(compactor)

        self.assertEqual(result.returncode, POLICY_BLOCKED_RC, result.stderr)
        self.assertTrue(self.marker.is_file())
        self.assertTrue(policy_recovery.compaction_completed(self.receipt))
        self.assertIn("Context compaction completed; continuing the same session.", result.stdout)
        usage = json.loads(self.usage.read_text())
        self.assertEqual(usage["session_id"], "s-1")
        self.assertGreater(usage["observed_usage"]["total_tokens"], 100)

    def test_failed_compaction_never_starts_the_agent(self) -> None:
        compactor = self.compactor({"status": "failed", "error": "summary was filtered"})

        result = self.run_wrapper(compactor)

        self.assertEqual(result.returncode, POLICY_BLOCKED_RC)
        self.assertFalse(self.marker.exists())
        self.assertFalse(policy_recovery.compaction_completed(self.receipt))
        self.assertIn("Context compaction failed; the agent was not started (summary was filtered)", result.stdout)

    def test_a_compactor_that_writes_no_receipt_counts_as_failed(self) -> None:
        compactor = self.root / "silent.py"
        compactor.write_text("raise SystemExit(3)\n")

        result = self.run_wrapper(compactor)

        self.assertEqual(result.returncode, POLICY_BLOCKED_RC)
        self.assertFalse(self.marker.exists())
        self.assertEqual(json.loads(self.receipt.read_text())["status"], "failed")

    def test_incomplete_options_are_rejected(self) -> None:
        self.assertEqual(policy_recovery.main(["compact-then-run", "--agent=pi", "--", "true"]), 2)
        self.assertEqual(policy_recovery.main(["bogus"]), 2)


if __name__ == "__main__":
    unittest.main()
