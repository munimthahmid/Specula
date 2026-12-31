"""Focused tests for target-local resource summary records."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from typing import cast
from unittest import mock

from specular import finding_reports, summary_view
from specular.resource_summary import (
    FINDINGS_SUMMARY_FILENAME,
    INVOCATION_DIRNAME,
    PHASES,
    STATE_FILENAME,
    SUMMARY_FILENAME,
    ResourceInvocationRecorder,
    ResourceSummaryTracker,
    RunDetails,
    _confirmation_finding_statuses,
    findings_fragment_issue,
    invalidate_summary,
)


def _normalized(
    *,
    session: str | None,
    tokens: int,
    cached: int,
    cost: float | None,
    agent: str = "codex",
    complete: bool | None = None,
) -> dict[str, object]:
    payload: dict[str, object] = {
        "agent": agent,
        "session_id": session,
        "total_cost_usd": cost,
        "usage": {
            "total_tokens": tokens,
            "cached_input_tokens": cached,
        },
    }
    if complete is not None:
        payload["usage_complete"] = complete
    return payload


def _claude(*, session: str, tokens: tuple[int, int, int, int], cost: float) -> dict[str, object]:
    input_tokens, cache_write, cached, output = tokens
    return {
        "session_id": session,
        "total_cost_usd": cost,
        "usage": {
            "input_tokens": input_tokens,
            "cache_creation_input_tokens": cache_write,
            "cache_read_input_tokens": cached,
            "output_tokens": output,
        },
        "model_usage": {},
    }


def _confirmed_report(*entries: tuple[str, str]) -> str:
    lines = [
        "| Entry | Finding | Status | Counts as final bug? |",
        "|---|---|---|---|",
    ]
    for index, (finding_id, status) in enumerate(entries, 1):
        lines.append(f"| {index} | {finding_id} | {status} | {'yes' if status == 'REPRODUCED' else 'no'} |")
    return "\n".join([*lines, ""]) + "\n"


class ResourceSummaryCase(unittest.TestCase):
    def setUp(self) -> None:
        self._temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self._temporary.cleanup)
        self.root = Path(self._temporary.name).resolve()
        self.work_dir = self.target_dir("demo")

    def target_dir(self, name: str) -> Path:
        return self.root / name / ".specular-output"

    def tracker(
        self,
        targets: dict[str, Path] | None = None,
        *,
        run_details: RunDetails | dict[str, RunDetails] | None = None,
        validation_limits: tuple[str, ...] = (),
        findings_summary_enabled: bool = True,
    ) -> ResourceSummaryTracker:
        return ResourceSummaryTracker(
            targets or {"demo": self.work_dir},
            output_root=self.root,
            maximum_parallelism="1",
            tlc_memory_limit="8G",
            tlc_worker_limit="4",
            run_details=run_details,
            validation_limits=validation_limits,
            findings_summary_enabled=findings_summary_enabled,
        )

    def recorder(self, phase: str, invocation_id: str) -> ResourceInvocationRecorder:
        return ResourceInvocationRecorder(self.root, phase, invocation_id)

    @staticmethod
    def record_path(work_dir: Path, invocation_id: str) -> Path:
        return work_dir / INVOCATION_DIRNAME / f"{invocation_id}.json"

    @staticmethod
    def write_json(work_dir: Path, relative: str, payload: object) -> Path:
        path = work_dir / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(payload) + "\n")
        return path

    @staticmethod
    def state(work_dir: Path) -> dict[str, object]:
        value = json.loads((work_dir / STATE_FILENAME).read_text())
        assert isinstance(value, dict)
        return value

    @staticmethod
    def phase_state(state: dict[str, object], phase: str) -> dict[str, object]:
        phases = state["phases"]
        assert isinstance(phases, dict)
        value = phases[phase]
        assert isinstance(value, dict)
        return value

    @staticmethod
    def summary(work_dir: Path) -> str:
        return (work_dir / SUMMARY_FILENAME).read_text()


class TestPolicyRecoverySummary(ResourceSummaryCase):
    def test_policy_recovery_events_accumulate_into_the_summary(self) -> None:
        tracker = self.tracker()
        tracker.initialize(resume=False)
        for invocation_id, events in (
            ("4" * 32, ["interruption"] * 9 + ["compaction"] * 2 + ["fresh_conversation"]),
            ("5" * 32, ["interruption", "fresh_conversation"]),
        ):
            recorder = self.recorder("phase3", invocation_id)
            recorder.start_target("demo", self.work_dir)
            for event in events:
                recorder.note_policy(self.work_dir, event)
            recorder.finish_target("demo")
            tracker.capture_invocation("phase3", ["demo"], invocation_id)

        state = self.state(self.work_dir)
        self.assertEqual(state["policy_recovery"], {"interruption": 10, "compaction": 2, "fresh_conversation": 2})
        self.assertIn(
            "- Provider policy recovery: 10 interruption(s); 2 compaction(s); 2 fresh conversation(s)",
            self.summary(self.work_dir),
        )

    def test_runs_without_policy_recovery_keep_their_record_and_summary_shape(self) -> None:
        tracker = self.tracker()
        tracker.initialize(resume=False)
        invocation_id = "6" * 32
        recorder = self.recorder("phase3", invocation_id)
        recorder.start_target("demo", self.work_dir)
        recorder.finish_target("demo")
        tracker.capture_invocation("phase3", ["demo"], invocation_id)

        record = json.loads(self.record_path(self.work_dir, invocation_id).read_text())
        self.assertNotIn("policy_recovery", record)
        self.assertNotIn("policy_recovery", self.state(self.work_dir))
        self.assertNotIn("Provider policy recovery", self.summary(self.work_dir))

    def test_policy_events_for_unknown_or_finished_targets_are_ignored(self) -> None:
        recorder = self.recorder("phase3", "7" * 32)
        recorder.note_policy(self.work_dir, "interruption")
        recorder.start_target("demo", self.work_dir)
        recorder.finish_target("demo")
        recorder.note_policy(self.work_dir, "interruption")

        record = json.loads(self.record_path(self.work_dir, "7" * 32).read_text())
        self.assertNotIn("policy_recovery", record)
        with self.assertRaisesRegex(ValueError, "unknown policy recovery event"):
            recorder.note_policy(self.work_dir, "bogus")

    def test_malformed_policy_counts_invalidate_the_record(self) -> None:
        tracker = self.tracker()
        tracker.initialize(resume=False)
        invocation_id = "8" * 32
        recorder = self.recorder("phase3", invocation_id)
        recorder.start_target("demo", self.work_dir)
        recorder.finish_target("demo")
        path = self.record_path(self.work_dir, invocation_id)
        record = json.loads(path.read_text())
        record["policy_recovery"] = {"interruption": -1}
        path.write_text(json.dumps(record))

        tracker.capture_invocation("phase3", ["demo"], invocation_id)

        self.assertTrue(self.phase_state(self.state(self.work_dir), "phase3")["usage_incomplete"])


class TestTargetLocalAccounting(ResourceSummaryCase):
    def test_serial_targets_receive_only_their_own_runtime(self) -> None:
        first_dir = self.target_dir("first")
        second_dir = self.target_dir("second")
        tracker = self.tracker({"first": first_dir, "second": second_dir})
        tracker.initialize(resume=False)
        invocation_id = "1" * 32
        recorder = self.recorder("phase1", invocation_id)

        with mock.patch(
            "specular.resource_summary.time.monotonic",
            side_effect=[0.0, 10.0, 10.0, 30.0],
        ):
            recorder.start_target("first", first_dir)
            recorder.finish_target("first")
            recorder.start_target("second", second_dir)
            recorder.finish_target("second")

        tracker.capture_invocation("phase1", ["first", "second"], invocation_id)

        first = self.phase_state(self.state(first_dir), "phase1")
        second = self.phase_state(self.state(second_dir), "phase1")
        self.assertEqual(first["runtime_seconds"], 10.0)
        self.assertEqual(second["runtime_seconds"], 20.0)
        self.assertFalse(first["runtime_incomplete"])
        self.assertFalse(second["runtime_incomplete"])

    def test_interrupted_parallel_target_does_not_degrade_completed_sibling(self) -> None:
        first_dir = self.target_dir("first")
        second_dir = self.target_dir("second")
        tracker = self.tracker({"first": first_dir, "second": second_dir})
        tracker.initialize(resume=False)
        invocation_id = "2" * 32
        recorder = self.recorder("phase2_5", invocation_id)

        with mock.patch(
            "specular.resource_summary.time.monotonic",
            side_effect=[0.0, 0.0, 5.0],
        ):
            recorder.start_target("first", first_dir)
            recorder.start_target("second", second_dir)
            recorder.finish_target("first")

        tracker.capture_invocation("phase2_5", ["first", "second"], invocation_id)

        first = self.phase_state(self.state(first_dir), "phase2_5")
        second = self.phase_state(self.state(second_dir), "phase2_5")
        self.assertEqual(first["runtime_seconds"], 5.0)
        self.assertTrue(first["tokens_observed"])
        self.assertTrue(first["cost_observed"])
        self.assertFalse(first["runtime_incomplete"])
        self.assertFalse(first["usage_incomplete"])
        self.assertFalse(second["runtime_observed"])
        self.assertTrue(second["runtime_incomplete"])
        self.assertTrue(second["usage_incomplete"])

    def test_retry_runtime_is_cumulative_but_backoff_is_not_counted(self) -> None:
        tracker = self.tracker()
        tracker.initialize(resume=False)
        invocation_id = "3" * 32
        recorder = self.recorder("phase3", invocation_id)
        with mock.patch(
            "specular.resource_summary.time.monotonic",
            side_effect=[0.0, 3.0, 100.0, 104.0],
        ):
            recorder.start_target("demo", self.work_dir)
            recorder.pause_target("demo")
            recorder.start_target("demo", self.work_dir)
            recorder.finish_target("demo")
        tracker.capture_invocation("phase3", ["demo"], invocation_id)

        phase = self.phase_state(self.state(self.work_dir), "phase3")
        self.assertEqual(phase["runtime_seconds"], 7.0)
        self.assertTrue(phase["tokens_observed"])
        self.assertTrue(phase["cost_observed"])

    def test_zero_agent_invocation_is_known_zero(self) -> None:
        tracker = self.tracker()
        tracker.initialize(resume=False)
        invocation_id = "5" * 32
        recorder = self.recorder("phase4a", invocation_id)
        with mock.patch("specular.resource_summary.time.monotonic", side_effect=[0.0, 1.0]):
            recorder.start_target("demo", self.work_dir)
            recorder.finish_target("demo")

        tracker.capture_invocation("phase4a", ["demo"], invocation_id)

        phase = self.phase_state(self.state(self.work_dir), "phase4a")
        self.assertEqual(phase["total_tokens"], 0)
        self.assertEqual(phase["cost_usd"], 0.0)
        self.assertTrue(phase["tokens_observed"])
        self.assertTrue(phase["cost_observed"])
        self.assertFalse(phase["usage_incomplete"])

    def test_unstarted_reused_target_has_no_record_and_keeps_completed_state(self) -> None:
        active_dir = self.target_dir("active")
        reused_dir = self.target_dir("reused")
        targets = {"active": active_dir, "reused": reused_dir}
        tracker = self.tracker(targets)
        tracker.initialize(resume=False)
        tracker.complete_run()
        reused_before = self.state(reused_dir)

        invocation_id = "6" * 32
        recorder = self.recorder("phase1", invocation_id)
        self.assertFalse((active_dir / INVOCATION_DIRNAME).exists())
        self.assertFalse((reused_dir / INVOCATION_DIRNAME).exists())
        with mock.patch("specular.resource_summary.time.monotonic", return_value=0.0):
            recorder.start_target("active", active_dir)

        resumed = self.tracker(targets)
        resumed.initialize(resume=True)

        self.assertTrue(self.record_path(active_dir, invocation_id).is_file())
        self.assertFalse((reused_dir / INVOCATION_DIRNAME).exists())
        self.assertEqual(self.state(reused_dir), reused_before)

    def test_missing_record_is_a_no_op(self) -> None:
        tracker = self.tracker()
        tracker.initialize(resume=False)
        tracker.complete_run()
        before = self.state(self.work_dir)

        tracker.capture_invocation("phase1", ["demo"], "7" * 32)

        self.assertEqual(self.state(self.work_dir), before)


class TestRecoveryAndSnapshots(ResourceSummaryCase):
    def test_resume_recovers_completed_local_record_once(self) -> None:
        tracker = self.tracker()
        tracker.initialize(resume=False)
        invocation_id = "8" * 32
        recorder = self.recorder("phase1", invocation_id)
        with mock.patch("specular.resource_summary.time.monotonic", side_effect=[0.0, 9.0]):
            recorder.start_target("demo", self.work_dir)
            recorder.finish_target("demo")

        resumed = self.tracker()
        resumed.initialize(resume=True)
        first_state = self.state(self.work_dir)
        self.assertEqual(self.phase_state(first_state, "phase1")["runtime_seconds"], 9.0)

        resumed_again = self.tracker()
        resumed_again.initialize(resume=True)
        second_state = self.state(self.work_dir)
        self.assertEqual(self.phase_state(second_state, "phase1")["runtime_seconds"], 9.0)

    def test_active_record_degrades_only_its_owner_on_resume(self) -> None:
        active_dir = self.target_dir("active")
        stable_dir = self.target_dir("stable")
        targets = {"active": active_dir, "stable": stable_dir}
        tracker = self.tracker(targets)
        tracker.initialize(resume=False)
        tracker.complete_run()
        stable_before = self.state(stable_dir)
        invocation_id = "9" * 32
        recorder = self.recorder("phase4b", invocation_id)
        with mock.patch("specular.resource_summary.time.monotonic", return_value=0.0):
            recorder.start_target("active", active_dir)

        resumed = self.tracker(targets)
        resumed.initialize(resume=True)

        active = self.state(active_dir)
        active_phase = self.phase_state(active, "phase4b")
        self.assertTrue(active["history_incomplete"])
        self.assertFalse(active["run_complete"])
        self.assertTrue(active_phase["runtime_incomplete"])
        self.assertTrue(active_phase["usage_incomplete"])
        self.assertEqual(self.state(stable_dir), stable_before)

    def test_corrupt_record_degrades_only_its_owner_on_resume(self) -> None:
        corrupt_dir = self.target_dir("corrupt")
        stable_dir = self.target_dir("stable")
        targets = {"corrupt": corrupt_dir, "stable": stable_dir}
        tracker = self.tracker(targets)
        tracker.initialize(resume=False)
        tracker.complete_run()
        stable_before = self.state(stable_dir)
        path = self.record_path(corrupt_dir, "a" * 32)
        path.parent.mkdir(parents=True)
        path.write_text("{not-json\n")

        resumed = self.tracker(targets)
        resumed.initialize(resume=True)

        corrupt = self.state(corrupt_dir)
        self.assertTrue(corrupt["history_incomplete"])
        self.assertFalse(corrupt["run_complete"])
        self.assertEqual(self.state(stable_dir), stable_before)

    def test_completed_record_uses_immutable_usage_snapshot(self) -> None:
        tracker = self.tracker()
        tracker.initialize(resume=False)
        sidecar = self.work_dir / "agent.usage.json"
        invocation_id = "b" * 32
        recorder = self.recorder("phase1", invocation_id)
        with mock.patch("specular.resource_summary.time.monotonic", side_effect=[0.0, 2.0]):
            recorder.start_target("demo", self.work_dir)
            recorder.note_agent(self.work_dir, sidecar)
            self.write_json(
                self.work_dir,
                "agent.usage.json",
                _normalized(session="snapshot", tokens=100, cached=80, cost=1.0),
            )
            recorder.finish_target("demo")
        sidecar.write_text(json.dumps(_normalized(session="snapshot", tokens=999, cached=900, cost=9.0)) + "\n")

        tracker.capture_invocation("phase1", ["demo"], invocation_id)

        phase = self.phase_state(self.state(self.work_dir), "phase1")
        self.assertEqual(phase["total_tokens"], 100)
        self.assertEqual(phase["cached_input_tokens"], 80)
        self.assertEqual(phase["cost_usd"], 1.0)
        record = json.loads(self.record_path(self.work_dir, invocation_id).read_text())
        self.assertEqual(record["usage"][0]["total_tokens"], 100)

    def test_missing_sidecar_keeps_runtime_but_marks_usage_incomplete(self) -> None:
        tracker = self.tracker()
        tracker.initialize(resume=False)
        invocation_id = "c" * 32
        recorder = self.recorder("phase1", invocation_id)
        missing = self.work_dir / "agent.usage.json"
        with mock.patch("specular.resource_summary.time.monotonic", side_effect=[0.0, 2.0]):
            recorder.start_target("demo", self.work_dir)
            recorder.note_agent(self.work_dir, missing)
            recorder.finish_target("demo")

        tracker.capture_invocation("phase1", ["demo"], invocation_id)

        phase = self.phase_state(self.state(self.work_dir), "phase1")
        self.assertEqual(phase["runtime_seconds"], 2.0)
        self.assertTrue(phase["runtime_observed"])
        self.assertFalse(phase["tokens_observed"])
        self.assertFalse(phase["cost_observed"])
        self.assertTrue(phase["usage_incomplete"])

    def test_stale_sidecar_is_not_reused_when_the_next_agent_writes_nothing(self) -> None:
        tracker = self.tracker()
        tracker.initialize(resume=False)
        sidecar = self.work_dir / "agent.usage.json"

        first_id = "bc" * 16
        first = self.recorder("phase1", first_id)
        with mock.patch("specular.resource_summary.time.monotonic", side_effect=[0.0, 1.0]):
            first.start_target("demo", self.work_dir)
            first.note_agent(self.work_dir, sidecar)
            self.write_json(
                self.work_dir,
                "agent.usage.json",
                _normalized(session=None, tokens=100, cached=80, cost=1.0, agent="pi"),
            )
            first.finish_target("demo")
        tracker.capture_invocation("phase1", ["demo"], first_id)

        second_id = "bd" * 16
        second = self.recorder("phase1", second_id)
        with mock.patch("specular.resource_summary.time.monotonic", side_effect=[2.0, 3.0]):
            second.start_target("demo", self.work_dir)
            second.note_agent(self.work_dir, sidecar)
            self.assertFalse(sidecar.exists())
            second.finish_target("demo")
        tracker.capture_invocation("phase1", ["demo"], second_id)

        phase = self.phase_state(self.state(self.work_dir), "phase1")
        self.assertEqual(phase["total_tokens"], 100)
        self.assertEqual(phase["cost_usd"], 1.0)
        self.assertTrue(phase["usage_incomplete"])

    def test_failed_stale_sidecar_cleanup_is_incomplete_and_ignored(self) -> None:
        tracker = self.tracker()
        tracker.initialize(resume=False)
        sidecar = self.write_json(
            self.work_dir,
            "agent.usage.json",
            _normalized(session=None, tokens=999, cached=900, cost=9.0, agent="pi"),
        )
        invocation_id = "be" * 16
        recorder = self.recorder("phase1", invocation_id)
        with mock.patch("specular.resource_summary.time.monotonic", side_effect=[0.0, 1.0]):
            recorder.start_target("demo", self.work_dir)
            with (
                mock.patch.object(Path, "unlink", autospec=True, side_effect=PermissionError("denied")),
                self.assertRaisesRegex(OSError, "cannot clear stale resource usage"),
            ):
                recorder.note_agent(self.work_dir, sidecar)
            recorder.finish_target("demo")
        tracker.capture_invocation("phase1", ["demo"], invocation_id)

        phase = self.phase_state(self.state(self.work_dir), "phase1")
        self.assertFalse(phase["tokens_observed"])
        self.assertFalse(phase["cost_observed"])
        self.assertTrue(phase["usage_incomplete"])

    def test_rejected_usage_path_cannot_be_reported_as_known_zero(self) -> None:
        tracker = self.tracker()
        tracker.initialize(resume=False)
        invocation_id = "cd" * 16
        recorder = self.recorder("phase1", invocation_id)
        with mock.patch("specular.resource_summary.time.monotonic", side_effect=[0.0, 2.0]):
            recorder.start_target("demo", self.work_dir)
            with self.assertRaises(ValueError):
                recorder.note_agent(self.work_dir, self.work_dir / "unexpected.usage.json")
            recorder.finish_target("demo")

        tracker.capture_invocation("phase1", ["demo"], invocation_id)

        phase = self.phase_state(self.state(self.work_dir), "phase1")
        self.assertFalse(phase["tokens_observed"])
        self.assertFalse(phase["cost_observed"])
        self.assertTrue(phase["usage_incomplete"])

    def test_partial_snapshot_keeps_available_values_and_marks_incomplete(self) -> None:
        tracker = self.tracker()
        tracker.initialize(resume=False)
        sidecar = self.work_dir / "agent.usage.json"
        invocation_id = "d" * 32
        recorder = self.recorder("phase1", invocation_id)
        with mock.patch("specular.resource_summary.time.monotonic", side_effect=[0.0, 1.0]):
            recorder.start_target("demo", self.work_dir)
            recorder.note_agent(self.work_dir, sidecar)
            self.write_json(
                self.work_dir,
                "agent.usage.json",
                _normalized(
                    session="partial",
                    tokens=420,
                    cached=200,
                    cost=1.5,
                    agent="pi",
                    complete=False,
                ),
            )
            recorder.finish_target("demo")

        tracker.capture_invocation("phase1", ["demo"], invocation_id)

        phase = self.phase_state(self.state(self.work_dir), "phase1")
        self.assertEqual(phase["total_tokens"], 420)
        self.assertEqual(phase["cost_usd"], 1.5)
        self.assertTrue(phase["usage_incomplete"])
        self.assertIn("420 total (200 cached)", self.summary(self.work_dir))

    def test_resume_does_not_guess_usage_from_orphaned_sidecar(self) -> None:
        self.write_json(
            self.work_dir,
            "agent.usage.json",
            _normalized(session="orphaned", tokens=999, cached=900, cost=9.0),
        )

        tracker = self.tracker()
        tracker.initialize(resume=True)

        state = self.state(self.work_dir)
        phase = self.phase_state(state, "phase1")
        self.assertTrue(state["history_incomplete"])
        self.assertFalse(phase["tokens_observed"])
        self.assertFalse(phase["cost_observed"])


class TestUsageParsingAndRendering(ResourceSummaryCase):
    def test_normalized_usage_and_wall_time_are_rendered(self) -> None:
        tracker = self.tracker()
        tracker.initialize(resume=False)
        sidecar = self.work_dir / "agent.usage.json"
        payload = _normalized(
            session="session-1",
            tokens=61_000_000,
            cached=58_900_000,
            cost=47.55,
        )
        invocation_id = "e" * 32
        recorder = self.recorder("phase1", invocation_id)
        with mock.patch("specular.resource_summary.time.monotonic", side_effect=[0.0, 12_480.0]):
            recorder.start_target("demo", self.work_dir)
            recorder.note_agent(self.work_dir, sidecar)
            self.write_json(self.work_dir, "agent.usage.json", payload)
            recorder.finish_target("demo")

        tracker.capture_invocation("phase1", ["demo"], invocation_id)

        self.assertIn(
            "| Phase 1 | 3h 28m | 61.0M total (58.9M cached) | $47.55 |",
            self.summary(self.work_dir),
        )

    def test_claude_model_usage_is_preferred_over_parent_usage(self) -> None:
        tracker = self.tracker()
        tracker.initialize(resume=False)
        sidecar = self.work_dir / "agent.usage.json"
        payload = {
            "session_id": "claude-session",
            "total_cost_usd": 3.5,
            "usage": {
                "input_tokens": 1,
                "cache_creation_input_tokens": 2,
                "cache_read_input_tokens": 3,
                "output_tokens": 4,
            },
            "model_usage": {
                "large": {
                    "inputTokens": 10,
                    "cacheCreationInputTokens": 20,
                    "cacheReadInputTokens": 30,
                    "outputTokens": 40,
                },
                "small": {
                    "inputTokens": 1,
                    "cacheCreationInputTokens": 2,
                    "cacheReadInputTokens": 3,
                    "outputTokens": 4,
                },
            },
        }
        invocation_id = "f" * 32
        recorder = self.recorder("phase1", invocation_id)
        with mock.patch("specular.resource_summary.time.monotonic", side_effect=[0.0, 1.0]):
            recorder.start_target("demo", self.work_dir)
            recorder.note_agent(self.work_dir, sidecar)
            self.write_json(self.work_dir, "agent.usage.json", payload)
            recorder.finish_target("demo")

        tracker.capture_invocation("phase1", ["demo"], invocation_id)

        phase = self.phase_state(self.state(self.work_dir), "phase1")
        self.assertEqual(phase["total_tokens"], 110)
        self.assertEqual(phase["cached_input_tokens"], 33)
        self.assertEqual(phase["cost_usd"], 3.5)

    def test_claude_native_usage_is_the_fallback(self) -> None:
        tracker = self.tracker()
        tracker.initialize(resume=False)
        sidecar = self.work_dir / "agent.usage.json"
        payload = {
            "session_id": "claude-session",
            "total_cost_usd": 0.5,
            "usage": {
                "input_tokens": 10,
                "cache_creation_input_tokens": 20,
                "cache_read_input_tokens": 30,
                "output_tokens": 40,
            },
            "model_usage": {},
        }
        invocation_id = "0" * 32
        recorder = self.recorder("phase1", invocation_id)
        with mock.patch("specular.resource_summary.time.monotonic", side_effect=[0.0, 1.0]):
            recorder.start_target("demo", self.work_dir)
            recorder.note_agent(self.work_dir, sidecar)
            self.write_json(self.work_dir, "agent.usage.json", payload)
            recorder.finish_target("demo")

        tracker.capture_invocation("phase1", ["demo"], invocation_id)

        phase = self.phase_state(self.state(self.work_dir), "phase1")
        self.assertEqual(phase["total_tokens"], 100)
        self.assertEqual(phase["cached_input_tokens"], 30)
        self.assertEqual(phase["cost_usd"], 0.5)

    def test_codex_cumulative_session_adds_only_the_delta(self) -> None:
        tracker = self.tracker()
        tracker.initialize(resume=False)
        sidecar = self.work_dir / "agent.usage.json"
        first_id = "1a" * 16
        first = self.recorder("phase1", first_id)
        with mock.patch("specular.resource_summary.time.monotonic", side_effect=[0.0, 1.0]):
            first.start_target("demo", self.work_dir)
            first.note_agent(self.work_dir, sidecar)
            self.write_json(
                self.work_dir,
                "agent.usage.json",
                _normalized(session="same-session", tokens=100, cached=80, cost=1.0),
            )
            first.finish_target("demo")
        tracker.capture_invocation("phase1", ["demo"], first_id)

        second_id = "2b" * 16
        second = self.recorder("phase1", second_id)
        with mock.patch("specular.resource_summary.time.monotonic", side_effect=[2.0, 3.0]):
            second.start_target("demo", self.work_dir)
            second.note_agent(self.work_dir, sidecar)
            self.write_json(
                self.work_dir,
                "agent.usage.json",
                _normalized(session="same-session", tokens=150, cached=120, cost=1.5),
            )
            second.finish_target("demo")
        tracker.capture_invocation("phase1", ["demo"], second_id)

        phase = self.phase_state(self.state(self.work_dir), "phase1")
        self.assertEqual(phase["total_tokens"], 150)
        self.assertEqual(phase["cached_input_tokens"], 120)
        self.assertEqual(phase["cost_usd"], 1.5)

    def test_codex_resume_keeps_tokens_when_price_changes_or_becomes_unknown(self) -> None:
        tracker = self.tracker()
        tracker.initialize(resume=False)
        for i, cost in enumerate((1.0, 3.0, None), 1):
            invocation = f"{i:032x}"
            recorder = self.recorder("phase1", invocation)
            recorder.start_target("demo", self.work_dir)
            recorder.note_agent(self.work_dir, self.work_dir / "agent.usage.json")
            payload = _normalized(session="same", tokens=100 * i, cached=20 * i, cost=cost)
            payload["pricing_version"] = f"rates-{i}"
            self.write_json(self.work_dir, "agent.usage.json", payload)
            recorder.finish_target("demo")
            tracker.capture_invocation("phase1", ["demo"], invocation)
            if i > 1:
                summary = self.summary(self.work_dir)
                self.assertIn(f"{100 * i} total ({20 * i} cached) | N/A", summary)
                self.assertNotIn("$3.00", summary)

    def test_claude_retry_adds_archived_invocation_usage(self) -> None:
        tracker = self.tracker()
        tracker.initialize(resume=False)
        sidecar = self.work_dir / "agent.usage.json"
        archived = self.work_dir / "agent.usage.attempt-1.json"
        invocation_id = "2c" * 16
        recorder = self.recorder("phase1", invocation_id)
        with mock.patch("specular.resource_summary.time.monotonic", side_effect=[0.0, 1.0]):
            recorder.start_target("demo", self.work_dir)
            recorder.note_agent(self.work_dir, sidecar, attempt=1)
            self.write_json(
                self.work_dir,
                "agent.usage.json",
                _claude(session="claude-retry", tokens=(400, 100, 200, 40), cost=0.001784),
            )
            sidecar.replace(archived)
            recorder.note_agent(
                self.work_dir,
                sidecar,
                attempt=2,
                archived_usage_path=archived,
            )
            self.write_json(
                self.work_dir,
                "agent.usage.json",
                _claude(session="claude-retry", tokens=(100, 50, 70, 30), cost=0.001430),
            )
            recorder.finish_target("demo")
        tracker.capture_invocation("phase1", ["demo"], invocation_id)

        phase = self.phase_state(self.state(self.work_dir), "phase1")
        self.assertEqual(phase["total_tokens"], 990)
        self.assertEqual(phase["cached_input_tokens"], 270)
        self.assertAlmostEqual(cast(float, phase["cost_usd"]), 0.003214)
        self.assertFalse(phase["usage_incomplete"])
        record = json.loads(self.record_path(self.work_dir, invocation_id).read_text())
        self.assertEqual(
            [entry["path"] for entry in record["usage"]],
            ["agent.usage.attempt-1.json", "agent.usage.json"],
        )

    def test_codex_retry_uses_delta_across_archived_snapshot(self) -> None:
        tracker = self.tracker()
        tracker.initialize(resume=False)
        sidecar = self.work_dir / "agent.usage.json"
        archived = self.work_dir / "agent.usage.attempt-1.json"
        invocation_id = "2d" * 16
        recorder = self.recorder("phase1", invocation_id)
        with mock.patch("specular.resource_summary.time.monotonic", side_effect=[0.0, 1.0]):
            recorder.start_target("demo", self.work_dir)
            recorder.note_agent(self.work_dir, sidecar, attempt=1)
            self.write_json(
                self.work_dir,
                "agent.usage.json",
                _normalized(session="codex-retry", tokens=740, cached=200, cost=0.001784),
            )
            sidecar.replace(archived)
            recorder.note_agent(
                self.work_dir,
                sidecar,
                attempt=2,
                archived_usage_path=archived,
            )
            self.write_json(
                self.work_dir,
                "agent.usage.json",
                _normalized(session="codex-retry", tokens=990, cached=270, cost=0.003214),
            )
            recorder.finish_target("demo")
        tracker.capture_invocation("phase1", ["demo"], invocation_id)

        phase = self.phase_state(self.state(self.work_dir), "phase1")
        self.assertEqual(phase["total_tokens"], 990)
        self.assertEqual(phase["cached_input_tokens"], 270)
        self.assertAlmostEqual(cast(float, phase["cost_usd"]), 0.003214)
        self.assertFalse(phase["usage_incomplete"])

    def test_copilot_retry_uses_delta_across_archived_snapshot(self) -> None:
        tracker = self.tracker()
        tracker.initialize(resume=False)
        sidecar = self.work_dir / "agent.usage.json"
        archived = self.work_dir / "agent.usage.attempt-1.json"
        invocation_id = "3d" * 16
        recorder = self.recorder("phase1", invocation_id)
        with mock.patch("specular.resource_summary.time.monotonic", side_effect=[0.0, 1.0]):
            recorder.start_target("demo", self.work_dir)
            recorder.note_agent(self.work_dir, sidecar, attempt=1)
            self.write_json(
                self.work_dir,
                "agent.usage.json",
                _normalized(
                    session="copilot-retry",
                    tokens=740,
                    cached=200,
                    cost=0.001784,
                    agent="copilot-cli",
                ),
            )
            sidecar.replace(archived)
            recorder.note_agent(
                self.work_dir,
                sidecar,
                attempt=2,
                archived_usage_path=archived,
            )
            self.write_json(
                self.work_dir,
                "agent.usage.json",
                _normalized(
                    session="copilot-retry",
                    tokens=990,
                    cached=270,
                    cost=0.003214,
                    agent="copilot-cli",
                ),
            )
            recorder.finish_target("demo")
        tracker.capture_invocation("phase1", ["demo"], invocation_id)

        phase = self.phase_state(self.state(self.work_dir), "phase1")
        self.assertEqual(phase["total_tokens"], 990)
        self.assertEqual(phase["cached_input_tokens"], 270)
        self.assertAlmostEqual(cast(float, phase["cost_usd"]), 0.003214)
        self.assertFalse(phase["usage_incomplete"])

    def test_unknown_retry_keeps_latest_snapshot_and_marks_incomplete(self) -> None:
        tracker = self.tracker()
        tracker.initialize(resume=False)
        sidecar = self.work_dir / "agent.usage.json"
        archived = self.work_dir / "agent.usage.attempt-1.json"
        invocation_id = "31" * 16
        recorder = self.recorder("phase1", invocation_id)
        with mock.patch("specular.resource_summary.time.monotonic", side_effect=[0.0, 1.0]):
            recorder.start_target("demo", self.work_dir)
            recorder.note_agent(self.work_dir, sidecar, attempt=1)
            self.write_json(
                self.work_dir,
                "agent.usage.json",
                _normalized(
                    session="pi-retry",
                    tokens=740,
                    cached=200,
                    cost=0.001784,
                    agent="pi",
                ),
            )
            sidecar.replace(archived)
            recorder.note_agent(
                self.work_dir,
                sidecar,
                attempt=2,
                archived_usage_path=archived,
            )
            self.write_json(
                self.work_dir,
                "agent.usage.json",
                _normalized(
                    session="pi-retry",
                    tokens=250,
                    cached=70,
                    cost=0.001430,
                    agent="pi",
                ),
            )
            recorder.finish_target("demo")
        tracker.capture_invocation("phase1", ["demo"], invocation_id)

        phase = self.phase_state(self.state(self.work_dir), "phase1")
        self.assertEqual(phase["total_tokens"], 250)
        self.assertEqual(phase["cached_input_tokens"], 70)
        self.assertAlmostEqual(cast(float, phase["cost_usd"]), 0.001430)
        self.assertTrue(phase["tokens_observed"])
        self.assertTrue(phase["cost_observed"])
        self.assertTrue(phase["usage_incomplete"])
        record = json.loads(self.record_path(self.work_dir, invocation_id).read_text())
        self.assertFalse(record["usage_complete"])
        self.assertEqual(
            [entry["path"] for entry in record["usage"]],
            ["agent.usage.attempt-1.json", "agent.usage.json"],
        )

    def test_opencode_retry_and_manual_continuation_add_up_each_attempt(self) -> None:
        # Each OpenCode usage file holds that launch's own usage, so attempts add up.
        first_usage = _normalized(session="opencode", tokens=740, cached=200, cost=0.001784, agent="opencode")
        second_usage = _normalized(session="opencode", tokens=250, cached=70, cost=0.001430, agent="opencode")
        for name, first_id, second_id in (("retried", "36" * 16, "36" * 16), ("continued", "34" * 16, "35" * 16)):
            with self.subTest(name):
                work_dir = self.target_dir(name)
                tracker = self.tracker({name: work_dir})
                tracker.initialize(resume=False)
                sidecar = work_dir / "agent.usage.json"
                archived = work_dir / "agent.usage.attempt-1.json"
                recorder = self.recorder("phase1", first_id)
                with mock.patch("specular.resource_summary.time.monotonic", side_effect=[0.0, 1.0, 2.0, 3.0]):
                    recorder.start_target(name, work_dir)
                    recorder.note_agent(work_dir, sidecar, attempt=1)
                    self.write_json(work_dir, "agent.usage.json", first_usage)
                    if second_id != first_id:
                        # A later pipeline invocation continues the attempt sequence.
                        recorder.finish_target(name)
                        tracker.capture_invocation("phase1", [name], first_id)
                        recorder = self.recorder("phase1", second_id)
                        recorder.start_target(name, work_dir)
                    sidecar.replace(archived)
                    recorder.note_agent(work_dir, sidecar, attempt=2, archived_usage_path=archived)
                    self.write_json(work_dir, "agent.usage.json", second_usage)
                    recorder.finish_target(name)
                tracker.capture_invocation("phase1", [name], second_id)

                phase = self.phase_state(self.state(work_dir), "phase1")
                self.assertEqual(phase["total_tokens"], 990)
                self.assertEqual(phase["cached_input_tokens"], 270)
                self.assertAlmostEqual(cast(float, phase["cost_usd"]), 0.003214)
                self.assertFalse(phase["usage_incomplete"])
                record = json.loads(self.record_path(work_dir, second_id).read_text())
                self.assertTrue(record["usage_complete"])
                self.assertEqual(
                    record.get("continued_usage", []), ["agent.usage.json"] if second_id != first_id else []
                )

    def test_manual_resume_does_not_recount_prior_claude_archive(self) -> None:
        tracker = self.tracker()
        tracker.initialize(resume=False)
        sidecar = self.work_dir / "agent.usage.json"
        archived = self.work_dir / "agent.usage.attempt-1.json"

        first_id = "2e" * 16
        first = self.recorder("phase1", first_id)
        with mock.patch("specular.resource_summary.time.monotonic", side_effect=[0.0, 1.0]):
            first.start_target("demo", self.work_dir)
            first.note_agent(self.work_dir, sidecar, attempt=1)
            self.write_json(
                self.work_dir,
                "agent.usage.json",
                _claude(session="claude-resume", tokens=(400, 100, 200, 40), cost=0.001784),
            )
            first.finish_target("demo")
        tracker.capture_invocation("phase1", ["demo"], first_id)
        sidecar.replace(archived)

        second_id = "2f" * 16
        second = self.recorder("phase1", second_id)
        with mock.patch("specular.resource_summary.time.monotonic", side_effect=[2.0, 3.0]):
            second.start_target("demo", self.work_dir)
            second.note_agent(
                self.work_dir,
                sidecar,
                attempt=2,
                archived_usage_path=archived,
            )
            self.write_json(
                self.work_dir,
                "agent.usage.json",
                _claude(session="claude-resume", tokens=(100, 50, 70, 30), cost=0.001430),
            )
            second.finish_target("demo")
        tracker.capture_invocation("phase1", ["demo"], second_id)

        phase = self.phase_state(self.state(self.work_dir), "phase1")
        self.assertEqual(phase["total_tokens"], 990)
        self.assertAlmostEqual(cast(float, phase["cost_usd"]), 0.003214)
        second_record = json.loads(self.record_path(self.work_dir, second_id).read_text())
        self.assertEqual([entry["path"] for entry in second_record["usage"]], ["agent.usage.json"])

    def test_unknown_manual_continuation_is_not_double_counted(self) -> None:
        tracker = self.tracker()
        tracker.initialize(resume=False)
        sidecar = self.work_dir / "agent.usage.json"
        archived = self.work_dir / "agent.usage.attempt-1.json"

        first_id = "32" * 16
        first = self.recorder("phase1", first_id)
        with mock.patch("specular.resource_summary.time.monotonic", side_effect=[0.0, 1.0]):
            first.start_target("demo", self.work_dir)
            first.note_agent(self.work_dir, sidecar)
            self.write_json(
                self.work_dir,
                "agent.usage.json",
                _normalized(
                    session="pi-manual",
                    tokens=740,
                    cached=200,
                    cost=0.001784,
                    agent="pi",
                ),
            )
            first.finish_target("demo")
        tracker.capture_invocation("phase1", ["demo"], first_id)
        sidecar.replace(archived)

        second_id = "33" * 16
        second = self.recorder("phase1", second_id)
        with mock.patch("specular.resource_summary.time.monotonic", side_effect=[2.0, 3.0]):
            second.start_target("demo", self.work_dir)
            second.note_agent(
                self.work_dir,
                sidecar,
                attempt=2,
                archived_usage_path=archived,
            )
            self.write_json(
                self.work_dir,
                "agent.usage.json",
                _normalized(
                    session="pi-manual",
                    tokens=990,
                    cached=270,
                    cost=0.003214,
                    agent="pi",
                ),
            )
            second.finish_target("demo")
        tracker.capture_invocation("phase1", ["demo"], second_id)

        phase = self.phase_state(self.state(self.work_dir), "phase1")
        self.assertEqual(phase["total_tokens"], 740)
        self.assertEqual(phase["cached_input_tokens"], 200)
        self.assertAlmostEqual(cast(float, phase["cost_usd"]), 0.001784)
        self.assertTrue(phase["usage_incomplete"])
        second_record = json.loads(self.record_path(self.work_dir, second_id).read_text())
        self.assertFalse(second_record["usage_complete"])
        self.assertEqual(second_record["continued_usage"], ["agent.usage.json"])

    def test_missing_retry_archive_keeps_final_usage_but_marks_incomplete(self) -> None:
        tracker = self.tracker()
        tracker.initialize(resume=False)
        sidecar = self.work_dir / "agent.usage.json"
        invocation_id = "30" * 16
        recorder = self.recorder("phase1", invocation_id)
        with mock.patch("specular.resource_summary.time.monotonic", side_effect=[0.0, 1.0]):
            recorder.start_target("demo", self.work_dir)
            recorder.note_agent(self.work_dir, sidecar, attempt=1)
            recorder.note_agent(self.work_dir, sidecar, attempt=2)
            self.write_json(
                self.work_dir,
                "agent.usage.json",
                _claude(session="claude-missing", tokens=(100, 50, 70, 30), cost=0.001430),
            )
            recorder.finish_target("demo")
        tracker.capture_invocation("phase1", ["demo"], invocation_id)

        phase = self.phase_state(self.state(self.work_dir), "phase1")
        self.assertEqual(phase["total_tokens"], 250)
        self.assertAlmostEqual(cast(float, phase["cost_usd"]), 0.001430)
        self.assertTrue(phase["usage_incomplete"])
        record = json.loads(self.record_path(self.work_dir, invocation_id).read_text())
        self.assertFalse(record["usage_complete"])
        self.assertEqual([entry["path"] for entry in record["usage"]], ["agent.usage.json"])

    def test_forgotten_invocation_is_not_a_missing_archive_for_the_next_one(self) -> None:
        tracker = self.tracker()
        tracker.initialize(resume=False)
        sidecar = self.work_dir / "agent.usage.json"
        archived = self.work_dir / "agent.usage.attempt-1.json"
        invocation_id = "34" * 16
        recorder = self.recorder("phase1", invocation_id)
        with mock.patch("specular.resource_summary.time.monotonic", side_effect=[0.0, 1.0]):
            recorder.start_target("demo", self.work_dir)
            recorder.note_agent(self.work_dir, sidecar, attempt=1)
            self.write_json(
                self.work_dir,
                "agent.usage.json",
                _claude(session="claude-first", tokens=(400, 100, 200, 40), cost=0.001784),
            )
            sidecar.replace(archived)
            # Attempt 2 stops before its agent starts: no usage, nothing to archive.
            recorder.note_agent(self.work_dir, sidecar, attempt=2, archived_usage_path=archived)
            recorder.forget_agent(self.work_dir, sidecar)
            recorder.note_agent(self.work_dir, sidecar, attempt=3)
            self.write_json(
                self.work_dir,
                "agent.usage.json",
                _claude(session="claude-fresh", tokens=(100, 50, 70, 30), cost=0.001430),
            )
            recorder.finish_target("demo")
        tracker.capture_invocation("phase1", ["demo"], invocation_id)

        phase = self.phase_state(self.state(self.work_dir), "phase1")
        self.assertEqual(phase["total_tokens"], 990)
        self.assertAlmostEqual(cast(float, phase["cost_usd"]), 0.003214)
        self.assertFalse(phase["usage_incomplete"])
        record = json.loads(self.record_path(self.work_dir, invocation_id).read_text())
        self.assertTrue(record["usage_complete"])
        self.assertNotIn("continued_usage", record)
        self.assertEqual(
            [entry["path"] for entry in record["usage"]],
            ["agent.usage.attempt-1.json", "agent.usage.json"],
        )

    def test_forgotten_last_invocation_leaves_no_missing_usage(self) -> None:
        tracker = self.tracker()
        tracker.initialize(resume=False)
        sidecar = self.work_dir / "agent.usage.json"
        archived = self.work_dir / "agent.usage.attempt-1.json"
        invocation_id = "35" * 16
        recorder = self.recorder("phase1", invocation_id)
        with mock.patch("specular.resource_summary.time.monotonic", side_effect=[0.0, 1.0]):
            recorder.start_target("demo", self.work_dir)
            recorder.note_agent(self.work_dir, sidecar, attempt=1)
            self.write_json(
                self.work_dir,
                "agent.usage.json",
                _claude(session="claude-only", tokens=(400, 100, 200, 40), cost=0.001784),
            )
            sidecar.replace(archived)
            recorder.note_agent(self.work_dir, sidecar, attempt=2, archived_usage_path=archived)
            recorder.forget_agent(self.work_dir, sidecar)
            recorder.finish_target("demo")
        tracker.capture_invocation("phase1", ["demo"], invocation_id)

        phase = self.phase_state(self.state(self.work_dir), "phase1")
        self.assertEqual(phase["total_tokens"], 740)
        self.assertFalse(phase["usage_incomplete"])
        record = json.loads(self.record_path(self.work_dir, invocation_id).read_text())
        self.assertTrue(record["usage_complete"])
        self.assertEqual([entry["path"] for entry in record["usage"]], ["agent.usage.attempt-1.json"])

    def test_missing_cost_preserves_tokens_without_claiming_a_price(self) -> None:
        tracker = self.tracker()
        tracker.initialize(resume=False)
        sidecar = self.work_dir / "agent.usage.json"
        invocation_id = "3c" * 16
        recorder = self.recorder("phase1", invocation_id)
        with mock.patch("specular.resource_summary.time.monotonic", side_effect=[0.0, 1.0]):
            recorder.start_target("demo", self.work_dir)
            recorder.note_agent(self.work_dir, sidecar)
            self.write_json(
                self.work_dir,
                "agent.usage.json",
                _normalized(session="no-cost", tokens=420, cached=200, cost=None),
            )
            recorder.finish_target("demo")
        tracker.capture_invocation("phase1", ["demo"], invocation_id)

        self.assertIn(
            "| Phase 1 | 1s | 420 total (200 cached) | N/A |",
            self.summary(self.work_dir),
        )

    def test_unavailable_usage_is_a_dash_instead_of_zero_tokens(self) -> None:
        tracker = self.tracker()
        tracker.initialize(resume=False)
        sidecar = self.work_dir / "agent.usage.json"
        invocation_id = "4c" * 16
        recorder = self.recorder("phase1", invocation_id)
        with mock.patch("specular.resource_summary.time.monotonic", side_effect=[0.0, 1.0]):
            recorder.start_target("demo", self.work_dir)
            recorder.note_agent(self.work_dir, sidecar)
            self.write_json(
                self.work_dir,
                "agent.usage.json",
                {
                    "agent": "copilot-cli",
                    "session_id": "missing",
                    "total_cost_usd": None,
                    "usage": {},
                    "usage_complete": False,
                    "usage_warning": "telemetry unavailable",
                },
            )
            recorder.finish_target("demo")
        tracker.capture_invocation("phase1", ["demo"], invocation_id)

        phase = self.phase_state(self.state(self.work_dir), "phase1")
        self.assertFalse(phase["tokens_observed"])
        self.assertTrue(phase["usage_incomplete"])
        self.assertIn("| Phase 1 | 1s | - | - |", self.summary(self.work_dir))

    def test_complete_run_has_an_unqualified_total_when_all_phases_are_known(self) -> None:
        tracker = self.tracker()
        tracker.initialize(resume=False)
        for index, definition in enumerate(PHASES, 1):
            invocation_id = f"{index:x}" * 32
            recorder = self.recorder(definition.key, invocation_id)
            with mock.patch("specular.resource_summary.time.monotonic", side_effect=[0.0, 10.0]):
                recorder.start_target("demo", self.work_dir)
                recorder.finish_target("demo")
            tracker.capture_invocation(definition.key, ["demo"], invocation_id)
        tracker.complete_run()

        text = self.summary(self.work_dir)
        self.assertIn("| **Total** | 1m 0s | 0 total (0 cached) | $0.00 |", text)
        self.assertNotIn("Total (incomplete)", text)

    def test_initialize_renders_small_summary_and_configuration(self) -> None:
        tracker = self.tracker()
        tracker.initialize(resume=False)

        text = self.summary(self.work_dir)
        self.assertIn("# demo — run incomplete", text)
        self.assertIn("- Run status: **Incomplete**", text)
        self.assertIn("## Findings\n\nThe findings summary is unavailable", text)
        self.assertIn("## Validation limits", text)
        self.assertIn("| Target | demo |", text)
        self.assertIn("| Original source commit | - |", text)
        self.assertIn("| Current attempt source commit | - |", text)
        self.assertIn("| Agent / model | - / - |", text)
        self.assertIn("| Reasoning effort | - |", text)
        self.assertIn("- Confirmation report: -", text)
        self.assertNotIn("Severity report", text)
        self.assertIn("| Phase | Runtime | Tokens | Estimated cost |", text)
        for label in ("Phase 1", "Phase 2", "Phase 2.5", "Phase 3", "Phase 4a", "Phase 4b"):
            self.assertIn(f"| {label} | - | - | - |", text)
        self.assertIn("| **Total (incomplete)** | - | - | - |", text)
        self.assertIn("- Configured maximum parallelism: 1", text)
        self.assertIn("- Configured TLC limits: 8G memory; 4 workers", text)

    def test_target_limits_found_during_the_run_join_the_run_coverage(self) -> None:
        other = self.target_dir("other")
        tracker = self.tracker({"demo": self.work_dir, "other": other}, validation_limits=("Run-wide limit.",))
        tracker.initialize(resume=False)
        tracker.add_validation_limits("demo", ["No traces were collected.", "No traces were collected.", " "])
        tracker.add_validation_limits("demo", ["Run-wide limit."])
        tracker.add_validation_limits("missing", ["ignored"])
        tracker.complete_run()
        self.assertIn(
            "## What Specular checked\n\n- Run-wide limit.\n- No traces were collected.\n", self.summary(self.work_dir)
        )
        self.assertNotIn("No traces were collected.", self.summary(other))
        self.assertEqual(
            self.state(self.work_dir)["validation_limits"], ["Run-wide limit.", "No traces were collected."]
        )

    def test_complete_summary_preserves_final_findings_and_orders_sections(self) -> None:
        fragment = (
            "The run reproduced one issue and found one mitigated issue.\n\n"
            "## Findings\n\n"
            "- **F-1 — Delayed update** — Status: `REPRODUCED`. "
            "Impact: A delayed update can replace current state.\n\n"
            "## Validation limits\n\n"
            "- The reproduction used a public API with controlled timing.\n"
        )
        self.work_dir.mkdir(parents=True)
        (self.work_dir / FINDINGS_SUMMARY_FILENAME).write_text(fragment)
        (self.work_dir / "confirmed-bugs.md").write_text(_confirmed_report(("F-1", "REPRODUCED")))
        (self.work_dir / "bug-severity.md").write_text("severity\n")
        tracker = self.tracker(
            run_details=RunDetails(
                original_source_commit="abc123",
                attempt_source_commit="def456",
                agent="codex",
                model="gpt-5.6-sol",
                reasoning_effort="high",
            ),
            validation_limits=("The validation review was skipped.",),
        )
        tracker.initialize(resume=False)
        tracker.complete_run()

        text = self.summary(self.work_dir)
        self.assertIn("- Run status: **Complete**", text)
        # Missing prior-report metadata cannot establish novelty.
        self.assertIn(
            "# demo — 1 confirmed bug\n\n**1 with unknown prior-report status**\n\nThe run reproduced one issue and found one mitigated issue.",
            text,
        )
        self.assertIn("| ID | Severity | Finding | Reproduction |", text)
        self.assertIn("| [Bug 1](confirmed-bugs.md#entry-1) | — | Delayed update | Reproduced |", text)
        self.assertNotIn("A delayed update can replace current state.", text)
        self.assertIn("## Validation limits\n\n- The reproduction used a public API with controlled timing.", text)
        self.assertIn("\n## What Specular checked\n\n", text)
        self.assertIn("- The validation review was skipped.", text)
        self.assertNotIn("candidate finding", text)
        self.assertIn("| Target | demo |", text)
        self.assertIn("| Original source commit | abc123 |", text)
        self.assertIn("| Current attempt source commit | def456 |", text)
        self.assertIn("| Agent / model | codex / gpt-5.6-sol |", text)
        self.assertIn("| Reasoning effort | high |", text)
        self.assertIn("- [Confirmation report](confirmed-bugs.md)", text)
        self.assertNotIn("bug-severity.md", text)
        headings = [
            "# demo — 1 confirmed bug",
            "## Bugs with unknown prior-report status",
            "## Validation limits",
            "## What Specular checked",
            "## Reports",
            "## Run details",
            "## Resource usage",
        ]
        positions = [text.index(heading) for heading in headings]
        self.assertEqual(positions, sorted(positions))

    def test_incomplete_run_never_displays_existing_findings_fragment(self) -> None:
        marker = "STALE FINDING MUST NOT BE SHOWN"
        self.work_dir.mkdir(parents=True)
        (self.work_dir / FINDINGS_SUMMARY_FILENAME).write_text(f"## Findings\n\n{marker}\n")
        tracker = self.tracker()

        tracker.initialize(resume=False)

        text = self.summary(self.work_dir)
        self.assertNotIn(marker, text)
        self.assertIn("The findings summary is unavailable", text)

    def test_fresh_context_hides_findings_from_a_previously_complete_run(self) -> None:
        marker = "FINDING FROM THE PREVIOUS COMPLETED RUN"
        self.work_dir.mkdir(parents=True)
        (self.work_dir / FINDINGS_SUMMARY_FILENAME).write_text(
            f"{marker}.\n\n## Findings\n\n- Other dispositions: 0.\n\n## Validation limits\n\nNone.\n"
        )
        (self.work_dir / "confirmed-bugs.md").write_text(_confirmed_report())
        first = self.tracker()
        first.initialize(resume=False)
        first.complete_run()
        self.assertIn(marker, self.summary(self.work_dir))

        restarted = self.tracker()
        restarted.initialize(resume=True, restart_names=("demo",))

        text = self.summary(self.work_dir)
        self.assertIn("- Run status: **Incomplete**", text)
        self.assertNotIn(marker, text)
        self.assertIn("The findings summary is unavailable", text)

    def test_fresh_context_only_restarts_selected_target(self) -> None:
        targets = {
            "alpha": self.target_dir("alpha"),
            "beta": self.target_dir("beta"),
        }
        for name, work_dir in targets.items():
            work_dir.mkdir(parents=True)
            (work_dir / FINDINGS_SUMMARY_FILENAME).write_text(
                f"{name.upper()} FINDING.\n\n## Findings\n\n- Other dispositions: 0.\n\n## Validation limits\n\nNone.\n"
            )
            (work_dir / "confirmed-bugs.md").write_text(_confirmed_report())
        first = self.tracker(targets)
        first.initialize(resume=False)
        first.complete_run()

        beta_before = (targets["beta"] / SUMMARY_FILENAME).read_bytes()
        restarted = self.tracker({"alpha": targets["alpha"]})
        restarted.initialize(resume=True, restart_names=("alpha",))
        restarted.refresh()

        alpha = self.summary(targets["alpha"])
        beta = self.summary(targets["beta"])
        self.assertIn("- Run status: **Incomplete**", alpha)
        self.assertNotIn("ALPHA FINDING", alpha)
        self.assertIn("- Run status: **Complete**", beta)
        self.assertIn("BETA FINDING", beta)
        self.assertEqual((targets["beta"] / SUMMARY_FILENAME).read_bytes(), beta_before)

    def test_completing_selected_target_does_not_promote_incomplete_sibling(self) -> None:
        targets = {
            "alpha": self.target_dir("alpha"),
            "beta": self.target_dir("beta"),
        }
        first = self.tracker(targets)
        first.initialize(resume=False)
        first.complete_run(("alpha",))
        self.assertIn("- Run status: **Incomplete**", self.summary(targets["beta"]))

        beta_before = (targets["beta"] / SUMMARY_FILENAME).read_bytes()
        resumed = self.tracker({"alpha": targets["alpha"]})
        resumed.initialize(resume=True, restart_names=("alpha",))
        resumed.complete_run(("alpha",))
        resumed.refresh()

        self.assertIn("- Run status: **Complete**", self.summary(targets["alpha"]))
        self.assertIn("- Run status: **Incomplete**", self.summary(targets["beta"]))
        self.assertEqual((targets["beta"] / SUMMARY_FILENAME).read_bytes(), beta_before)

    def test_disabled_findings_summary_stays_hidden_after_success(self) -> None:
        marker = "STALE FINDING FROM AN EARLIER RUN"
        self.work_dir.mkdir(parents=True)
        (self.work_dir / FINDINGS_SUMMARY_FILENAME).write_text(f"## Findings\n\n{marker}\n")
        tracker = self.tracker(findings_summary_enabled=False)
        tracker.initialize(resume=False)

        tracker.complete_run()

        text = self.summary(self.work_dir)
        self.assertIn("- Run status: **Complete**", text)
        self.assertNotIn(marker, text)
        self.assertIn("The findings summary is unavailable", text)

    def test_whitespace_only_findings_fragment_is_unavailable(self) -> None:
        self.work_dir.mkdir(parents=True)
        (self.work_dir / FINDINGS_SUMMARY_FILENAME).write_text(" \n\t\n")
        tracker = self.tracker()
        tracker.initialize(resume=False)

        tracker.complete_run()

        self.assertIn("The findings summary is unavailable", self.summary(self.work_dir))

    def test_fragment_display_contract_is_enforced_before_rendering(self) -> None:
        invalid_bodies = (
            "- [Detailed evidence](confirmed-bugs.md)",
            "- [Detailed evidence][report]\n\n[report]: confirmed-bugs.md",
            '- <a href="confirmed-bugs.md">Detailed evidence</a>',
            "- <confirmed-bugs.md>",
            "- Evidence: https://example.invalid/report",
        )
        self.work_dir.mkdir(parents=True)
        for body in invalid_bodies:
            with self.subTest(body=body):
                (self.work_dir / FINDINGS_SUMMARY_FILENAME).write_text(
                    f"One issue was reproduced.\n\n## Findings\n\n{body}\n\n## Validation limits\n\nNone recorded.\n"
                )
                tracker = self.tracker()
                tracker.initialize(resume=False)
                tracker.complete_run()

                text = self.summary(self.work_dir)
                self.assertNotIn(body, text)
                self.assertIn("The findings summary is unavailable", text)

    def test_fragment_wording_does_not_hide_an_otherwise_valid_summary(self) -> None:
        body = "The severity field stayed unchanged while the Level 3 cache recovered."
        self.work_dir.mkdir(parents=True)
        (self.work_dir / FINDINGS_SUMMARY_FILENAME).write_text(
            f"{body}\n\n## Findings\n\n- Other dispositions: 0.\n\n## Validation limits\n\nNone recorded.\n"
        )
        (self.work_dir / "confirmed-bugs.md").write_text(_confirmed_report())
        tracker = self.tracker()
        tracker.initialize(resume=False)
        tracker.complete_run()

        text = self.summary(self.work_dir)
        self.assertIn(body, text)
        self.assertNotIn("The findings summary is unavailable", text)

    def test_fixed_finding_does_not_hide_an_unresolved_finding(self) -> None:
        report = _confirmed_report(("MC-1", "FIXED"), ("CR-3", "REPRODUCED"))
        self.assertEqual(_confirmation_finding_statuses(report), {"CR-3": "REPRODUCED"})
        self.assertEqual(
            _confirmation_finding_statuses(report, impact_only=False),
            {"MC-1": "FIXED", "CR-3": "REPRODUCED"},
        )
        fragment = (
            "One issue remains; one prior issue was fixed.\n\n"
            "## Findings\n\n"
            "- **CR-3 — Remaining issue** — Status: `REPRODUCED`. Impact: State is inconsistent.\n"
            "- Other dispositions: 1.\n\n"
            "## Validation limits\n\nFixture evidence only.\n"
        )
        self.work_dir.mkdir(parents=True)
        (self.work_dir / "confirmed-bugs.md").write_text(report)
        (self.work_dir / FINDINGS_SUMMARY_FILENAME).write_text(fragment)
        tracker = self.tracker()
        tracker.initialize(resume=False)
        tracker.complete_run()

        summary = self.summary(self.work_dir)
        self.assertIn("# demo — 1 confirmed bug", summary)
        self.assertIn("One issue remains; one prior issue was fixed.", summary)
        self.assertIn("| [Bug 1](confirmed-bugs.md#entry-2) | — | Remaining issue | Reproduced |", summary)
        self.assertNotIn("The findings summary is unavailable", summary)
        self.assertNotIn("MC-1", summary)

    def test_fragment_checks_only_stable_ids_and_canonical_statuses(self) -> None:
        fragment = (
            "The natural-language count is intentionally not checked; the severity field and Level 3 cache are domain terms.\n\n"
            "## Findings\n\n"
            "- **CR-2 [title punctuation changed]** — Status: `MASKED`. Any impact wording.\n"
            "- **MC-1: another title** — Status: `REPRODUCED`. Evidence wording may vary.\n\n"
            "## Validation limits\n\nAnything supported by the report.\n"
        )
        self.work_dir.mkdir(parents=True)
        (self.work_dir / FINDINGS_SUMMARY_FILENAME).write_text(fragment)
        (self.work_dir / "confirmed-bugs.md").write_text(_confirmed_report(("MC-1", "REPRODUCED"), ("CR-2", "MASKED")))
        tracker = self.tracker()
        tracker.initialize(resume=False)
        tracker.complete_run()

        text = self.summary(self.work_dir)
        self.assertIn("the severity field and Level 3 cache are domain terms.", text)
        # The title is whatever the agent wrote after the ID, punctuation included.
        self.assertIn("| [Bug 1](confirmed-bugs.md#entry-1) | — | another title | Reproduced |", text)
        self.assertIn(
            "| [Finding 1](confirmed-bugs.md#entry-2) | Masked | — | \\[title punctuation changed\\] | ",
            text,
        )
        self.assertIn("- Anything supported by the report.", text)

    def test_fragment_identity_or_status_conflicts_are_hidden(self) -> None:
        cases = {
            "missing": (
                _confirmed_report(("MC-1", "REPRODUCED")),
                "- Other dispositions: 0.",
            ),
            "extra": (
                _confirmed_report(),
                "- **MC-1 — extra** — Status: `REPRODUCED`.",
            ),
            "duplicate": (
                _confirmed_report(("MC-1", "REPRODUCED")),
                "- **MC-1 — one** — Status: `REPRODUCED`.\n- **MC-1 — two** — Status: `REPRODUCED`.",
            ),
            "status": (
                _confirmed_report(("MC-1", "REPRODUCED")),
                "- **MC-1 — wrong** — Status: `MASKED`.",
            ),
            "report": ("not a generated confirmation report\n", "- Other dispositions: 0."),
            "fabricated-without-status": (
                _confirmed_report(("MC-1", "REPRODUCED")),
                "- **MC-1 — real** — Status: `REPRODUCED`.\n- **CR-99 — fabricated** — Impact: fabricated.",
            ),
            "status-in-title": (
                _confirmed_report(("MC-1", "REPRODUCED")),
                "- **MC-1 Status: REPRODUCED — title** — Status: `MASKED`.",
            ),
            "status-after-evidence": (
                _confirmed_report(("MC-1", "REPRODUCED")),
                "- **MC-1 — title** — status: MASKED. **Evidence** Status: REPRODUCED.",
            ),
            "missing-title-close": (
                _confirmed_report(("MC-1", "REPRODUCED")),
                "- **MC-1 — title\n  **Evidence** Status: REPRODUCED.",
            ),
            "plain-extra": (
                _confirmed_report(),
                "- CR-99 — fabricated — Status: MASKED.",
            ),
            "star-extra": (
                _confirmed_report(("MC-1", "REPRODUCED")),
                "* **CR-99 — fabricated** — Status: `MASKED`.\n- **MC-1 — real** — Status: `REPRODUCED`.",
            ),
            "indented-extra": (
                _confirmed_report(("MC-1", "REPRODUCED")),
                "  + **CR-99 — fabricated** — Status: `MASKED`.\n- **MC-1 — real** — Status: `REPRODUCED`.",
            ),
        }
        self.work_dir.mkdir(parents=True)
        for label, (confirmed, findings) in cases.items():
            with self.subTest(label=label):
                (self.work_dir / "confirmed-bugs.md").write_text(confirmed)
                (self.work_dir / FINDINGS_SUMMARY_FILENAME).write_text(
                    f"Conclusion.\n\n## Findings\n\n{findings}\n\n## Validation limits\n\nNone.\n"
                )
                tracker = self.tracker()
                tracker.initialize(resume=False)
                tracker.complete_run()

                text = self.summary(self.work_dir)
                self.assertIn("The findings summary is unavailable", text)
                self.assertNotIn(findings, text)

    def test_summary_combines_severity_records_and_fragment_for_each_bug(self) -> None:
        self.work_dir.mkdir(parents=True)
        (self.work_dir / "confirmed-bugs.md").write_text(
            _confirmed_report(("MC-1", "REPRODUCED"), ("CR-2", "REPRODUCED"), ("CR-3", "FALSE POSITIVE"))
            + "\n## Entry 1: Stale vote survives restart\n\n- **Finding ID**: MC-1\n- **Source**: MC\n"
            "- **Novelty**: KNOWN (cite: https://github.com/acme/raft/issues/48; fix-status: unfixed)\n"
            "\n## Entry 2: Snapshot skips commit\n\n- **Finding ID**: CR-2\n- **Source**: Code Review\n"
            "- **Novelty**: NEW\n"
            "\n## Entry 3: Heartbeat looks late\n\n- **Finding ID**: CR-3\n- **Source**: Code Review\n"
        )
        (self.work_dir / "bug-severity.md").write_text(
            "## Per-entry classification\n\n"
            "| Entry | Finding | Status | Severity | Reasoning |\n"
            "|---|---|---|---|---|\n"
            "| 1 | MC-1 | REPRODUCED | Medium | r |\n"
            "| 2 | CR-2 | REPRODUCED | Critical | r |\n"
            "| 3 | CR-3 | FALSE POSITIVE | — | r |\n"
        )
        record = self.work_dir / "confirmation" / "MC-1"
        record.mkdir(parents=True)
        (self.work_dir / "repro").mkdir()
        (self.work_dir / "repro/test_bugMC-1_vote.sh").write_text("run")
        (record / "issue.json").write_text(
            json.dumps(
                {
                    "id": "MC-1",
                    "title": "A restarted follower votes twice",
                    "source": "model-checking",
                    "trigger": "The follower restarts before its vote reaches disk.",
                    "consequence": "Two leaders.",
                    "sites": ["src/raft/node.go:handleVote"],
                    "evidence": ["repro/test_bugMC-1_vote.sh", "repro/MC-1.log", "confirmation/MC-1/notes.md"],
                }
            )
        )
        (self.work_dir / FINDINGS_SUMMARY_FILENAME).write_text(
            "Two bugs remain.\n\n## Findings\n\n"
            "- **MC-1 — A node can vote twice in one term** — Status: `REPRODUCED`. "
            "Caveat: needed controlled timing.\n"
            "- **CR-2 — Commits can be lost** — Status: `REPRODUCED`.\n\n"
            "## Validation limits\n\n- Single machine only.\n"
        )
        tracker = self.tracker()
        tracker.initialize(resume=False)
        tracker.complete_run()

        text = self.summary(self.work_dir)
        self.assertIn(
            "# demo — 2 confirmed bugs\n\n**1 newly identified · 1 reported upstream but unfixed**\n\n"
            "1 Critical · 1 Medium\n\nTwo bugs remain.\n\n## Newly identified bugs\n\n"
            "| ID | Severity | Finding | Reproduction |\n"
            "|---|---|---|---|\n"
            "| [Bug 2](confirmed-bugs.md#entry-2-snapshot-skips-commit) | Critical | Commits can be lost | Reproduced |\n\n"
            "## Previously reported, unfixed bugs\n\n"
            "| ID | Severity | Finding | Reproduction | Prior report |\n"
            "|---|---|---|---|---|\n"
            "| [Bug 1](confirmed-bugs.md#entry-1-stale-vote-survives-restart) | Medium | A node can vote twice in one term "
            "| [Reproduced](<repro/test_bugMC-1_vote.sh>) "
            "| [#48](<https://github.com/acme/raft/issues/48>) · Unfixed |\n",
            text,
        )
        self.assertNotIn("MC-1.log", text)
        self.assertNotIn("Two leaders", text)
        self.assertIn(
            "## Other results\n\n- Ruled out:\n"
            "  - [Finding 1](confirmed-bugs.md#entry-3-heartbeat-looks-late) — Heartbeat looks late\n",
            text,
        )
        self.assertIn("## Validation limits\n\n- Single machine only.", text)
        self.assertNotIn("candidate findings reviewed", text)

    def test_dropped_findings_are_separate_and_titles_preserve_qualifiers(self) -> None:
        self.work_dir.mkdir(parents=True)
        long_title = "A restarted follower votes twice " + "because the vote record is written late " * 4
        (self.work_dir / "confirmed-bugs.md").write_text(
            _confirmed_report(("MC-1", "REPRODUCED"), ("CR-2", "DROPPED"), ("CR-3", "FALSE POSITIVE"))
            + f"\n## Entry 1: {long_title}\n\n## Entry 2: Known race\n\n## Entry 3: Not a race\n"
        )
        record = self.work_dir / "confirmation" / "MC-1"
        record.mkdir(parents=True)
        (record / "issue.json").write_text(
            json.dumps({"id": "MC-1", "sites": [f"src/raft/node{n}.go:handle" for n in range(5)]})
        )
        # Even with an older classifier, preserve the complete trigger conditions.
        (self.work_dir / FINDINGS_SUMMARY_FILENAME).write_text(
            f"One bug.\n\n## Findings\n\n- **MC-1 — {long_title}** — Status: `REPRODUCED`. Impact: Two leaders.\n"
            "- Other dispositions: 2.\n\n## Validation limits\n\nNone.\n"
        )
        tracker = self.tracker()
        tracker.initialize(resume=False)
        tracker.complete_run()

        text = self.summary(self.work_dir)
        self.assertIn("One bug.\n\n## Bugs with unknown prior-report status", text)
        self.assertIn(
            "## Other results\n\n"
            "- Already reported upstream, so not re-tested — [Finding 1](confirmed-bugs.md#entry-2-known-race)\n"
            "- Ruled out:\n  - [Finding 2](confirmed-bugs.md#entry-3-not-a-race) — Not a race\n",
            text,
        )
        row = next(line for line in text.splitlines() if line.startswith("| [Bug 1]"))
        title = row.split(" | ")[2]
        self.assertEqual(title, long_title.strip())
        self.assertNotIn("## Validation limits", text)

    def test_stage_skip_lines_are_dropped_for_stages_that_recorded_work(self) -> None:
        tracker = self.tracker(
            validation_limits=("Source analysis was skipped.", "Candidate confirmation was skipped.", "Other limit.")
        )
        tracker.initialize(resume=False)
        invocation_id = "5d" * 16
        recorder = self.recorder("phase1", invocation_id)
        with mock.patch("specular.resource_summary.time.monotonic", side_effect=[0.0, 5.0]):
            recorder.start_target("demo", self.work_dir)
            recorder.finish_target("demo")
        tracker.capture_invocation("phase1", ["demo"], invocation_id)
        tracker.complete_run()

        text = self.summary(self.work_dir)
        self.assertIn("- Stages that ran: code analysis.", text)
        self.assertNotIn("Source analysis was skipped.", text)
        self.assertIn("- Candidate confirmation was skipped.", text)
        self.assertIn("- Other limit.", text)

    def test_fragment_accepts_wrapped_structured_status(self) -> None:
        fragment = (
            "One issue was reproduced.\n\n"
            "## Findings\n\n"
            "- **MC-1 — wrapped title** —\n"
            "  Status: `REPRODUCED`. Impact wording remains unchecked.\n\n"
            "## Validation limits\n\nNone recorded.\n"
        )
        self.work_dir.mkdir(parents=True)
        (self.work_dir / FINDINGS_SUMMARY_FILENAME).write_text(fragment)
        (self.work_dir / "confirmed-bugs.md").write_text(_confirmed_report(("MC-1", "REPRODUCED")))
        tracker = self.tracker()
        tracker.initialize(resume=False)
        tracker.complete_run()

        self.assertIn(
            "| [Bug 1](confirmed-bugs.md#entry-1) | — | wrapped title | Reproduced |", self.summary(self.work_dir)
        )

    def test_fragment_with_empty_section_is_hidden(self) -> None:
        self.work_dir.mkdir(parents=True)
        (self.work_dir / "confirmed-bugs.md").write_text(_confirmed_report())
        tracker = self.tracker()
        for fragment in (
            "Conclusion.\n\n## Findings\n\n## Validation limits\n\nNone.\n",
            "Conclusion.\n\n## Findings\n\n- Other dispositions: 0.\n\n## Validation limits\n",
        ):
            with self.subTest(fragment=fragment):
                (self.work_dir / FINDINGS_SUMMARY_FILENAME).write_text(fragment)
                tracker.initialize(resume=False)
                tracker.complete_run()
                self.assertIn("The findings summary is unavailable", self.summary(self.work_dir))

    def test_fresh_context_pins_original_and_current_attempt_commits(self) -> None:
        first = self.tracker(
            run_details=RunDetails(
                original_source_commit="commit-a",
                attempt_source_commit="commit-a",
            )
        )
        first.initialize(resume=False)
        first.complete_run()

        fresh = self.tracker(
            run_details=RunDetails(
                original_source_commit="commit-a",
                attempt_source_commit="commit-b",
            )
        )
        fresh.initialize(resume=True, restart_names=("demo",))
        fresh_text = self.summary(self.work_dir)
        self.assertIn("| Original source commit | commit-a |", fresh_text)
        self.assertIn("| Current attempt source commit | commit-b |", fresh_text)

        resumed = self.tracker(
            run_details=RunDetails(
                original_source_commit="commit-a",
                attempt_source_commit="commit-c",
            )
        )
        resumed.initialize(resume=True)
        resumed_text = self.summary(self.work_dir)
        self.assertIn("| Original source commit | commit-a |", resumed_text)
        self.assertIn("| Current attempt source commit | commit-b |", resumed_text)

    def test_fresh_context_does_not_invent_an_unknown_original_commit(self) -> None:
        legacy = self.tracker()
        legacy.initialize(resume=False)
        legacy.complete_run()

        fresh = self.tracker(run_details=RunDetails(attempt_source_commit="current-head"))
        fresh.initialize(resume=True, restart_names=("demo",))

        text = self.summary(self.work_dir)
        self.assertIn("| Original source commit | - |", text)
        self.assertIn("| Current attempt source commit | current-head |", text)

    def test_historical_output_without_state_does_not_invent_original_commit(self) -> None:
        self.work_dir.mkdir(parents=True)
        (self.work_dir / "agent.usage.json").write_text("{}\n")
        resumed = self.tracker(run_details=RunDetails(attempt_source_commit="current-head"))

        resumed.initialize(resume=True)

        text = self.summary(self.work_dir)
        self.assertIn("| Original source commit | - |", text)
        self.assertIn("| Current attempt source commit | current-head |", text)

    def test_source_provenance_is_target_local(self) -> None:
        targets = {
            "alpha": self.target_dir("alpha"),
            "beta": self.target_dir("beta"),
        }
        tracker = self.tracker(
            targets,
            run_details={
                "alpha": RunDetails(attempt_source_commit="alpha-head"),
                "beta": RunDetails(attempt_source_commit="beta-head"),
            },
        )

        tracker.initialize(resume=False)

        alpha = self.summary(targets["alpha"])
        beta = self.summary(targets["beta"])
        self.assertIn("| Original source commit | alpha-head |", alpha)
        self.assertIn("| Current attempt source commit | alpha-head |", alpha)
        self.assertIn("| Original source commit | beta-head |", beta)
        self.assertIn("| Current attempt source commit | beta-head |", beta)


class TestIncrementalUsage(ResourceSummaryCase):
    def record(
        self,
        phase: str,
        invocation_id: str,
        relative: str,
        *,
        seconds: float,
        tokens: int,
        cost: float,
        session: str | None = None,
    ) -> None:
        recorder = self.recorder(phase, invocation_id)
        with mock.patch("specular.resource_summary.time.monotonic", side_effect=[0.0, seconds]):
            recorder.start_target("demo", self.work_dir)
            recorder.note_agent(self.work_dir, self.work_dir / relative)
            self.write_json(
                self.work_dir, relative, _normalized(session=session, tokens=tokens, cached=tokens // 2, cost=cost)
            )
            recorder.finish_target("demo")

    def test_every_kind_of_confirmation_turn_is_counted(self) -> None:
        tracker = self.tracker()
        tracker.initialize(resume=False)
        (self.work_dir / "confirmation" / "MC-1").mkdir(parents=True)
        for number, role in enumerate(("A", "B", "A-repair", "A-issue", "A-verdict", "B-verdict"), start=1):
            invocation_id = f"{number}" * 32
            usage = f"confirmation/MC-1/turn01_{role}.usage.json"
            self.record("phase4a", invocation_id, usage, seconds=2.0, tokens=400, cost=0.04)
            tracker.capture_invocation("phase4a", ["demo"], invocation_id)

        phase = self.phase_state(self.state(self.work_dir), "phase4a")
        self.assertEqual(phase["total_tokens"], 2400)
        self.assertFalse(phase["usage_incomplete"])

    def test_issue_proposal_turn_continues_the_running_total_of_its_worker_session(self) -> None:
        # Codex reports the whole native session, and the turn that corrects
        # an issue proposal resumes the session of the worker turn before it.
        tracker = self.tracker()
        tracker.initialize(resume=False)
        (self.work_dir / "confirmation" / "MC-1").mkdir(parents=True)
        turns = (("A", 1000, 1.0), ("A-verdict", 1050, 1.05), ("A-issue", 1100, 1.1))
        for number, (role, tokens, cost) in enumerate(turns, start=1):
            invocation_id = f"{number}" * 32
            usage = f"confirmation/MC-1/turn01_{role}.usage.json"
            self.record("phase4a", invocation_id, usage, seconds=2.0, tokens=tokens, cost=cost, session="worker")
            tracker.capture_invocation("phase4a", ["demo"], invocation_id)

        phase = self.phase_state(self.state(self.work_dir), "phase4a")
        self.assertEqual(phase["total_tokens"], 1100)
        self.assertAlmostEqual(cast(float, phase["cost_usd"]), 1.1)
        self.assertFalse(phase["usage_incomplete"])

    def test_groups_of_findings_are_counted_and_a_correction_continues_its_session(self) -> None:
        tracker = self.tracker()
        tracker.initialize(resume=False)
        turns = (("1/settle", "one", 1000, 1.0), ("1/settle-fix", "one", 1100, 1.1), ("2/settle", "two", 500, 0.5))
        for number, (turn, session, tokens, cost) in enumerate(turns, start=1):
            invocation_id = f"{number}" * 32
            usage = f"confirmation/.groups/{turn}.usage.json"
            (self.work_dir / usage).parent.mkdir(parents=True, exist_ok=True)
            self.record("phase4a", invocation_id, usage, seconds=2.0, tokens=tokens, cost=cost, session=session)
            tracker.capture_invocation("phase4a", ["demo"], invocation_id)

        phase = self.phase_state(self.state(self.work_dir), "phase4a")
        self.assertEqual(phase["total_tokens"], 1600)
        self.assertAlmostEqual(cast(float, phase["cost_usd"]), 1.6)
        self.assertFalse(phase["usage_incomplete"])

    def incremental_run(self) -> ResourceSummaryTracker:
        tracker = self.tracker()
        tracker.initialize(resume=False)
        self.record("incremental", "1" * 32, "incremental.usage.json", seconds=3.0, tokens=200, cost=0.02)
        tracker.capture_invocation("incremental", ["demo"], "1" * 32)
        return tracker

    def test_incremental_summary_counts_ci_confirmation(self) -> None:
        tracker = self.incremental_run()
        self.record("phase4a", "2" * 32, "bug-confirmation.usage.json", seconds=2.0, tokens=400, cost=0.04)
        tracker.capture_invocation("phase4a", ["demo"], "2" * 32)
        tracker.complete_run()

        text = self.summary(self.work_dir)
        self.assertIn("| Incremental workflow | 3s | 200 total (100 cached) | $0.02 |", text)
        self.assertIn("| Phase 4a | 2s | 400 total (200 cached) | $0.04 |", text)
        self.assertIn("| **Total** | 5s | 600 total (300 cached) | $0.06 |", text)

    def test_incremental_summary_without_confirmation_has_no_confirmation_row(self) -> None:
        tracker = self.incremental_run()
        tracker.complete_run()

        text = self.summary(self.work_dir)
        self.assertNotIn("Phase 4a", text)
        self.assertIn("| **Total** | 3s | 200 total (100 cached) | $0.02 |", text)

    def test_interrupted_ci_confirmation_is_listed_as_unmeasured(self) -> None:
        tracker = self.incremental_run()
        with mock.patch("specular.resource_summary.time.monotonic", return_value=0.0):
            self.recorder("phase4a", "2" * 32).start_target("demo", self.work_dir)
        tracker.capture_invocation("phase4a", ["demo"], "2" * 32)
        tracker.complete_run()

        text = self.summary(self.work_dir)
        self.assertIn("| Phase 4a | - | - | - |", text)
        self.assertIn("| **Total (incomplete)** | 3s | 200 total (100 cached) | $0.02 |", text)

    def test_usage_reports_unobserved_values_as_null(self) -> None:
        tracker = self.incremental_run()
        with mock.patch("specular.resource_summary.time.monotonic", return_value=0.0):
            self.recorder("phase4a", "2" * 32).start_target("demo", self.work_dir)
        tracker.capture_invocation("phase4a", ["demo"], "2" * 32)

        usage = tracker.usage("demo")
        assert usage is not None
        self.assertEqual(
            usage.to_object(),
            {
                "complete": False,
                "runtime_seconds": 3.0,
                "total_tokens": 200,
                "cached_input_tokens": 100,
                "cost_usd": 0.02,
                "phases": {
                    "incremental": {
                        "complete": True,
                        "runtime_seconds": 3.0,
                        "total_tokens": 200,
                        "cached_input_tokens": 100,
                        "cost_usd": 0.02,
                    },
                    "phase4a": {
                        "complete": False,
                        "runtime_seconds": None,
                        "total_tokens": None,
                        "cached_input_tokens": None,
                        "cost_usd": None,
                    },
                },
            },
        )

    def test_usage_is_none_until_a_phase_records_usage(self) -> None:
        tracker = self.tracker()
        tracker.initialize(resume=False)
        self.assertTrue((self.work_dir / STATE_FILENAME).is_file())
        self.assertIsNone(tracker.usage("demo"))
        self.assertIsNone(tracker.usage("other"))

    def test_interrupted_first_conversation_keeps_its_phase_layout(self) -> None:
        # A killed Agent leaves an active record: recorded, but nothing measured.
        for phase, label, rows in (
            ("incremental", "Incremental workflow", ["incremental"]),
            ("main", "Main session (Phases 1-3)", ["main", "phase4a", "phase4b"]),
        ):
            with self.subTest(phase=phase):
                self.work_dir = self.target_dir(phase)
                tracker = self.tracker()
                tracker.initialize(resume=False)
                with mock.patch("specular.resource_summary.time.monotonic", return_value=0.0):
                    self.recorder(phase, "1" * 32).start_target("demo", self.work_dir)
                tracker.capture_invocation(phase, ["demo"], "1" * 32)

                usage = tracker.usage("demo")
                assert usage is not None
                recorded = usage.to_object()
                self.assertEqual(list(cast(dict[str, object], recorded["phases"])), rows)
                self.assertEqual(
                    (recorded["complete"], recorded["runtime_seconds"], recorded["cost_usd"]), (False, None, None)
                )
                text = self.summary(self.work_dir)
                self.assertIn(f"| {label} | - | - | - |", text)
                self.assertNotIn("| Phase 1 |", text)

    def test_usage_keeps_invocations_whose_state_write_failed(self) -> None:
        tracker = self.incremental_run()
        self.record("phase4a", "2" * 32, "bug-confirmation.usage.json", seconds=2.0, tokens=400, cost=0.04)
        with mock.patch("specular.resource_summary._atomic_write", side_effect=OSError("disk full")):
            tracker.capture_invocation("phase4a", ["demo"], "2" * 32)

        self.assertFalse(self.phase_state(self.state(self.work_dir), "phase4a")["cost_observed"])
        usage = tracker.usage("demo")
        assert usage is not None
        self.assertEqual((usage.total_tokens, usage.complete), (600, True))
        self.assertAlmostEqual(cast(float, usage.cost_usd), 0.06)


class TestSafety(ResourceSummaryCase):
    def test_summary_invalidation_removes_only_the_entry(self) -> None:
        outside = self.root / "outside.md"
        outside.write_text("outside\n")
        self.work_dir.mkdir(parents=True)
        (self.work_dir / SUMMARY_FILENAME).symlink_to(outside)

        invalidate_summary(self.work_dir, self.root)

        self.assertFalse((self.work_dir / SUMMARY_FILENAME).exists())
        self.assertEqual(outside.read_text(), "outside\n")

    def test_summary_invalidation_failure_is_explicit(self) -> None:
        path = self.work_dir / SUMMARY_FILENAME
        path.mkdir(parents=True)

        with self.assertRaisesRegex(OSError, "not removable"):
            invalidate_summary(self.work_dir, self.root)

        self.assertTrue(path.is_dir())

    def test_symlinked_findings_fragment_and_report_are_not_exposed(self) -> None:
        outside_findings = self.root / "outside-findings.md"
        outside_findings.write_text("## Findings\n\nOUTSIDE FINDING\n")
        outside_report = self.root / "outside-report.md"
        outside_report.write_text("outside report\n")
        self.work_dir.mkdir(parents=True)
        (self.work_dir / FINDINGS_SUMMARY_FILENAME).symlink_to(outside_findings)
        (self.work_dir / "confirmed-bugs.md").symlink_to(outside_report)
        (self.work_dir / "bug-severity.md").write_text("severity\n")
        tracker = self.tracker()
        tracker.initialize(resume=False)

        tracker.complete_run()

        text = self.summary(self.work_dir)
        self.assertNotIn("OUTSIDE FINDING", text)
        self.assertIn("The findings summary is unavailable", text)
        self.assertNotIn("[Confirmation report](confirmed-bugs.md)", text)
        self.assertIn("- Confirmation report: -", text)
        self.assertNotIn("bug-severity.md", text)

    def test_restored_usage_path_cannot_escape_target(self) -> None:
        outside = self.root / "outside-usage.json"
        outside.write_text(json.dumps(_normalized(session="outside", tokens=999, cached=900, cost=9.0)) + "\n")
        tracker = self.tracker()
        tracker.initialize(resume=False)
        invocation_id = "4d" * 16
        path = self.record_path(self.work_dir, invocation_id)
        path.parent.mkdir(parents=True)
        path.write_text(
            json.dumps(
                {
                    "version": 1,
                    "invocation_id": invocation_id,
                    "phase": "phase1",
                    "target": "demo",
                    "status": "completed",
                    "elapsed_seconds": 1.0,
                    "usage_complete": True,
                    "usage": [
                        {
                            "path": "../../../outside-usage.json",
                            "agent": "codex",
                            "session_id": "outside",
                            "total_tokens": 999,
                            "cached_input_tokens": 900,
                            "cost_usd": 9.0,
                            "complete": True,
                        }
                    ],
                }
            )
            + "\n"
        )

        tracker.capture_invocation("phase1", ["demo"], invocation_id)

        phase = self.phase_state(self.state(self.work_dir), "phase1")
        self.assertEqual(phase["total_tokens"], 0)
        self.assertFalse(phase["tokens_observed"])
        self.assertTrue(phase["usage_incomplete"])

    def test_symlinked_usage_sidecar_is_not_followed(self) -> None:
        outside = self.root / "outside.json"
        outside.write_text(json.dumps(_normalized(session="outside", tokens=999, cached=900, cost=9.0)) + "\n")
        self.work_dir.mkdir(parents=True)
        sidecar = self.work_dir / "agent.usage.json"
        sidecar.symlink_to(outside)
        tracker = self.tracker()
        tracker.initialize(resume=False)
        invocation_id = "5e" * 16
        recorder = self.recorder("phase1", invocation_id)
        with mock.patch("specular.resource_summary.time.monotonic", side_effect=[0.0, 1.0]):
            recorder.start_target("demo", self.work_dir)
            recorder.note_agent(self.work_dir, sidecar)
            recorder.finish_target("demo")

        tracker.capture_invocation("phase1", ["demo"], invocation_id)

        phase = self.phase_state(self.state(self.work_dir), "phase1")
        self.assertTrue(outside.is_file())
        self.assertFalse(sidecar.exists())
        self.assertFalse(phase["tokens_observed"])
        self.assertFalse(phase["cost_observed"])
        self.assertTrue(phase["usage_incomplete"])

    def test_symlinked_usage_parent_is_rejected_without_touching_destination(self) -> None:
        outside = self.root / "outside"
        outside.mkdir()
        outside_sidecar = outside / "turn01_A.usage.json"
        outside_sidecar.write_text(json.dumps(_normalized(session=None, tokens=999, cached=900, cost=9.0)) + "\n")
        confirmation = self.work_dir / "confirmation"
        confirmation.mkdir(parents=True)
        (confirmation / "MC-1").symlink_to(outside, target_is_directory=True)
        invocation_id = "5f" * 16
        recorder = self.recorder("phase4a", invocation_id)

        with mock.patch("specular.resource_summary.time.monotonic", side_effect=[0.0, 1.0]):
            recorder.start_target("demo", self.work_dir)
            with self.assertRaisesRegex(OSError, "unsafe resource usage directory"):
                recorder.note_agent(self.work_dir, confirmation / "MC-1" / "turn01_A.usage.json")
            recorder.finish_target("demo")

        self.assertTrue(outside_sidecar.is_file())

    def test_invalid_invocation_identity_has_no_directory_side_effect(self) -> None:
        with self.assertRaises(ValueError):
            self.recorder("phase1", "../outside")

        self.assertFalse((self.work_dir / INVOCATION_DIRNAME).exists())

    def test_symlinked_work_directory_is_rejected_without_touching_destination(self) -> None:
        outside = self.root / "outside"
        outside.mkdir()
        linked = self.root / "linked"
        linked.symlink_to(outside, target_is_directory=True)
        recorder = self.recorder("phase1", "6f" * 16)

        with self.assertRaises(OSError):
            recorder.start_target("demo", linked)

        self.assertEqual(list(outside.iterdir()), [])


class SummaryViewParts(unittest.TestCase):
    def test_entry_anchor_matches_github_heading_ids(self) -> None:
        cases = {
            (1, "F2a — Stale savedCurrentTerm in Vote Reply Handler"): (
                "entry-1-f2a--stale-savedcurrentterm-in-vote-reply-handler"
            ),
            (2, "`send_on_closed()` can't fail"): "entry-2-send_on_closed-cant-fail",
            (3, "Stop() closed it, panicking  the process"): "entry-3-stop-closed-it-panicking-the-process",
            (4, "Ünïcode tïtle \\| escaped"): "entry-4-ünïcode-tïtle--escaped",
            (5, ""): "entry-5",
        }
        for (number, title), anchor in cases.items():
            with self.subTest(title=title):
                self.assertEqual(finding_reports.entry_anchor(number, title), anchor)

    def test_prior_report_reads_the_last_novelty_claim(self) -> None:
        cases = {
            "- **Novelty**: NEW": summary_view.Prior("NEW"),
            "- **Novelty**: UNKNOWN (tracker unreachable)": summary_view.Prior("UNKNOWN"),
            "- **Novelty**: KNOWN-fixed (https://github.com/a/b/pull/7)": summary_view.Prior(
                "KNOWN", "https://github.com/a/b/pull/7", True
            ),
            "- **Novelty**: KNOWN (cite: https://x.test/doc and https://github.com/a/b/issues/3; fix-status: unfixed)": (
                summary_view.Prior("KNOWN", "https://github.com/a/b/issues/3", False)
            ),
            "- **Novelty**: NEW\n- **Novelty**: KNOWN (mailing list)": summary_view.Prior("KNOWN"),
            "- **Novelty**: KNOWN (cite: `https://github.com/a/b/issues/25`; fix-status: fixed)": summary_view.Prior(
                "KNOWN", "https://github.com/a/b/issues/25", True
            ),
            "- **Novelty**: KNOWN-unfixed — see https://x.test/doc, https://github.com/a/b/issues/16.": (
                summary_view.Prior("KNOWN", "https://github.com/a/b/issues/16", False)
            ),
            "- **Novelty**: KNOWN-fixed (**https://github.com/a/b/pull/7**)": summary_view.Prior(
                "KNOWN", "https://github.com/a/b/pull/7", True
            ),
            "- **Novelty**: PARTIALLY KNOWN (cite: https://github.com/a/b/issues/9; known: x; new: y)": (
                summary_view.Prior("PARTIALLY KNOWN", "https://github.com/a/b/issues/9", known_part="x", new_part="y")
            ),
            "- **Novelty**: PARTIALLY KNOWN": summary_view.Prior("UNKNOWN"),
            "no claim": None,
        }
        for block, prior in cases.items():
            with self.subTest(block=block):
                self.assertEqual(summary_view.prior_report(block), prior)
        self.assertEqual(
            summary_view._prior_label(summary_view.Prior("KNOWN", "https://x.test/r")), "[Reported](<https://x.test/r>)"
        )
        self.assertEqual(summary_view._prior_label(summary_view.Prior("KNOWN")), "Reported")
        self.assertEqual(
            summary_view._prior_label(summary_view.Prior("PARTIALLY KNOWN", "https://github.com/a/b/issues/9")),
            "[#9](<https://github.com/a/b/issues/9>) · Partly reported",
        )

    def test_partially_known_claim_keeps_both_parts_as_written(self) -> None:
        known = "Path A, where `Overwrite` prunes a delete; the PR is open (unfixed)"
        new = "Path B, where `Replace.validate()` misses it, has no prior report"
        cases = {
            f"(cite: #9; known: {known}; new: {new})": (known, new),
            f"(cite: #9; known: {known}; new: {new}) — see the log (section 2).": (known, new),
            f"(cite: #9; new: {new}; known: {known})": (known, new),
            "(cite: #9; known: x; new: 1) a crash 2) a leak)": ("x", "1) a crash 2) a leak"),
            f"— cite: #9; known: {known}; new: {new}": (known, new),
            f"(cite: #9; new: {new})": (None, new),
            f"(cite: #9; known: {known})": (known, None),
            "(cite: #9)": (None, None),
            '("cite: #9")': (None, None),
            "`(cite: #9; known: a; new: b)`": (None, None),
            "(cite: #9; known: ; new: )": (None, None),
            # Other separators, emphasis and extra fields keep each part under its own label.
            "(cite: #9, known: a, new: b)": ("a", "b"),
            "(cite: #9; **known:** a; **new**: b)": ("a", "b"),
            "(cite: #9; known: a; fix-status: unfixed; new: b)": ("a", "b"),
            "(cite: #9; known: a; new: b; fix-status: unfixed)": ("a", "b"),
            "(cite: #9; known: a;new: renew: b)": ("a", "renew: b"),
            "(cite: #9;known:a;new:b)": ("a", "b"),
            "(cite: #9; known: a. New: b)": ("a.", "b"),
            "(cite: #9; known: a (see #7); new: b)": ("a (see #7)", "b"),
            # Labels, parentheses and spaces inside code belong to the text.
            "(cite: #9; known: `new: x`; new: `{old: 1, new: 2}`)": ("`new: x`", "`{old: 1, new: 2}`"),
            "(cite: #9; known: `{old: 1, new: 2}` here)": ("`{old: 1, new: 2}` here", None),
            "(cite: #9; new: `{a: 1, known: 2}` here)": (None, "`{a: 1, known: 2}` here"),
            "(cite: #9; known: `range(0, 5]` and `foo)`; new: b)": ("`range(0, 5]` and `foo)`", "b"),
            '(cite: #9; known: `key = " "`; new: `key = "  "`)': ('`key = " "`', '`key = "  "`'),
            # Unclear or cut off at the line end: show neither part.
            "(cite: #9; known: a sets new: true; new: b)": (None, None),
            "(cite: #9; known: a, where\n  b fails; new: c)": (None, None),
            "(cite: #9; known: crash in commit()\n  during a retry; new: c)": (None, None),
            "(cite: #9; known: crash in commit()\n\n  - new: c)": (None, None),
            "(cite: #9; known: 1) crash\n  2) leak; new: c)": (None, None),
            "(cite: #9; known: a; new: crash in commit()\r\nafter timeout)": (None, None),
            "— cite: #9; known: crash in\n  commit; new: c": (None, None),
            "(cite: #9; known: range (0, 5]; new: b)": (None, None),
            # A label right after a word, or one inside parentheses, may belong to the text.
            "(cite: #9; known: the flag new: true is ignored)": (None, None),
            "(cite: #9; new: the option known: false is dropped)": (None, None),
            "(cite: #9; known: a; new: b (searched; cite: none))": (None, None),
            # A complete claim is not affected by what follows it.
            "(cite: #9; known: a(); new: b())\n- **Location**: x.py:1": ("a()", "b()"),
            "(cite: #9; known: a; new: b)\r\n\r\nText": ("a", "b"),
            "(cite: #9; known: a; new: b)\nVERDICT: REPRODUCED": ("a", "b"),
        }
        for claim, parts in cases.items():
            with self.subTest(claim=claim):
                prior = summary_view.prior_report(f"- **Novelty**: PARTIALLY KNOWN {claim}")
                assert prior
                self.assertEqual(prior.novelty, "PARTIALLY KNOWN")
                self.assertEqual((prior.known_part, prior.new_part), parts)

    def test_inline_prose_escapes_text_but_not_code(self) -> None:
        cases = {
            "`List<T>` in `a[0]`": "`List<T>` in `a[0]`",
            "<b>x</b> [y](z) \\": "&lt;b>x&lt;/b> \\[y\\](z) \\\\",
            "``a`<b>`` <i>": "``a`<b>`` &lt;i>",
            "``<b>` <i>": "``&lt;b>` &lt;i>",  # unequal backticks are not code
            "` <b>": "` &lt;b>",
            '  a   b\nc `k = "  "`  d ': 'a b c `k = "  "` d',
        }
        for text, expected in cases.items():
            with self.subTest(text=text):
                self.assertEqual(summary_view._inline_prose(text), expected)

    def test_fragment_items_the_validator_accepts_keep_their_title_and_caveat(self) -> None:
        report = (
            "# R\n\n| Entry | Finding | Status | Counts as final bug? |\n|---|---|---|---|\n"
            "| 1 | MC-1 | REPRODUCED | yes |\n\n## Entry 1: Long\n"
        )
        cases = {
            "- **MC-1 — Two leaders** — Status: `REPRODUCED`. Caveat: needs controlled timing.": "needs controlled timing",
            "- **MC-1 — Two leaders** — Status: `REPRODUCED` — Caveat: needs controlled timing.": (
                "needs controlled timing"
            ),
            "- **MC-1 — Two leaders** — Status: `REPRODUCED`": None,
        }
        for item, caveat in cases.items():
            with self.subTest(item=item):
                fragment = f"Takeaway.\n\n## Findings\n\n{item}\n\n## Validation limits\n\n- None.\n"
                self.assertIsNone(findings_fragment_issue(fragment, report))
                self.assertEqual(summary_view._fragment(fragment)[0], {"MC-1": ("Two leaders", caveat)})

    def test_absolute_links_skip_code_and_keep_absolute_targets(self) -> None:
        root = Path("/out/t")
        text = (
            "See [log](<repro/a b.log>), [notes](confirmation/MC-1/notes.md) and [summary.md](summary.md).\n"
            "Keep [web](https://x.test/a), [here](#entry-1), [abs](</out/t/x.md>) and `[code](repro/c.py)`.\n"
            "```\n[fenced](repro/f.py)\n```\n"
        )
        expected = (
            "See [log](</out/t/repro/a b.log>), [notes](</out/t/confirmation/MC-1/notes.md>) and "
            "[summary.md](</out/t/summary.md>).\n"
            "Keep [web](https://x.test/a), [here](#entry-1), [abs](</out/t/x.md>) and `[code](repro/c.py)`.\n"
            "```\n[fenced](repro/f.py)\n```\n"
        )
        self.assertEqual(summary_view.absolute_links(text, root), expected)
        self.assertEqual(summary_view.absolute_links(expected, root), expected)

    def test_test_link_names_the_runner_script(self) -> None:
        def link(*tests: str) -> str:
            finding = summary_view.Finding(entry=1, id="MC-1", status="REPRODUCED", title="t", tests=tests)
            return summary_view._test_link(finding)

        self.assertEqual(
            link("repro/test_bugMC-1_stale_vote_test.go", "repro/test_bugMC-1_stale_vote.sh"),
            "[stale_vote.sh](<repro/test_bugMC-1_stale_vote.sh>)",
        )
        self.assertEqual(link("repro/test_bugMC-1_a|b_test.go"), "[a\\|b_test.go](<repro/test_bugMC-1_a|b_test.go>)")
        self.assertEqual(link(), summary_view.NONE)

    def test_hidden_defects_keep_their_caveat_beside_them(self) -> None:
        finding = summary_view.Finding(
            entry=3,
            id="CR-4",
            status="MASKED",
            title="Timer restarts",
            heading="Timer restarts",
            short_title="Elections can take longer",
            caveat="randomized timeouts limit the delay",
            severity="High",
        )
        lines = summary_view.render(summary_view.FindingsView((finding,), None, ()))
        self.assertIn(
            "| [Finding 3](index.md#evidence-by-finding) | Masked | High | Elections can take longer "
            "| randomized timeouts limit the delay |",
            lines,
        )
        self.assertIn("## Other findings", lines)
        self.assertNotIn("## Newly identified bugs", lines)


if __name__ == "__main__":
    unittest.main()
