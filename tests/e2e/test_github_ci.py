"""Real event-to-CLI wiring with fixture Agent calls; no LLM or TLC execution."""

from __future__ import annotations

import json
import os
import secrets
import signal
import subprocess
import sys
import time
import unittest
from pathlib import Path
from typing import Any

import test_cli_pipeline as base_fixtures
import test_incremental_ci as incremental_fixtures

from specular import resumelib
from specular.ci_store import CIStore
from specular.phaselib import _MANUAL_SESSION_RESUME_PROMPT


class GitHubEvents(unittest.TestCase):
    def setUp(self) -> None:
        self.fixture = incremental_fixtures.IncrementalCLI()
        self.fixture.setUp()
        self.addCleanup(self.fixture.helper.doCleanups)
        self.root = self.fixture.root
        self.ci = self.fixture.ci
        self.source = self.fixture.source
        self.fixture.git("branch", "-M", "trunk")
        self.fixture.initialize()

    def calls(self) -> int:
        return Path(str(self.fixture.adapter) + ".phases").read_text().splitlines().count("incremental")

    def event(
        self,
        name: str,
        payload: dict[str, Any],
        *options: str,
        model: str | None = "fixture-model",
        extra_env: dict[str, str] | None = None,
        signal_on: Path | None = None,
    ) -> tuple[subprocess.CompletedProcess[str], Path]:
        request = self.fixture.work / f"event-{secrets.token_hex(4)}.json"
        request.write_text(json.dumps({"repository": {"full_name": "example/project"}, **payload}))
        reports = self.fixture.work / f"reports-{secrets.token_hex(4)}"
        environment = {
            key: value
            for key, value in os.environ.items()
            if key not in base_fixtures._VOLATILE
            and key
            not in {
                "SPECULAR_CI_RECEIPT",
                "SPECULAR_CI_BORROW_LEASE",
                "SPECULAR_CI_EVENT_LOCK_FD",
                "SPECULAR_CI_LOCK_FD",
            }
        }
        environment.update(
            {
                "GITHUB_REPOSITORY": "example/project",
                "GITHUB_EVENT_NAME": name,
                "GITHUB_EVENT_PATH": str(request),
                "GITHUB_REF": "refs/heads/trunk",
                "GITHUB_SHA": self.fixture.git("rev-parse", "HEAD"),
                "HOME": str(self.fixture.work),
                **(extra_env or {}),
            }
        )
        tuning = ["--agent=fake", f"--model={model}", "--effort=high"] if model is not None else []
        command = [
            sys.executable,
            str(self.root / "src/specular/cli.py"),
            "ci",
            f"--ci-dir={self.ci}",
            f"--artifact={self.source}",
            f"--reports-dir={reports}",
            *tuning,
            *options,
        ]
        if signal_on is None:
            result = subprocess.run(
                command, env=environment, cwd=self.fixture.work, capture_output=True, text=True, timeout=90
            )
        else:
            with subprocess.Popen(
                command,
                env=environment,
                cwd=self.fixture.work,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            ) as process:
                try:
                    deadline = time.monotonic() + 30
                    while not signal_on.exists() and process.poll() is None and time.monotonic() < deadline:
                        time.sleep(0.05)
                    self.assertTrue(signal_on.exists(), "the fixture Agent did not reach the interruption point")
                    process.send_signal(signal.SIGTERM)
                    stdout, stderr = process.communicate(timeout=30)
                    result = subprocess.CompletedProcess(command, process.returncode, stdout, stderr)
                finally:
                    if process.poll() is None:
                        process.terminate()
                        try:
                            process.communicate(timeout=10)
                        except subprocess.TimeoutExpired:
                            process.kill()
                            process.communicate()
        return result, reports

    def push(self, target: str | None = None, **kwargs: Any) -> tuple[subprocess.CompletedProcess[str], Path]:
        return self.event(
            "push", {"ref": "refs/heads/trunk", "after": target or self.fixture.git("rev-parse", "HEAD")}, **kwargs
        )

    def open_pr(self, *options: str, **kwargs: Any) -> tuple[subprocess.CompletedProcess[str], Path]:
        head = self.fixture.git("rev-parse", "feature")
        return self.event(
            "pull_request_target",
            {
                "number": 7,
                "action": "synchronize",
                "pull_request": {
                    "head": {"sha": head, "repo": {"full_name": "example/project"}},
                    "base": {"ref": "trunk", "sha": self.fixture.git("rev-parse", "trunk")},
                },
            },
            *options,
            **kwargs,
        )

    def prepare_pr(self) -> None:
        self.fixture.git("checkout", "-qb", "feature")
        self.fixture.change_source("PR change\n")
        self.fixture.git("checkout", "-q", "trunk")

    def squash(self) -> str:
        self.fixture.git("merge", "--squash", "feature")
        self.fixture.git("commit", "-qm", "Squashed feature")
        return self.fixture.git("rev-parse", "HEAD")

    def test_pr_result_is_inherited_after_squash_without_another_agent(self) -> None:
        self.prepare_pr()
        previous = (self.ci / "current").resolve()
        checked, pr_reports = self.open_pr()
        self.assertEqual(checked.returncode, 0, checked.stdout + checked.stderr)
        self.assertEqual(self.calls(), 1)
        self.assertEqual((self.ci / "current").resolve(), previous)
        self.assertRegex(
            (pr_reports / "summary.md").read_text(), r"\| candidate checked \| PASS \| [^|]+ \| \d+s, \$0\.01 \|"
        )
        merged = self.squash()
        pushed, reports = self.push()
        self.assertEqual(pushed.returncode, 0, pushed.stdout + pushed.stderr)
        self.assertEqual(self.calls(), 1)
        self.assertEqual(CIStore(self.ci).current()["source_commit"], merged)
        # The inherited row launched no Agent, so it does not repeat the PR check's cost.
        self.assertRegex((reports / "summary.md").read_text(), r"\| inherited PR result \| PASS \| [^|]+ \| - \|")
        self.assertTrue(list(reports.glob("*/summary.md")))
        self.assertFalse(list(reports.rglob("*.resume.json")))

    def test_changed_merge_content_requires_new_checks(self) -> None:
        self.prepare_pr()
        checked, _ = self.open_pr()
        self.assertEqual(checked.returncode, 0, checked.stdout + checked.stderr)
        (self.source / "another-module.txt").write_text("new context\n")
        self.fixture.commit("other mainline update")
        self.squash()
        pushed, reports = self.push()
        self.assertEqual(pushed.returncode, 0, pushed.stdout + pushed.stderr)
        self.assertEqual(self.calls(), 2)
        self.assertNotIn("inherited PR result", (reports / "summary.md").read_text())

    def test_changed_configuration_does_not_reuse_pr_result(self) -> None:
        self.prepare_pr()
        checked, _ = self.open_pr()
        self.assertEqual(checked.returncode, 0, checked.stdout + checked.stderr)
        self.squash()
        pushed, _ = self.push(model="different-model")
        self.assertEqual(pushed.returncode, 0, pushed.stdout + pushed.stderr)
        self.assertEqual(self.calls(), 2)

    def _agy_fixture_path(self) -> str:
        # Reuse the deterministic phase fixture, not a live Antigravity account.
        adapter = self.fixture.adapter.with_name("agy.sh")
        adapter.write_text(f'#!/bin/sh\nexec "$(dirname "$0")/{self.fixture.adapter.name}" "$@"\n')
        adapter.chmod(0o755)
        skill = self.root / "skills/incremental-modeling/SKILL.md"
        skill.parent.mkdir(parents=True)
        skill.write_text("---\nname: incremental-modeling\ndescription: Fixture skill.\n---\n")
        bindir = self.fixture.work / "stub-agy"
        bindir.mkdir()
        agy = bindir / "agy"
        agy.write_text("#!/bin/sh\nexit 1\n")  # No quota report is available.
        agy.chmod(0o755)
        return f"{bindir}{os.pathsep}{os.environ.get('PATH', os.defpath)}"

    def test_changed_agy_project_does_not_reuse_pr_result(self) -> None:
        self.prepare_pr()
        path = self._agy_fixture_path()
        options = ("--agent=agy", "--model=fixture-model")
        checked, _ = self.open_pr(
            *options, "--agy-project=team-a", model=None, extra_env={"PATH": path, "AGY_PROJECT": "ignored"}
        )
        self.assertEqual(checked.returncode, 0, checked.stdout + checked.stderr)
        self.assertEqual(self.calls(), 1)
        args = Path(f"{self.fixture.adapter}.incremental.args")
        self.assertIn("--agy-project=team-a", args.read_text().splitlines())

        same, reports = self.open_pr(*options, model=None, extra_env={"PATH": path, "AGY_PROJECT": "team-a"})
        self.assertEqual(same.returncode, 0, same.stdout + same.stderr)
        self.assertIn("reused candidate result", (reports / "summary.md").read_text())
        self.assertEqual(self.calls(), 1)

        different, reports = self.open_pr(
            *options, "--agy-project=team-b", model=None, extra_env={"PATH": path, "AGY_PROJECT": "ignored"}
        )
        self.assertEqual(different.returncode, 0, different.stdout + different.stderr)
        self.assertIn("candidate checked", (reports / "summary.md").read_text())
        self.assertEqual(self.calls(), 2)
        self.assertIn("--agy-project=team-b", args.read_text().splitlines())

        self.squash()
        inherited, reports = self.event(
            "push",
            {"ref": "refs/heads/trunk", "after": self.fixture.git("rev-parse", "HEAD")},
            *options,
            model=None,
            extra_env={"PATH": path, "AGY_PROJECT": "team-b"},
        )
        self.assertEqual(inherited.returncode, 0, inherited.stdout + inherited.stderr)
        self.assertIn("inherited PR result", (reports / "summary.md").read_text())
        self.assertEqual(self.calls(), 2)

    def test_agy_resume_preserves_default_and_does_not_cache_unknown_legacy_project(self) -> None:
        self.prepare_pr()
        path = self._agy_fixture_path()
        fail = Path(f"{self.fixture.adapter}.fail")
        options = ("--agent=agy", "--model=fixture-model")
        args = Path(f"{self.fixture.adapter}.incremental.args")
        for legacy in (False, True):
            with self.subTest(legacy=legacy):
                if legacy:
                    self.fixture.git("checkout", "-q", "feature")
                    self.fixture.change_source("Separate update for the legacy resume\n")
                    self.fixture.git("checkout", "-q", "trunk")
                fail.touch()
                try:
                    failed, reports = self.open_pr(
                        *options,
                        "--agy-project=old-project" if legacy else "--agy-project=",
                        model=None,
                        extra_env={"PATH": path, "AGY_PROJECT": "team-a"},
                    )
                finally:
                    fail.unlink()
                self.assertNotEqual(failed.returncode, 0)
                self.assertIn("**Resume run ID**", (reports / "summary.md").read_text())
                run = self.fixture.latest()
                saved = resumelib.load_configuration(run)
                if legacy:
                    saved.pop("agy_project")
                    resumelib.save_configuration(run, saved)
                else:
                    self.assertEqual(saved.get("agy_project"), "")

                resumed, _ = self.event(
                    "workflow_dispatch",
                    {},
                    f"--resume-run-id={run.name}",
                    model=None,
                    extra_env={"PATH": path, "AGY_PROJECT": "team-b"},
                )
                self.assertEqual(resumed.returncode, 0, resumed.stdout + resumed.stderr)
                result = json.loads((run / "ci-result.json").read_text())
                snapshot = CIStore(self.ci).snapshot(result["snapshot"])
                if legacy:
                    self.assertIn("--agy-project=team-b", args.read_text().splitlines())
                    self.assertIsNone(snapshot["check_key"])
                else:
                    self.assertIn("--agy-project=", args.read_text().splitlines())
                    self.assertIsNotNone(snapshot["check_key"])

    def test_multi_commit_rebase_merge_inherits_the_final_pr_model(self) -> None:
        base = self.fixture.git("rev-parse", "trunk")
        self.fixture.git("checkout", "-qb", "feature")
        self.fixture.change_source("first PR commit\n")
        first = self.fixture.git("rev-parse", "HEAD")
        self.fixture.change_source("second PR commit\n")
        second = self.fixture.git("rev-parse", "HEAD")
        self.fixture.git("checkout", "-q", "trunk")
        result, _ = self.open_pr()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        rebased_first = self.fixture.git("commit-tree", f"{first}^{{tree}}", "-p", base, "-m", "rebased first")
        rebased_second = self.fixture.git(
            "commit-tree", f"{second}^{{tree}}", "-p", rebased_first, "-m", "rebased second"
        )
        self.fixture.git("update-ref", "refs/heads/trunk", rebased_second)
        self.fixture.git("checkout", "-q", "--detach", rebased_second)
        result, reports = self.event("push", {"ref": "refs/heads/trunk", "before": base, "after": rebased_second})
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.calls(), 1)
        self.assertEqual(CIStore(self.ci).current()["source_commit"], rebased_second)
        self.assertIn("inherited PR result", (reports / "summary.md").read_text())

    def test_duplicate_pr_event_reuses_the_same_checked_tree(self) -> None:
        self.prepare_pr()
        for _ in range(2):
            result, _ = self.open_pr()
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.calls(), 1)

    def test_merge_queue_reuses_a_matching_pr_candidate(self) -> None:
        self.prepare_pr()
        result, _ = self.open_pr()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        base = self.fixture.git("rev-parse", "trunk")
        head = self.fixture.git("rev-parse", "feature")
        group = self.fixture.git("commit-tree", f"{head}^{{tree}}", "-p", base, "-p", head, "-m", "merge group")
        self.fixture.git("update-ref", "refs/heads/queue", group)
        result, reports = self.event(
            "merge_group",
            {"action": "checks_requested", "merge_group": {"base_ref": "refs/heads/trunk", "head_sha": group}},
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.calls(), 1)
        self.assertIn("reused candidate result", (reports / "summary.md").read_text())

    def test_pr_check_restores_the_canonical_branch_checkout(self) -> None:
        self.prepare_pr()
        result, _ = self.open_pr()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        source = self.ci / ".github-ci/source"
        actual = subprocess.run(
            ["git", "-C", str(source), "rev-parse", "HEAD"], check=True, capture_output=True, text=True
        ).stdout.strip()
        self.assertEqual(actual, self.fixture.git("rev-parse", "trunk"))

    def test_push_checks_cumulative_diff_and_old_events_do_not_regress(self) -> None:
        self.fixture.change_source("B\n")
        earlier = self.fixture.git("rev-parse", "HEAD")
        (self.source / "another-module.txt").write_text("C addition\n")
        self.fixture.change_source("C\n")
        latest = self.fixture.git("rev-parse", "HEAD")
        result, _ = self.push()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.calls(), 1)
        diff = (self.fixture.latest() / "source.diff").read_text()
        self.assertIn("-initial\n+C", diff)
        self.assertIn("+C addition", diff)
        for target in (latest, earlier):
            result, reports = self.push(target)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("cumulative update", (reports / "summary.md").read_text())
        self.assertIn("no separate check for this event", (reports / "summary.md").read_text())
        self.assertEqual(self.calls(), 1)
        self.assertEqual(CIStore(self.ci).current()["source_commit"], latest)
        result, _ = self.event("workflow_dispatch", {}, f"--revision={earlier}", "--force")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("cannot move it backward", result.stderr)
        self.assertEqual(self.calls(), 1)
        self.assertEqual(CIStore(self.ci).current()["source_commit"], latest)

    def test_schedule_includes_intermediate_changes_before_their_push_event(self) -> None:
        self.fixture.change_source("B change\n")
        earlier = self.fixture.git("rev-parse", "HEAD")
        (self.source / "another-module.txt").write_text("C addition\n")
        self.fixture.commit("C")
        latest = self.fixture.git("rev-parse", "HEAD")
        result, _ = self.event("schedule", {})
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        diff = (self.fixture.latest() / "source.diff").read_text()
        self.assertIn("-initial\n+B change", diff)
        self.assertIn("+C addition", diff)
        result, reports = self.push(earlier)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("cumulative update", (reports / "summary.md").read_text())
        self.assertEqual(self.calls(), 1)
        self.assertEqual(CIStore(self.ci).current()["source_commit"], latest)

    def test_clean_pr_cannot_reuse_a_dirty_initialization(self) -> None:
        self.ci = self.fixture.ci = self.fixture.work / "dirty-ci"
        (self.source / "logic.txt").write_text("uncommitted initialization\n")
        result = self.fixture.run_ci(
            "--ci-init",
            "--agent=fake",
            "--model=fixture-model",
            "--effort=high",
            f"--artifact={self.source}",
            "footest",
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertTrue(CIStore(self.ci).current()["dirty"])
        (self.source / "logic.txt").write_text("initial\n")
        self.fixture.git("checkout", "-qb", "feature")
        self.fixture.git("commit", "--allow-empty", "-qm", "same committed tree")
        self.fixture.git("checkout", "-q", "trunk")
        result, reports = self.open_pr()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.calls(), 1)
        self.assertNotIn("reused current result", (reports / "summary.md").read_text())
        self.assertIn("-uncommitted initialization\n+initial", (self.fixture.latest() / "source.diff").read_text())
        result, reports = self.open_pr()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("reused candidate result", (reports / "summary.md").read_text())
        self.assertEqual(self.calls(), 1)

    def check_manual_resume(self, *, candidate: bool) -> None:
        if candidate:
            self.prepare_pr()
        else:
            self.fixture.change_source("B\n")
        event = self.open_pr if candidate else self.push
        original = (self.ci / "current").resolve()
        fail = Path(str(self.fixture.adapter) + ".fail")
        fail.touch()
        result, _ = event()
        self.assertNotEqual(result.returncode, 0)
        run = self.fixture.latest()
        self.assertEqual((self.ci / "current").resolve(), original)
        fail.unlink()
        result = self.fixture.run_ci(f"--run-id={run.name}")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        resumed = (self.ci / "current").resolve()
        self.assertEqual(resumed == original, candidate)
        result, reports = event()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.calls(), 2)  # Failed call + native resume; event adds no Agent call.
        self.assertEqual((self.ci / "current").resolve(), resumed)
        self.assertIn("reused", (reports / "summary.md").read_text())
        attempts = list((self.ci / ".github-ci/attempts").glob("*.json"))
        self.assertEqual(len(attempts), 1)
        attempt = json.loads(attempts[0].read_text())
        self.assertTrue(attempt["complete"])
        self.assertEqual(attempt["run_id"], run.name)

    def test_branch_manual_resume_reconciles_failed_attempt(self) -> None:
        self.check_manual_resume(candidate=False)

    def test_pr_manual_resume_reconciles_failed_attempt(self) -> None:
        self.check_manual_resume(candidate=True)

    def fail_github_check(self, *, candidate: bool = False) -> Path:
        if candidate:
            self.prepare_pr()
        else:
            self.fixture.change_source("first update\n")
        fail = Path(f"{self.fixture.adapter}.fail")
        fail.touch()
        try:
            result, reports = self.open_pr() if candidate else self.push()
        finally:
            fail.unlink()
        self.assertNotEqual(result.returncode, 0)
        run = self.fixture.latest()
        self.assertIn("**Resume run ID**", (reports / "summary.md").read_text())
        self.assertTrue(json.loads((run / "ci-result.json").read_text())["resume"])
        return run

    def dispatch_resume(self, run_id: str, *options: str) -> tuple[subprocess.CompletedProcess[str], Path]:
        return self.event(
            "workflow_dispatch",
            {},
            f"--resume-run-id={run_id}",
            *options,
            model=None,
            extra_env={"SPECULAR_MODEL": "new-model", "SPECULAR_EFFORT": "low"},
        )

    def assert_resume_result(self, run: Path, reports: Path, commit: str, *, candidate: bool) -> None:
        result = json.loads((reports / run.name / "ci-result.json").read_text())
        self.assertEqual((result["run_id"], result["complete"], result["candidate"]), (run.name, True, candidate))
        publication = CIStore(self.ci).snapshot(result["snapshot"])
        self.assertEqual(publication["source_commit"], commit)
        self.assertIn(f"| {commit} | resumed | PASS | {run.name} |", (reports / "summary.md").read_text())
        self.assertTrue((reports / run.name / "ci-report.md").is_file())
        args = Path(f"{self.fixture.adapter}.incremental.args").read_text().splitlines()
        self.assertIn("--model=fixture-model", args)
        self.assertIn("--effort=high", args)
        prompt = next(arg.split("=", 1)[1] for arg in args if arg.startswith("--prompt-file="))
        self.assertIn(_MANUAL_SESSION_RESUME_PROMPT, Path(prompt).read_text())
        self.assertEqual(Path(f"{self.fixture.adapter}.resumed").read_text(), "fixture-native-session\n")

    def test_dispatch_resumes_saved_branch_revision_and_configuration(self) -> None:
        run = self.fail_github_check()
        commit = self.fixture.git("rev-parse", "HEAD")
        runs = sorted((self.ci / "runs").iterdir())
        self.fixture.change_source("newer commit at dispatch time\n")
        result, reports = self.dispatch_resume(run.name)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assert_resume_result(run, reports, commit, candidate=False)
        self.assertEqual(CIStore(self.ci).current()["source_commit"], commit)
        self.assertEqual(sorted((self.ci / "runs").iterdir()), runs)
        self.assertEqual(self.calls(), 2)

    def test_dispatch_resumes_pr_checkpoint_without_a_result_or_baseline_change(self) -> None:
        baseline = (self.ci / "current").resolve()
        run = self.fail_github_check(candidate=True)
        commit = json.loads((run / "ci-input.json").read_text())["source_commit"]
        (run / "ci-result.json").unlink()  # The runner can stop before the result is written.
        result, reports = self.dispatch_resume(run.name)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assert_resume_result(run, reports, commit, candidate=True)
        self.assertEqual((self.ci / "current").resolve(), baseline)
        reused, replay_reports = self.open_pr()
        self.assertEqual(reused.returncode, 0, reused.stdout + reused.stderr)
        self.assertIn("reused candidate result", (replay_reports / "summary.md").read_text())
        self.assertEqual(self.calls(), 2)

    def test_resume_after_checker_upgrade_does_not_cache_mixed_result(self) -> None:
        binary = self.root / "lib/warpspec"
        binary.parent.mkdir(exist_ok=True)
        binary.write_text("#!/bin/sh\necho 'warpspec 0.4.0'\n")
        binary.chmod(0o755)
        self.prepare_pr()

        fail = Path(f"{self.fixture.adapter}.fail")
        fail.touch()
        self.assertNotEqual(self.open_pr("--checker=warpspec")[0].returncode, 0)
        run = self.fixture.latest()
        self.assertEqual(json.loads((run / "run.json").read_text())["checker_version"], "warpspec 0.4.0")
        fail.unlink()
        binary.write_text("#!/bin/sh\necho 'warpspec 0.5.0'\n")
        resumed, _ = self.dispatch_resume(run.name)
        self.assertEqual(resumed.returncode, 0, resumed.stdout + resumed.stderr)
        snapshot = json.loads((run / "ci-result.json").read_text())["snapshot"]
        self.assertIsNone(CIStore(self.ci).snapshot(snapshot)["check_key"])
        self.assertEqual(self.open_pr("--checker=warpspec")[0].returncode, 0)
        self.assertEqual(self.calls(), 3)

    def test_dispatch_resumes_a_signaled_github_check(self) -> None:
        baseline = (self.ci / "current").resolve()
        self.fixture.change_source("update that will be interrupted\n")
        commit = self.fixture.git("rev-parse", "HEAD")
        ready = Path(f"{self.fixture.adapter}.ready")
        self.fixture.adapter.write_text(
            self.fixture.adapter.read_text().replace(
                '    if [ -f "$0.fail" ]; then\n',
                '    if [ -f "$0.fail" ]; then\n      touch "$0.ready"\n      sleep 60\n',
                1,
            )
        )
        fail = Path(f"{self.fixture.adapter}.fail")
        fail.touch()
        stopped, reports = self.push(signal_on=ready)
        self.assertNotEqual(stopped.returncode, 0)
        fail.unlink()
        run = self.fixture.latest()
        result = json.loads((reports / run.name / "ci-result.json").read_text())
        self.assertEqual(result["failure"], "interrupted")
        self.assertIn(f"--run-id={run.name}", result["resume"])
        self.assertIn("**Resume run ID**", (reports / "summary.md").read_text())
        self.assertEqual((self.ci / "current").resolve(), baseline)
        resumed, reports = self.dispatch_resume(run.name)
        self.assertEqual(resumed.returncode, 0, resumed.stdout + resumed.stderr)
        self.assert_resume_result(run, reports, commit, candidate=False)
        self.assertEqual(self.calls(), 2)

    def test_signal_before_session_is_saved_does_not_offer_resume(self) -> None:
        baseline = (self.ci / "current").resolve()
        self.fixture.change_source("update interrupted before saving the session\n")
        ready = Path(f"{self.fixture.adapter}.ready")
        pause = Path(f"{self.fixture.adapter}.pause-before-session")
        self.fixture.adapter.write_text(
            self.fixture.adapter.read_text().replace(
                '    if [ ! -f "$resume" ]; then printf "fixture-native-session\\n" > "$resume"; fi\n',
                '    if [ -f "$0.pause-before-session" ]; then touch "$0.ready"; sleep 60; fi\n'
                '    if [ ! -f "$resume" ]; then printf "fixture-native-session\\n" > "$resume"; fi\n',
                1,
            )
        )
        pause.touch()
        try:
            stopped, reports = self.push(signal_on=ready)
        finally:
            pause.unlink()
        self.assertNotEqual(stopped.returncode, 0)
        run = self.fixture.latest()
        (entry,) = resumelib.active_entries(run)
        self.assertFalse(Path(entry["resume_state"]).exists())
        result = json.loads((reports / run.name / "ci-result.json").read_text())
        self.assertEqual(result["failure"], "interrupted")
        self.assertIsNone(result["resume"])
        summary = (reports / "summary.md").read_text()
        self.assertNotIn("**Resume run ID**", summary)
        self.assertIn("Start a new check", summary)
        self.assertEqual((self.ci / "current").resolve(), baseline)

        resumed, _ = self.dispatch_resume(run.name)
        self.assertEqual(resumed.returncode, 1)
        self.assertIn("has no saved resume command", resumed.stderr)
        self.assertEqual(self.calls(), 1)

        fresh, reports = self.event("workflow_dispatch", {}, "--force")
        self.assertEqual(fresh.returncode, 0, fresh.stdout + fresh.stderr)
        self.assertNotEqual(self.fixture.latest(), run)
        self.assertIn("| checked | PASS |", (reports / "summary.md").read_text())
        self.assertEqual(self.calls(), 2)

    def test_agent_failure_before_session_is_saved_does_not_offer_resume(self) -> None:
        self.fixture.change_source("update whose Agent fails before saving the session\n")
        crash = Path(f"{self.fixture.adapter}.crash-before-session")
        self.fixture.adapter.write_text(
            self.fixture.adapter.read_text().replace(
                '    if [ ! -f "$resume" ]; then printf "fixture-native-session\\n" > "$resume"; fi\n',
                '    if [ -f "$0.crash-before-session" ]; then printf "failed\\n" > "$log"; exit 9; fi\n'
                '    if [ ! -f "$resume" ]; then printf "fixture-native-session\\n" > "$resume"; fi\n',
                1,
            )
        )
        crash.touch()
        try:
            failed, reports = self.push()
        finally:
            crash.unlink()
        self.assertNotEqual(failed.returncode, 0)
        run = self.fixture.latest()
        (entry,) = resumelib.active_entries(run)
        self.assertFalse(Path(entry["resume_state"]).exists())
        result = json.loads((reports / run.name / "ci-result.json").read_text())
        self.assertEqual((result["failure"], result["resume"]), ("error", None))
        self.assertIn("No unfinished conversation is available", failed.stdout)
        self.assertNotIn("**Resume run ID**", (reports / "summary.md").read_text())

        resumed, _ = self.dispatch_resume(run.name)
        self.assertEqual(resumed.returncode, 1)
        self.assertIn("has no saved resume command", resumed.stderr)

        (run / "ci-result.json").unlink()  # The runner can stop before the result is written.
        resumed, _ = self.dispatch_resume(run.name)
        self.assertEqual(resumed.returncode, 1)
        self.assertIn("has no saved resume checkpoint", resumed.stderr)
        self.assertFalse((run / "ci-result.json").exists())
        self.assertEqual(self.calls(), 1)

    def test_dispatch_resume_can_stop_again_without_advancing_baseline(self) -> None:
        run = self.fail_github_check()
        baseline = (self.ci / "current").resolve()
        runs = sorted((self.ci / "runs").iterdir())
        Path(f"{self.fixture.adapter}.fail").touch()
        result, reports = self.dispatch_resume(run.name)
        self.assertNotEqual(result.returncode, 0)
        saved = json.loads((reports / run.name / "ci-result.json").read_text())
        self.assertEqual(saved["run_id"], run.name)
        self.assertFalse(saved["complete"])
        self.assertIn(f"--run-id={run.name}", saved["resume"])
        self.assertEqual((self.ci / "current").resolve(), baseline)
        self.assertEqual(sorted((self.ci / "runs").iterdir()), runs)
        self.assertEqual(self.calls(), 2)

    def test_dispatch_rejects_incompatible_resume_requests(self) -> None:
        run = self.fail_github_check()
        baseline = (self.ci / "current").resolve()
        runs = sorted((self.ci / "runs").iterdir())
        for run_id, options, error in (
            ("../outside", (), "valid Specular run ID"),
            ("does-not-exist", (), "no saved inputs"),
            (run.name, ("--branch=unrelated",), "tracks another repository/branch"),
            (run.name, ("--force",), "cannot be combined"),
            (run.name, ("--revision=HEAD",), "cannot be combined"),
            (run.name, ("--model=other",), "cannot be combined"),
        ):
            with self.subTest(run_id=run_id, options=options):
                result, reports = self.dispatch_resume(run_id, *options)
                self.assertEqual(result.returncode, 1)
                self.assertIn(error, (reports / "summary.md").read_text())
        scheduled, _ = self.event("schedule", {}, f"--resume-run-id={run.name}", model=None)
        self.assertEqual(scheduled.returncode, 1)
        self.assertIn("only available for a manual dispatch", scheduled.stderr)
        wrong_repository, _ = self.event(
            "workflow_dispatch",
            {"repository": {"full_name": "another/project"}},
            f"--resume-run-id={run.name}",
            model=None,
            extra_env={"GITHUB_REPOSITORY": "another/project"},
        )
        self.assertEqual(wrong_repository.returncode, 1)
        self.assertIn("tracks another repository/branch", wrong_repository.stderr)
        no_command = run / "ci-result.json"
        no_command.write_text(json.dumps({**json.loads(no_command.read_text()), "resume": None}))
        unresumable, _ = self.dispatch_resume(run.name)
        self.assertEqual(unresumable.returncode, 1)
        self.assertIn("has no saved resume command", unresumable.stderr)
        self.assertEqual(self.calls(), 1)
        self.assertEqual((self.ci / "current").resolve(), baseline)
        self.assertEqual(sorted((self.ci / "runs").iterdir()), runs)

    def test_dispatch_resume_rejects_completed_runs_and_stale_baselines(self) -> None:
        failed_run = self.fail_github_check()
        self.fixture.change_source("new update\n")
        advance, _ = self.push()
        self.assertEqual(advance.returncode, 0, advance.stdout + advance.stderr)
        completed_run = self.fixture.latest()
        for run, error in ((failed_run, "current model advanced"), (completed_run, "already complete")):
            with self.subTest(run=run.name):
                result, _ = self.dispatch_resume(run.name)
                self.assertEqual(result.returncode, 1)
                self.assertIn(error, result.stderr)
        self.assertEqual(self.calls(), 2)

    def test_failed_update_is_included_in_the_next_successful_cumulative_diff(self) -> None:
        self.fixture.change_source("B change\n")
        earlier = self.fixture.git("rev-parse", "HEAD")
        original = (self.ci / "current").resolve()
        fail = Path(str(self.fixture.adapter) + ".fail")
        fail.touch()
        result, _ = self.push()
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual((self.ci / "current").resolve(), original)
        fail.unlink()
        (self.source / "another-module.txt").write_text("C addition\n")
        self.fixture.commit("C")
        result, _ = self.push()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        diff = (self.fixture.latest() / "source.diff").read_text()
        self.assertIn("-initial\n+B change", diff)
        self.assertIn("+C addition", diff)
        latest = (self.ci / "current").resolve()
        result, reports = self.push(earlier)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("no separate check for this event", (reports / "summary.md").read_text())
        self.assertEqual((self.ci / "current").resolve(), latest)
        self.assertEqual(self.calls(), 2)

    def test_failed_check_reports_its_failure_category_and_resume_command(self) -> None:
        self.fixture.change_source("B\n")
        self.fixture.interrupt_incremental((75, 9))
        result, reports = self.push()
        self.assertEqual(result.returncode, 75, result.stdout + result.stderr)
        run = self.fixture.latest()
        resume = f"specular run --ci-dir={self.ci} --run-id={run.name}"
        attempts = list((self.ci / ".github-ci/attempts").glob("*.json"))
        self.assertEqual(len(attempts), 1)
        attempt = json.loads(attempts[0].read_text())
        self.assertEqual(
            {key: attempt[key] for key in ("status", "complete", "exit_code", "failure", "reason", "resume")},
            {
                "status": "failed",
                "complete": False,
                "exit_code": 75,
                "failure": "provider",
                "reason": "rate_limit",
                "resume": resume,
            },
        )
        summary = (reports / "summary.md").read_text()
        self.assertIn("| failed (provider: rate_limit) | - |", summary)
        # The rate-limited Agent reported no token usage, so only its runtime is known.
        self.assertRegex(summary, rf"\| failed \(provider: rate_limit\) \| - \| {run.name} \| \d+s \(incomplete\) \|")
        self.assertIn(f"<code>{resume}</code>", summary)
        exported = json.loads((reports / run.name / "ci-result.json").read_text())
        self.assertEqual((exported["complete"], exported["failure"]), (False, "provider"))
        self.assertIs(exported["usage"]["complete"], False)
        self.assertGreater(exported["usage"]["runtime_seconds"], 0)
        self.assertIsNone(exported["usage"]["cost_usd"])

        result, reports = self.push()
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(self.calls(), 1)
        summary = (reports / "summary.md").read_text()
        self.assertIn("already attempted (failed) (provider: rate_limit)", summary)
        self.assertRegex(
            summary, rf"\| already attempted \(failed\) \(provider: rate_limit\) \| - \| {run.name} \| - \|"
        )
        self.assertIn(f"<code>{resume}</code>", summary)

        # A manual resume on the runner changes the outcome without a new attempt record.
        resumed = self.fixture.run_ci(f"--run-id={run.name}")
        self.assertEqual(resumed.returncode, 9, resumed.stdout + resumed.stderr)
        result, reports = self.push()
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(self.calls(), 2)
        summary = (reports / "summary.md").read_text()
        self.assertIn("already attempted (failed) (incomplete) |", summary)
        self.assertNotIn("rate_limit", summary)
        self.assertIn(f"<code>{resume}</code>", summary)

    def test_completed_check_exports_its_result_record(self) -> None:
        self.fixture.change_source("B\n")
        result, reports = self.push()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        run = self.fixture.latest()
        exported = json.loads((reports / run.name / "ci-result.json").read_text())
        self.assertEqual((exported["complete"], exported["verdict"]), (True, "PASS"))
        self.assertEqual(
            {key: exported["usage"][key] for key in ("complete", "total_tokens", "cached_input_tokens", "cost_usd")},
            {"complete": True, "total_tokens": 150, "cached_input_tokens": 50, "cost_usd": 0.01},
        )
        summary = (reports / "summary.md").read_text()
        self.assertRegex(summary, rf"\| checked \| PASS \| {run.name} \| \d+s, \$0\.01 \|")
        self.assertNotIn("Resume an unfinished check", summary)

    def test_failure_is_not_retried_by_schedule_but_manual_force_can_rerun(self) -> None:
        self.fixture.change_source("B\n")
        previous = (self.ci / "current").resolve()
        fail = Path(str(self.fixture.adapter) + ".fail")
        fail.touch()
        result, _ = self.push()
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual((self.ci / "current").resolve(), previous)
        # A stray completion file is not a successfully published result.
        (self.fixture.latest() / "ci-result.json").write_text(
            json.dumps({"complete": True, "candidate": False, "snapshot": previous.relative_to(self.ci).as_posix()})
        )
        fail.unlink()
        for name, payload in (
            ("push", {"ref": "refs/heads/trunk", "after": self.fixture.git("rev-parse", "HEAD")}),
            ("schedule", {}),
        ):
            result, _ = self.event(name, payload)
            self.assertNotEqual(result.returncode, 0)
        self.assertEqual(self.calls(), 1)
        result, _ = self.event("workflow_dispatch", {}, "--force")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.calls(), 2)

    def test_external_fork_is_skipped_without_running_or_changing_ci_state(self) -> None:
        before = set(self.ci.iterdir())
        result, reports = self.event(
            "pull_request_target",
            {
                "number": 9,
                "action": "opened",
                "pull_request": {
                    "head": {"sha": "a" * 40, "repo": {"full_name": "external/project"}},
                    "base": {"ref": "trunk"},
                },
            },
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.calls(), 0)
        self.assertEqual(set(self.ci.iterdir()), before)
        self.assertTrue((reports / "summary.md").is_file())

    def test_schedule_and_manual_dispatch_reuse_completed_current_result(self) -> None:
        self.fixture.change_source("B\n")
        for name in ("schedule", "workflow_dispatch", "schedule"):
            result, _ = self.event(name, {})
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.calls(), 1)

    def test_manual_revision_selects_a_specific_new_commit(self) -> None:
        self.fixture.change_source("B\n")
        selected = self.fixture.git("rev-parse", "HEAD")
        self.fixture.change_source("C\n")
        result, _ = self.event("workflow_dispatch", {}, f"--revision={selected}")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(CIStore(self.ci).current()["source_commit"], selected)
