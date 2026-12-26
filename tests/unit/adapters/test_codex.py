"""Behavior tests for the Codex adapter (codex.sh)."""

from __future__ import annotations

import json
import os
import shlex
import stat
import sys
import time
from pathlib import Path

from .harness import (
    CODEX_SH,
    AdapterCase,
    AdapterRun,
    failing_sink,
)


class CodexAdapter(AdapterCase):
    CMD = ["bash", str(CODEX_SH)]

    def invoke(self, flags: list[str], *, env_extra: dict[str, str] | None = None) -> AdapterRun:
        # record_extra=True captures the fake codex's stdin: the adapter feeds the
        # prompt via stdin (not argv) to stay under MAX_ARG_STRLEN, so the prompt
        # must show up there, not in argv.
        fixture = "\n".join(
            [
                json.dumps(
                    {
                        "type": "thread.started",
                        "thread_id": "019f0000-0000-7000-8000-000000000000",
                    }
                ),
                json.dumps(
                    {
                        "type": "item.completed",
                        "item": {"type": "agent_message", "text": "codex ran"},
                    }
                ),
                json.dumps({"type": "turn.completed", "usage": {}}),
            ]
        )
        return self.run_adapter(
            self.CMD, flags, fake_name="codex", fixture_text=fixture, record_extra=True, env_extra=env_extra
        )

    def base_flags(self, base: Path) -> list[str]:
        return [self.with_prompt_file(base), f"--log={base}/out.log", "--max-turns=0"]

    def test_stop_hook_uses_the_selected_python(self) -> None:
        base = self.sandbox()
        python = base / "the user's python"
        python.symlink_to(sys.executable)
        cli = base / "codex"
        cli.write_text(
            "#!/bin/sh\ncp .codex/hooks.json captured.json\n"
            """echo '{"type":"turn.completed","usage":{}}'\n"""
        )
        cli.chmod(0o755)
        result = self.run_adapter(
            self.CMD,
            self.base_flags(base),
            fake_name="codex",
            fixture_text="",
            run_dir=base,
            with_fake=False,
            env_extra={
                "PATH": f"{base}:/usr/bin:/bin",
                "SPECULAR_PYTHON": str(python),
                "SPECULAR_WORK_DIR": str(base),
                "SPECULAR_PHASE": "code_analysis",
            },
        )
        hook = json.loads((base / "captured.json").read_text())["hooks"]["Stop"][0]["hooks"][0]
        self.assertEqual(shlex.split(hook["command"])[0], str(python), result["stderr"])
        self.assertFalse((base / ".codex/hooks.json").exists())

    def test_failed_cli_reports_the_last_log_lines_on_stderr(self) -> None:
        # Not logged in, an unknown model and similar failures otherwise reach only the phase log.
        # A message of several lines is shown whole, and at most the last ten lines of the log.
        started = json.dumps({"type": "thread.started", "thread_id": "019f0000-0000-7000-8000-000000000000"})
        body = ["unexpected status 400 Bad Request: {", '  "error": {', '    "message": "Invalid request"', "}"]
        for output, count, first in (
            (["Error: Not logged in."], 1, "adapter error: Error: Not logged in."),
            (body, 4, "unexpected status 400 Bad Request: {"),
            ([f"line {n}" for n in range(1, 13)], 10, "line 3"),
        ):
            with self.subTest(first):
                base = self.sandbox()
                r = self.run_adapter(
                    self.CMD,
                    self.base_flags(base),
                    fake_name="codex",
                    fixture_text="\n".join([started, *output]),
                    env_extra={"ADAPTER_EXIT_CODE": "3"},
                )
                self.assertEqual(r["returncode"], 3, r["stderr"])
                shown = self.assert_log_tail_reported(r, "codex", base / "out.log")
                self.assertEqual((len(shown), shown[0]), (count, first))

    def test_log_lines_are_not_reported_for_a_success_or_a_rate_limit(self) -> None:
        base = self.sandbox()
        succeeded = self.invoke(self.base_flags(base))
        self.assertEqual(succeeded["returncode"], 0, succeeded["stderr"])
        rate_limited = self.invoke(self.base_flags(base), env_extra={"ADAPTER_EXIT_CODE": "75"})
        self.assertEqual(rate_limited["returncode"], 75, rate_limited["stderr"])
        for r in (succeeded, rate_limited):
            self.assertNotIn("CLI exited with status", r["stderr"])

    def test_command_construction(self) -> None:
        base = self.sandbox()
        r = self.invoke(self.base_flags(base))
        self.assertEqual(r["returncode"], 0)
        # The CLI transcript stays in out.log; Codex writes the final assistant
        # response to a distinct sidecar for blocking confirmation turns.
        self.assertEqual(
            r["argv"],
            [
                "exec",
                "--dangerously-bypass-approvals-and-sandbox",
                "--output-last-message",
                str(base / "out.last-message.txt"),
                "-c",
                "tool_output_token_limit=10000",
                "--json",
                "-",
            ],
        )
        self.assertEqual(r["stdin"], "the prompt")

    def test_tlc_preserves_resolved_code_mode_state(self) -> None:
        for enabled in ("true", "false"):
            with self.subTest(enabled=enabled):
                base = self.sandbox()
                result = self.invoke(
                    self.base_flags(base),
                    env_extra={
                        "SPECULAR_TLC_TOOL_CODEX": '{command="python3"}',
                        "CODEX_FEATURES_TEXT": f"code_mode_host stable true\ncode_mode under development {enabled}\n",
                    },
                )
                self.assertEqual(result["returncode"], 0, result["stderr"])
                self.assertIn(f"features.code_mode.enabled={enabled}", result["argv"])
                self.assertIn('features.code_mode.direct_only_tool_namespaces=["mcp__specular_tlc"]', result["argv"])
                self.assertEqual(result["stdin"], "the prompt")

    def test_tlc_does_not_guess_an_unreadable_code_mode_state(self) -> None:
        for features, code in (("", "0"), ("code_mode unknown maybe", "0"), ("code_mode stable true", "1")):
            with self.subTest(features=features, code=code):
                base = self.sandbox()
                result = self.invoke(
                    self.base_flags(base),
                    env_extra={
                        "SPECULAR_TLC_TOOL_CODEX": '{command="python3"}',
                        "CODEX_FEATURES_TEXT": features,
                        "CODEX_FEATURES_EXIT": code,
                    },
                )
                self.assertEqual(result["returncode"], 1)
                self.assertIn("Code Mode state", result["stderr"])
                self.assertEqual(result["argv"], [])

    def test_tlc_reads_code_mode_through_the_session_sandbox(self) -> None:
        base = self.sandbox()
        bindir = base / "bin"
        bindir.mkdir()
        node = bindir / "node"
        node.write_text(
            "#!/usr/bin/env bash\n"
            'printf "%s\\n" "$*" >> "$SANDBOX_CALLS"\n'
            'while [[ "$1" != "--" ]]; do shift; done\n'
            "shift\n"
            'export CODEX_FEATURES_TEXT="code_mode under development true"\n'
            'exec "$@"\n'
        )
        node.chmod(0o755)
        result = self.run_adapter(
            self.CMD,
            self.base_flags(base),
            fake_name="codex",
            fixture_text='{"type":"turn.completed","usage":{}}',
            env_extra={
                "SPECULAR_TLC_TOOL_CODEX": '{command="python3"}',
                "SPECULAR_SANDBOX": "on",
                "SPECULAR_SANDBOX_BACKEND": str(base / "backend.mjs"),
                "SANDBOX_CALLS": str(base / "sandbox-calls.txt"),
                "CODEX_FEATURES_TEXT": "code_mode under development false",
            },
            run_dir=base,
        )
        self.assertEqual(result["returncode"], 0, result["stderr"])
        self.assertIn("features.code_mode.enabled=true", result["argv"])
        calls = (base / "sandbox-calls.txt").read_text().splitlines()
        self.assertEqual(len(calls), 2)
        self.assertTrue(calls[0].endswith("codex features list"))

    def test_sandbox_on_is_read_in_any_letter_case(self) -> None:
        # utils/sandbox.py reads the value in any letter case when it decides whether
        # to warn that an agent runs without the sandbox, so the adapter must agree.
        for value, sandboxed in (("on", True), ("ON", True), ("On", True), ("off", False), (None, False)):
            with self.subTest(sandbox=value):
                base = self.sandbox()
                bindir = base / "bin"
                bindir.mkdir()
                node = bindir / "node"
                node.write_text(
                    "#!/usr/bin/env bash\n"
                    'printf "%s\\n" "$*" >> "$SANDBOX_CALLS"\n'
                    'while [[ "$1" != "--" ]]; do shift; done\n'
                    "shift\n"
                    'exec "$@"\n'
                )
                node.chmod(0o755)
                calls_file = base / "sandbox-calls.txt"
                env = {"SPECULAR_SANDBOX_BACKEND": str(base / "backend.mjs"), "SANDBOX_CALLS": str(calls_file)}
                if value is not None:
                    env["SPECULAR_SANDBOX"] = value
                result = self.run_adapter(
                    self.CMD,
                    self.base_flags(base),
                    fake_name="codex",
                    fixture_text='{"type":"turn.completed","usage":{}}',
                    env_extra=env,
                    run_dir=base,
                )
                self.assertEqual(result["returncode"], 0, result["stderr"])
                self.assertIn("exec", result["argv"])  # codex ran either way
                calls = calls_file.read_text().splitlines() if calls_file.exists() else []
                wrapped = [call for call in calls if call.startswith(str(base / "backend.mjs"))]
                self.assertEqual(bool(wrapped), sandboxed, calls)

    def _run_sandboxed(self, base: Path, env: dict[str, str]) -> tuple[AdapterRun, list[str]]:
        bindir = base / "bin"
        bindir.mkdir(exist_ok=True)
        node = bindir / "node"
        node.write_text(
            "#!/usr/bin/env bash\n"
            ': > "$SANDBOX_ARGV"\n'
            'while [[ "$1" != "--" ]]; do printf "%s\\n" "$1" >> "$SANDBOX_ARGV"; shift; done\n'
            "shift\n"
            'exec "$@"\n'
        )
        node.chmod(0o755)
        sandbox_argv = base / "sandbox-argv.txt"
        result = self.run_adapter(
            self.CMD,
            self.base_flags(base),
            fake_name="codex",
            fixture_text='{"type":"turn.completed","usage":{}}',
            env_extra={
                "SPECULAR_SANDBOX_BACKEND": str(base / "backend.mjs"),
                "SANDBOX_ARGV": str(sandbox_argv),
                **env,
            },
            run_dir=base,
        )
        return result, sandbox_argv.read_text().splitlines() if sandbox_argv.exists() else []

    def test_sandbox_lets_codex_write_only_its_sessions_and_state(self) -> None:
        for codex_home in ("default", "set"):
            with self.subTest(codex_home=codex_home):
                base = self.sandbox()
                home = base / ".codex" if codex_home == "default" else base / "custom-codex-home"
                env = {"SPECULAR_SANDBOX": "on"}
                if codex_home == "set":
                    env["CODEX_HOME"] = str(home)
                result, sandbox_argv = self._run_sandboxed(base, env)
                self.assertEqual(result["returncode"], 0, result["stderr"])
                writes = [sandbox_argv[i + 1] for i, arg in enumerate(sandbox_argv) if arg == "--write"]
                home = home.resolve()
                state = home / "specular-sandbox-state"
                self.assertEqual(
                    writes,
                    [
                        str(home / "sessions"),
                        str(home / "thread-writer-locks"),
                        str(home / "installation_id"),
                        str(state),
                    ],
                )
                for path in writes:
                    self.assertTrue(Path(path).exists(), path)
                self.assertIn(f"sqlite_home={state}", result["argv"])
                self.assertEqual(result["argv"][result["argv"].index(f"sqlite_home={state}") - 1], "-c")

    def test_sandbox_grants_codex_state_by_its_real_path(self) -> None:
        base = self.sandbox()
        real = base / "dotfiles" / "codex"
        real.mkdir(parents=True)
        (real / "installation_id").write_text("existing-id\n")
        (base / "codex-link").symlink_to(real)
        real = real.resolve()
        result, sandbox_argv = self._run_sandboxed(
            base, {"SPECULAR_SANDBOX": "on", "CODEX_HOME": str(base / "codex-link")}
        )
        self.assertEqual(result["returncode"], 0, result["stderr"])
        writes = [sandbox_argv[i + 1] for i, arg in enumerate(sandbox_argv) if arg == "--write"]
        self.assertEqual(
            writes,
            [
                str(real / "sessions"),
                str(real / "thread-writer-locks"),
                str(real / "installation_id"),
                str(real / "specular-sandbox-state"),
            ],
        )
        self.assertEqual((real / "installation_id").read_text(), "existing-id\n")

    def test_sandbox_off_leaves_codex_state_alone(self) -> None:
        base = self.sandbox()
        result, sandbox_argv = self._run_sandboxed(base, {"SPECULAR_SANDBOX": "off"})
        self.assertEqual(result["returncode"], 0, result["stderr"])
        self.assertEqual(sandbox_argv, [])
        self.assertFalse(any(arg.startswith("sqlite_home=") for arg in result["argv"]), result["argv"])
        self.assertFalse((base / ".codex").exists())

    def test_sandbox_fails_before_launch_when_codex_state_cannot_be_made(self) -> None:
        base = self.sandbox()
        (base / ".codex").mkdir()
        (base / ".codex" / "sessions").write_text("not a directory\n")
        result, sandbox_argv = self._run_sandboxed(base, {"SPECULAR_SANDBOX": "on"})
        self.assertEqual(result["returncode"], 1)
        self.assertIn("cannot prepare", result["stderr"])
        self.assertEqual(result["argv"], [])
        self.assertEqual(sandbox_argv, [])

    def test_stop_gate_reset_uses_worker_scope(self) -> None:
        base = self.sandbox()
        target = base / "target"
        gate_scope = base / "finding"
        for path in (target, gate_scope):
            state = path / ".stop-gate"
            state.mkdir(parents=True)
            (state / "blocks").write_text("3\n")

        r = self.invoke(
            self.base_flags(base),
            env_extra={
                "SPECULAR_PHASE": "bug_confirmation_turn",
                "SPECULAR_WORK_DIR": str(target),
                "SPECULAR_STOP_GATE_WORK_DIR": str(gate_scope),
            },
        )

        self.assertEqual(r["returncode"], 0, r["stderr"])
        self.assertTrue((target / ".stop-gate" / "blocks").is_file())
        self.assertFalse((gate_scope / ".stop-gate" / "blocks").exists())

    def test_stop_gate_off_in_any_letter_case(self) -> None:
        for value, armed in (("off", False), ("OFF", False), ("Off", False), ("on", True), ("", True)):
            with self.subTest(value=value):
                base = self.sandbox()
                bindir = base / "bin"
                bindir.mkdir()
                python3 = bindir / "python3"
                python3.write_text(f'#!/usr/bin/env bash\nexec "{sys.executable}" "$@"\n')
                python3.chmod(0o755)
                work = base / "work"
                (work / ".stop-gate").mkdir(parents=True)
                (work / ".stop-gate" / "blocks").write_text("3\n")
                r = self.run_adapter(
                    self.CMD,
                    self.base_flags(base),
                    fake_name="codex",
                    fixture_text='{"type":"turn.completed","usage":{}}',
                    env_extra={"SPECULAR_PHASE": "main", "SPECULAR_WORK_DIR": str(work), "SPECULAR_STOP_GATE": value},
                    run_dir=base,
                )
                self.assertEqual(r["returncode"], 0, r["stderr"])
                self.assertEqual((work / ".stop-gate" / "blocks").exists(), not armed)
                self.assertFalse((base / ".codex").exists())

    def test_invalid_switch_value_stops_before_codex_runs(self) -> None:
        for name, value in (("SPECULAR_SANDBOX", "1"), ("SPECULAR_STOP_GATE", "0"), ("SPECULAR_RULES", "true")):
            with self.subTest(name=name, value=value):
                base = self.sandbox()
                r = self.invoke(self.base_flags(base), env_extra={name: value})
                self.assertEqual(r["returncode"], 1)
                self.assertIn(f"{name} must be on or off, not '{value}'.", r["stderr"])
                self.assertEqual(r["argv"], [])
                self.assertFalse((base / ".codex").exists())

    def test_prompt_from_file_is_read(self) -> None:
        base = self.sandbox()
        r = self.invoke([self.with_prompt_file(base, "codex task\n"), f"--log={base}/out.log", "--max-turns=0"])
        # prompt is delivered via stdin, not argv (argv ends with the '-' sentinel)
        self.assertEqual(r["argv"][-1], "-")
        self.assertEqual(r["stdin"], "codex task")

    def test_output_redirected_to_log(self) -> None:
        base = self.sandbox()
        self.invoke(self.base_flags(base))
        self.assertEqual((base / "out.log").read_text(), "codex ran\n")

    def test_non_log_suffix_preserved_in_last_message_path(self) -> None:
        base = self.sandbox()
        log = base / "out.output"
        r = self.invoke([self.with_prompt_file(base), f"--log={log}", "--max-turns=0"])
        output_flag = r["argv"].index("--output-last-message")
        self.assertEqual(r["argv"][output_flag + 1], str(log) + ".last-message.txt")

    def test_specular_activity_uses_json_stream(self) -> None:
        base = self.sandbox()
        activity = base / "out.activity.jsonl"
        fixture = "\n".join(
            [
                json.dumps(
                    {
                        "type": "item.started",
                        "item": {"type": "command_execution", "command": "/bin/bash -lc pwd"},
                    }
                ),
                json.dumps(
                    {
                        "type": "item.completed",
                        "item": {"type": "agent_message", "text": "done"},
                    }
                ),
            ]
        )
        r = self.run_adapter(
            self.CMD,
            self.base_flags(base),
            fake_name="codex",
            fixture_text=fixture,
            env_extra={"SPECULAR_ACTIVITY_LOG": str(activity)},
            record_extra=True,
        )
        self.assertEqual(r["returncode"], 0, r["stderr"])
        self.assertEqual(
            r["argv"],
            [
                "exec",
                "--dangerously-bypass-approvals-and-sandbox",
                "--output-last-message",
                str(base / "out.last-message.txt"),
                "-c",
                "tool_output_token_limit=10000",
                "--json",
                "-",
            ],
        )
        self.assertEqual(r["stdin"], "the prompt")
        self.assertEqual(activity.read_text(), fixture)
        self.assertEqual((base / "out.log").read_text(), "running pwd\ndone\n")

    def test_resume_state_forces_hidden_json_stream_and_captures_exact_id(self) -> None:
        base = self.sandbox()
        state = base / "resume.json"
        session_id = "019f0000-0000-7000-8000-000000000001"
        fixture = "\n".join(
            [
                json.dumps({"type": "thread.started", "thread_id": session_id}),
                json.dumps({"type": "turn.completed", "usage": {}}),
            ]
        )
        r = self.run_adapter(
            self.CMD,
            [*self.base_flags(base), f"--resume-state={state}"],
            fake_name="codex",
            fixture_text=fixture,
            env_extra={"TMPDIR": str(base)},
            record_extra=True,
            run_dir=base,
        )
        self.assertEqual(r["returncode"], 0, r["stderr"])
        self.assertEqual(r["argv"][-2:], ["--json", "-"])
        self.assertNotIn("resume", r["argv"])
        self.assertEqual(
            json.loads(state.read_text()),
            {
                "version": 1,
                "adapter": "codex",
                "session_id": session_id,
                "cwd": str(base),
                "model": "",
                "effort": "",
            },
        )
        usage = json.loads((base / "out.usage.json").read_text())
        self.assertEqual(usage["session_id"], session_id)
        self.assertEqual(list(base.glob("specular-codex-activity-*.jsonl")), [])

    def test_resume_plumbing_environment_is_stripped_before_spawn(self) -> None:
        base = self.sandbox()
        result = self.invoke(
            self.base_flags(base),
            env_extra={
                "SPECULAR_RESUME_STATE": "/ambient/state",
                "SPECULAR_RESUME_MODEL": "ambient-model",
                "SPECULAR_RESUME_EFFORT": "ambient-effort",
            },
        )
        self.assertEqual(result["resumeenv"], "<unset>|<unset>|<unset>")

    def test_resume_uses_exact_id_and_only_continuation_prompt(self) -> None:
        base = self.sandbox()
        state = base / "resume.json"
        session_id = "019f0000-0000-7000-8000-000000000002"
        state.write_text(
            json.dumps(
                {
                    "version": 1,
                    "adapter": "codex",
                    "session_id": session_id,
                    "cwd": str(base),
                    "model": "gpt-5.5",
                    "effort": "high",
                }
            )
        )
        fixture = "\n".join(
            [
                json.dumps({"type": "thread.started", "thread_id": session_id}),
                json.dumps({"type": "turn.completed", "usage": {}}),
            ]
        )
        flags = [
            self.with_prompt_file(base, "continue only\n"),
            f"--log={base}/out.log",
            "--max-turns=0",
            "--model=gpt-5.5",
            "--effort=high",
            f"--resume-state={state}",
        ]
        r = self.run_adapter(
            self.CMD,
            flags,
            fake_name="codex",
            fixture_text=fixture,
            env_extra={"TMPDIR": str(base)},
            record_extra=True,
            run_dir=base,
        )
        self.assertEqual(r["returncode"], 0, r["stderr"])
        self.assertEqual(
            r["argv"],
            [
                "exec",
                "--dangerously-bypass-approvals-and-sandbox",
                "--output-last-message",
                str(base / "out.last-message.txt"),
                "-c",
                "tool_output_token_limit=10000",
                "-m",
                "gpt-5.5",
                "-c",
                "model_reasoning_effort=high",
                "resume",
                session_id,
                "--json",
                "-",
            ],
        )
        self.assertNotIn("--last", r["argv"])
        self.assertEqual(r["stdin"], "continue only")
        self.assertEqual(json.loads((base / "out.usage.json").read_text())["session_id"], session_id)
        self.assertEqual(list(base.glob("specular-codex-activity-*.jsonl")), [])

    def test_resume_state_mismatch_fails_before_launch(self) -> None:
        base = self.sandbox()
        state = base / "resume.json"
        state.write_text(
            json.dumps(
                {
                    "version": 1,
                    "adapter": "codex",
                    "session_id": "019f0000-0000-7000-8000-000000000003",
                    "cwd": str(base),
                    "model": "old-model",
                    "effort": "",
                }
            )
        )
        r = self.run_adapter(
            self.CMD,
            [*self.base_flags(base), "--model=new-model", f"--resume-state={state}"],
            fake_name="codex",
            fixture_text="unused",
            record_extra=True,
            run_dir=base,
        )
        self.assertEqual(r["returncode"], 1)
        self.assertIn("invalid or incompatible resume state", r["stderr"])
        self.assertEqual(r["argv"], [])

    def codex_home_with_profile(self, base: Path, name: str = "glm") -> Path:
        codex_home = base / "codex-home"
        codex_home.mkdir()
        (codex_home / f"{name}.config.toml").write_text('model = "glm-5.3"\n')
        return codex_home

    def test_codex_profile_forwarded_as_profile_flag(self) -> None:
        base = self.sandbox()
        codex_home = self.codex_home_with_profile(base)
        r = self.invoke(
            self.base_flags(base) + ["--model=glm-5.3", "--codex-profile=glm"],
            env_extra={"CODEX_HOME": str(codex_home)},
        )
        self.assertEqual(r["returncode"], 0, r["stderr"])
        self.assertEqual(
            r["argv"],
            [
                "exec",
                "--dangerously-bypass-approvals-and-sandbox",
                "--output-last-message",
                str(base / "out.last-message.txt"),
                "-c",
                "tool_output_token_limit=10000",
                "-m",
                "glm-5.3",
                "-p",
                "glm",
                "--json",
                "-",
            ],
        )

    def test_codex_profile_requires_existing_profile_file(self) -> None:
        base = self.sandbox()
        codex_home = self.codex_home_with_profile(base, "other")
        for value, message in (
            ("glm", "Codex profile file not found"),
            ("", "--codex-profile requires a profile name"),
            ("../glm", "--codex-profile requires a profile name"),
        ):
            with self.subTest(value=value):
                r = self.invoke(
                    self.base_flags(base) + [f"--codex-profile={value}"],
                    env_extra={"CODEX_HOME": str(codex_home)},
                )
                self.assertEqual(r["returncode"], 1)
                self.assertIn(message, r["stderr"])
                self.assertEqual(r["argv"], [])

    def test_codex_profile_binds_resume_state(self) -> None:
        base = self.sandbox()
        codex_home = self.codex_home_with_profile(base)
        state = base / "resume.json"
        session_id = "019f0000-0000-7000-8000-000000000020"
        fixture = "\n".join(
            [
                json.dumps({"type": "thread.started", "thread_id": session_id}),
                json.dumps({"type": "turn.completed", "usage": {}}),
            ]
        )
        flags = [*self.base_flags(base), "--codex-profile=glm", f"--resume-state={state}"]
        env = {"TMPDIR": str(base), "CODEX_HOME": str(codex_home)}
        r = self.run_adapter(
            self.CMD, flags, fake_name="codex", fixture_text=fixture, env_extra=env, record_extra=True, run_dir=base
        )
        self.assertEqual(r["returncode"], 0, r["stderr"])
        self.assertEqual(json.loads(state.read_text())["codex_profile"], "glm")

        # The same profile resumes the exact session; dropping it is incompatible.
        r = self.run_adapter(
            self.CMD, flags, fake_name="codex", fixture_text=fixture, env_extra=env, record_extra=True, run_dir=base
        )
        self.assertEqual(r["returncode"], 0, r["stderr"])
        self.assertEqual(r["argv"][-6:], ["-p", "glm", "resume", session_id, "--json", "-"])
        r = self.run_adapter(
            self.CMD,
            [*self.base_flags(base), f"--resume-state={state}"],
            fake_name="codex",
            fixture_text="unused",
            env_extra=env,
            record_extra=True,
            run_dir=base,
        )
        self.assertEqual(r["returncode"], 1)
        self.assertIn("invalid or incompatible resume state", r["stderr"])

    def test_stream_session_change_is_fail_closed_before_native_rate_limit(self) -> None:
        base = self.sandbox()
        state = base / "resume.json"
        original_id = "019f0000-0000-7000-8000-000000000010"
        changed_id = "019f0000-0000-7000-8000-000000000011"
        state.write_text(
            json.dumps(
                {
                    "version": 1,
                    "adapter": "codex",
                    "session_id": original_id,
                    "cwd": str(base),
                    "model": "",
                    "effort": "",
                }
            )
        )
        fixture = "\n".join(
            [
                json.dumps({"type": "thread.started", "thread_id": changed_id}),
                json.dumps(
                    {
                        "type": "turn.failed",
                        "error": {"code": "rate_limit_exceeded", "message": "Too many requests"},
                    }
                ),
            ]
        )
        result = self.run_adapter(
            self.CMD,
            [*self.base_flags(base), f"--resume-state={state}"],
            fake_name="codex",
            fixture_text=fixture,
            env_extra={"ADAPTER_EXIT_CODE": "75", "TMPDIR": str(base)},
            record_extra=True,
            run_dir=base,
        )
        self.assertEqual(result["returncode"], 79, result["stderr"])
        self.assertIn("changed session ID", result["stderr"])
        self.assertEqual(json.loads(state.read_text())["session_id"], original_id)

    def test_session_change_on_resume_stops_the_cli_at_once(self) -> None:
        base = self.sandbox()
        state = base / "resume.json"
        original_id = "019f0000-0000-7000-8000-000000000010"
        changed_id = "019f0000-0000-7000-8000-000000000011"
        state.write_text(
            json.dumps(
                {
                    "version": 1,
                    "adapter": "codex",
                    "session_id": original_id,
                    "cwd": str(base),
                    "model": "",
                    "effort": "",
                }
            )
        )
        # A new thread on the first event, then work that would outlast the test
        # unless the adapter stops it.
        started = time.monotonic()
        result = self.run_adapter(
            self.CMD,
            [*self.base_flags(base), f"--resume-state={state}"],
            fake_name="codex",
            fixture_text=json.dumps({"type": "thread.started", "thread_id": changed_id}) + "\n",
            env_extra={"ADAPTER_LINGER_SECONDS": "60", "TMPDIR": str(base)},
            timeout=30,
            run_dir=base,
        )
        self.assertLess(time.monotonic() - started, 20)
        self.assertEqual(result["returncode"], 79, result["stderr"])
        self.assertIn("changed session ID", result["stderr"])
        self.assertEqual(json.loads(state.read_text())["session_id"], original_id)

    def test_empty_resume_state_is_rejected(self) -> None:
        base = self.sandbox()
        r = self.run_adapter(
            self.CMD,
            [*self.base_flags(base), "--resume-state="],
            fake_name="codex",
            fixture_text="unused",
            record_extra=True,
            run_dir=base,
        )
        self.assertEqual(r["returncode"], 1)
        self.assertIn("--resume-state requires a path", r["stderr"])
        self.assertEqual(r["argv"], [])

    @staticmethod
    def install_npx_sentinel(base: Path) -> Path:
        sentinel = base / "npx-ran"
        npx = base / "bin" / "npx"
        npx.parent.mkdir()
        npx.write_text("#!/usr/bin/env bash\n" + f"printf x > {json.dumps(str(sentinel))}\n" + "exit 1\n")
        npx.chmod(npx.stat().st_mode | stat.S_IEXEC)
        return sentinel

    def test_resume_usage_uses_last_native_total_without_rollouts(self) -> None:
        base = self.sandbox()
        state = base / "resume.json"
        session = "019f0000-0000-7000-8000-000000000004"
        state.write_text(
            json.dumps(
                {
                    "version": 1,
                    "adapter": "codex",
                    "session_id": session,
                    "cwd": str(base),
                    "model": "gpt-5.5",
                    "effort": "",
                }
            )
        )
        sentinel = self.install_npx_sentinel(base)
        counts = {"input_tokens": 100, "cached_input_tokens": 60, "output_tokens": 15, "reasoning_output_tokens": 10}
        fixture = "\n".join(
            [
                json.dumps({"type": "thread.started", "thread_id": session}),
                json.dumps({"type": "turn.completed", "usage": dict(counts, input_tokens=80)}),
                json.dumps({"type": "turn.completed", "usage": counts}),
            ]
        )
        result = self.run_adapter(
            self.CMD,
            [*self.base_flags(base), "--model=gpt-5.5", f"--resume-state={state}"],
            fake_name="codex",
            fixture_text=fixture,
            env_extra={"SPECULAR_PRICING_AUTO_UPDATE": "off"},
            run_dir=base,
        )
        self.assertEqual(result["returncode"], 0, result["stderr"])
        usage = json.loads((base / "out.usage.json").read_text())
        self.assertEqual(usage["session_id"], session)
        self.assertIsNone(usage["session_file"])
        self.assertEqual(usage["usage"], dict(counts, total_tokens=115))
        self.assertTrue(usage["tokens_complete"])
        self.assertAlmostEqual(usage["total_cost_usd"], (40 * 5 + 60 * 0.5 + 15 * 30) / 1e6)
        self.assertEqual(usage["cost_basis"], "openai-standard-api")
        self.assertTrue(usage["pricing_version"])
        self.assertFalse(sentinel.exists())

    def test_usage_includes_requests_that_compact_the_context(self) -> None:
        base = self.sandbox()
        session = "019f0000-0000-7000-8000-000000000005"
        request = {"input_tokens": 200_000, "cached_input_tokens": 0, "output_tokens": 0, "reasoning_output_tokens": 0}
        record = {"type": "token_usage_record", "payload": {"model": "gpt-5.5", "usage": request}}
        sessions = base / ".codex/sessions/2026/01/01"
        sessions.mkdir(parents=True)
        (sessions / f"rollout-2026-01-01T00-00-00-{session}.jsonl").write_text((json.dumps(record) + "\n") * 3)
        fixture = "\n".join(
            [
                json.dumps({"type": "thread.started", "thread_id": session}),
                json.dumps({"type": "turn.completed", "usage": dict(request, input_tokens=400_000)}),
            ]
        )
        for home in ({}, {"CODEX_HOME": str(base / ".codex")}):
            result = self.run_adapter(
                self.CMD,
                [*self.base_flags(base), "--model=gpt-5.5"],
                fake_name="codex",
                fixture_text=fixture,
                env_extra={"SPECULAR_PRICING_AUTO_UPDATE": "off", **home},
                run_dir=base,
            )
            self.assertEqual(result["returncode"], 0, result["stderr"])
            usage = json.loads((base / "out.usage.json").read_text())
            self.assertEqual(usage["usage"], dict(request, input_tokens=600_000, total_tokens=600_000))
            self.assertAlmostEqual(usage["total_cost_usd"], 3 * 0.2 * 5)
            self.assertTrue(usage["cost_complete"])

    def test_unpriced_turn_keeps_native_tokens_without_cost(self) -> None:
        for flags, cache_write in (
            ([], 0),
            (["--model=unknown"], 0),
            (["--model=gpt-5.5", "--codex-profile=glm"], 0),
            (["--model=gpt-5.5"], 3),
        ):
            with self.subTest(flags=flags, cache_write=cache_write):
                base = self.sandbox()
                sentinel = self.install_npx_sentinel(base)
                counts = {
                    "input_tokens": 100,
                    "cached_input_tokens": 40,
                    "cache_write_input_tokens": cache_write,
                    "output_tokens": 14,
                    "reasoning_output_tokens": 8,
                }
                fixture = "\n".join(
                    [
                        json.dumps({"type": "thread.started", "thread_id": "example"}),
                        json.dumps({"type": "turn.completed", "usage": counts}),
                    ]
                )
                result = self.run_adapter(
                    self.CMD,
                    [*self.base_flags(base), *flags],
                    fake_name="codex",
                    fixture_text=fixture,
                    env_extra={
                        "CODEX_HOME": str(self.codex_home_with_profile(base)),
                        "SPECULAR_PRICING_AUTO_UPDATE": "off",
                    },
                    run_dir=base,
                )
                self.assertEqual(result["returncode"], 0, result["stderr"])
                usage = json.loads((base / "out.usage.json").read_text())
                self.assertEqual(usage["usage"], dict(counts, total_tokens=114))
                self.assertIsNone(usage["total_cost_usd"])
                self.assertTrue(usage["tokens_complete"])
                self.assertFalse(sentinel.exists())

    def test_fresh_usage_skips_npx_and_preserves_native_status(self) -> None:
        session_id = "019f0000-0000-7000-8000-000000000015"
        for native_rc, expected in (("0", 0), ("9", 9), ("75", 75)):
            with self.subTest(native_rc=native_rc):
                base = self.sandbox()
                sessions = base / ".codex" / "sessions" / "2026" / "07" / "18"
                sessions.mkdir(parents=True)
                session_file = sessions / f"rollout-2026-07-18T00-00-00-{session_id}.jsonl"
                session_file.write_text(json.dumps({"type": "session_meta", "payload": {"id": session_id}}) + "\n")
                sentinel = self.install_npx_sentinel(base)
                fixture = "\n".join(
                    [
                        json.dumps({"type": "thread.started", "thread_id": session_id}),
                        json.dumps({"type": "turn.completed", "usage": {}}),
                    ]
                )

                result = self.run_adapter(
                    self.CMD,
                    self.base_flags(base),
                    fake_name="codex",
                    fixture_text=fixture,
                    env_extra={
                        "ADAPTER_EXIT_CODE": native_rc,
                        "CODEX_HOME": str(base / ".codex"),
                        "TMPDIR": str(base),
                    },
                    record_extra=True,
                    run_dir=base,
                )

                self.assertEqual(result["returncode"], expected, result["stderr"])
                self.assertFalse(sentinel.exists())
                self.assertIn(f"usage unavailable for session {session_id}", result["stderr"])
                usage = json.loads((base / "out.usage.json").read_text())
                self.assertEqual(usage["session_id"], session_id)
                self.assertIsNone(usage["session_file"])
                self.assertIsNone(usage["total_cost_usd"])
                self.assertEqual(usage["usage"], {})
                self.assertEqual(list(base.glob("specular-codex-session-*")), [])

    def test_usage_never_guesses_without_one_thread_started_id(self) -> None:
        fixtures = {
            "missing": json.dumps({"type": "turn.completed", "usage": {}}),
            "ambiguous": "\n".join(
                [
                    json.dumps({"type": "thread.started", "thread_id": "thread-one"}),
                    json.dumps({"type": "thread.started", "thread_id": "thread-two"}),
                    json.dumps({"type": "turn.completed", "usage": {}}),
                ]
            ),
        }
        for name, fixture in fixtures.items():
            with self.subTest(name):
                base = self.sandbox()
                sessions = base / ".codex" / "sessions" / "2026" / "07" / "18"
                sessions.mkdir(parents=True)
                stale_id = "019f0000-0000-7000-8000-000000000014"
                stale = sessions / f"rollout-2026-07-18T00-00-00-{stale_id}.jsonl"
                stale.write_text(json.dumps({"type": "session_meta", "payload": {"id": stale_id}}) + "\n")
                future = time.time() + 60
                os.utime(stale, (future, future))

                sentinel = self.install_npx_sentinel(base)
                result = self.run_adapter(
                    self.CMD,
                    self.base_flags(base),
                    fake_name="codex",
                    fixture_text=fixture,
                    env_extra={"CODEX_HOME": str(base / ".codex"), "TMPDIR": str(base)},
                    record_extra=True,
                    run_dir=base,
                )

                self.assertEqual(result["returncode"], 0, result["stderr"])
                self.assertIn("exact thread.started ID was not captured", result["stderr"])
                usage = json.loads((base / "out.usage.json").read_text())
                self.assertIsNone(usage["session_id"])
                self.assertIsNone(usage["session_file"])
                self.assertIsNone(usage["total_cost_usd"])
                self.assertEqual(usage["usage"], {})
                self.assertFalse(sentinel.exists())
                self.assertEqual(list(base.glob("specular-codex-session-*")), [])

    def test_failed_turn_does_not_repeat_an_earlier_total(self) -> None:
        base = self.sandbox()
        fixture = "\n".join(
            [
                json.dumps({"type": "thread.started", "thread_id": "example"}),
                json.dumps(
                    {
                        "type": "turn.completed",
                        "usage": {
                            "input_tokens": 10,
                            "cached_input_tokens": 5,
                            "output_tokens": 9,
                            "reasoning_output_tokens": 0,
                        },
                    }
                ),
                json.dumps({"type": "turn.failed", "error": {"message": "failed"}}),
            ]
        )
        result = self.run_adapter(
            self.CMD,
            self.base_flags(base),
            fake_name="codex",
            fixture_text=fixture,
            env_extra={"ADAPTER_EXIT_CODE": "9"},
            run_dir=base,
        )
        self.assertEqual(result["returncode"], 9)
        usage = json.loads((base / "out.usage.json").read_text())
        self.assertEqual(usage["usage"], {})
        self.assertIsNone(usage["total_cost_usd"])

    def test_large_prompt_uses_stdin_with_activity_stream(self) -> None:
        base = self.sandbox()
        activity = base / "out.activity.jsonl"
        prompt = "x" * 200000
        fixture = json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": "done"}})
        r = self.run_adapter(
            self.CMD,
            [self.with_prompt_file(base, prompt), f"--log={base}/out.log", "--max-turns=0"],
            fake_name="codex",
            fixture_text=fixture,
            env_extra={"SPECULAR_ACTIVITY_LOG": str(activity)},
            record_extra=True,
        )
        self.assertEqual(r["returncode"], 0, r["stderr"])
        self.assertEqual(r["argv"][-2:], ["--json", "-"])
        self.assertEqual(r["stdin"], prompt)

    def test_cli_failure_is_preserved_without_activity_stream(self) -> None:
        for cli_rc in ("9", "75"):
            with self.subTest(cli_rc=cli_rc):
                base = self.sandbox()
                r = self.invoke(self.base_flags(base), env_extra={"ADAPTER_EXIT_CODE": cli_rc})
                self.assertEqual(r["returncode"], int(cli_rc), r["stderr"])

    def test_native_retry_statuses_are_not_passed_through(self) -> None:
        for cli_rc in ("72", "74"):
            with self.subTest(cli_rc=cli_rc):
                base = self.sandbox()
                r = self.invoke(self.base_flags(base), env_extra={"ADAPTER_EXIT_CODE": cli_rc})
                self.assertEqual(r["returncode"], 1, r["stderr"])

    def test_policy_block_overrides_native_failure_with_activity_stream(self) -> None:
        base = self.sandbox()
        activity = base / "out.activity.jsonl"
        fixture = json.dumps(
            {
                "type": "turn.failed",
                "error": {
                    "code": "cyber_policy",
                    "message": "This content was flagged for possible cybersecurity risk.",
                },
            }
        )
        r = self.run_adapter(
            self.CMD,
            self.base_flags(base),
            fake_name="codex",
            fixture_text=fixture,
            env_extra={"SPECULAR_ACTIVITY_LOG": str(activity), "ADAPTER_EXIT_CODE": "9"},
            record_extra=True,
        )
        self.assertEqual(r["returncode"], 76, r["stderr"])
        self.assertNotIn("CLI exited with status", r["stderr"])

    def test_structured_transient_failure_overrides_ordinary_native_status(self) -> None:
        fixture = json.dumps(
            {
                "type": "turn.failed",
                "error": {
                    "code": "model_at_capacity",
                    "message": "Selected model is at capacity. Please try a different model.",
                },
            }
        )
        for native_rc, expected in (("9", 74), ("0", 74), ("75", 75), ("76", 76)):
            with self.subTest(native_rc=native_rc):
                base = self.sandbox()
                activity = base / "out.activity.jsonl"
                r = self.run_adapter(
                    self.CMD,
                    self.base_flags(base),
                    fake_name="codex",
                    fixture_text=fixture,
                    env_extra={"SPECULAR_ACTIVITY_LOG": str(activity), "ADAPTER_EXIT_CODE": native_rc},
                    record_extra=True,
                )
                self.assertEqual(r["returncode"], expected, r["stderr"])
                self.assertNotIn("CLI exited with status", r["stderr"])

    def test_structured_rate_limit_keeps_highest_priority(self) -> None:
        base = self.sandbox()
        activity = base / "out.activity.jsonl"
        fixture = json.dumps(
            {
                "type": "turn.failed",
                "error": {"code": "rate_limit_exceeded", "message": "Too many requests"},
            }
        )
        r = self.run_adapter(
            self.CMD,
            self.base_flags(base),
            fake_name="codex",
            fixture_text=fixture,
            env_extra={"SPECULAR_ACTIVITY_LOG": str(activity), "ADAPTER_EXIT_CODE": "9"},
            record_extra=True,
        )
        self.assertEqual(r["returncode"], 75, r["stderr"])

    def test_plan_usage_limit_maps_to_retry_status(self) -> None:
        # Codex's text for usage_limit_reached (codex-rs protocol/src/error.rs);
        # exec --json keeps only the message, which names no 429 or rate limit.
        cases = {
            "You\u2019ve hit your usage limit. Upgrade to Pro (https://chatgpt.com/explore/pro), visit "
            "https://chatgpt.com/settings/usage to purchase more credits or try again at 3:05 PM.": 75,
            "You\u2019ve hit your usage limit. Try again later.": 75,
            # Credits and spend caps need someone to act; waiting does not help.
            "Your workspace is out of credits. Add credits to continue.": 1,
            "You hit your spend cap set in your workspace. Increase your spend cap to continue.": 1,
        }
        for message, expected in cases.items():
            with self.subTest(message=message[:40]):
                base = self.sandbox()
                r = self.run_adapter(
                    self.CMD,
                    self.base_flags(base),
                    fake_name="codex",
                    fixture_text=json.dumps({"type": "turn.failed", "error": {"message": message}}),
                    env_extra={
                        "SPECULAR_ACTIVITY_LOG": str(base / "out.activity.jsonl"),
                        "ADAPTER_EXIT_CODE": "1",
                    },
                    record_extra=True,
                )
                self.assertEqual(r["returncode"], expected, r["stderr"])

    def test_streaming_plain_policy_diagnostic_uses_failed_cli_status(self) -> None:
        fixture = "\n".join(
            [
                json.dumps({"type": "thread.started", "thread_id": "thread-1"}),
                "HTTP 400: This content was flagged for possible cybersecurity risk.",
            ]
        )
        for native_rc, expected in (("9", 76), ("75", 75), ("0", 0)):
            with self.subTest(native_rc=native_rc):
                base = self.sandbox()
                activity = base / "out.activity.jsonl"
                r = self.run_adapter(
                    self.CMD,
                    self.base_flags(base),
                    fake_name="codex",
                    fixture_text=fixture,
                    env_extra={"SPECULAR_ACTIVITY_LOG": str(activity), "ADAPTER_EXIT_CODE": native_rc},
                    record_extra=True,
                )
                self.assertEqual(r["returncode"], expected, r["stderr"])

    def test_streaming_plain_transient_diagnostic_uses_failed_cli_status(self) -> None:
        fixture = "\n".join(
            [
                json.dumps({"type": "thread.started", "thread_id": "thread-1"}),
                "Selected model is at capacity. Please try a different model.",
            ]
        )
        for native_rc, expected in (("9", 74), ("75", 75), ("76", 76), ("0", 0)):
            with self.subTest(native_rc=native_rc):
                base = self.sandbox()
                activity = base / "out.activity.jsonl"
                r = self.run_adapter(
                    self.CMD,
                    self.base_flags(base),
                    fake_name="codex",
                    fixture_text=fixture,
                    env_extra={"SPECULAR_ACTIVITY_LOG": str(activity), "ADAPTER_EXIT_CODE": native_rc},
                    record_extra=True,
                )
                self.assertEqual(r["returncode"], expected, r["stderr"])

    def test_successful_stream_terminal_suppresses_later_plain_policy_diagnostic(self) -> None:
        base = self.sandbox()
        activity = base / "out.activity.jsonl"
        fixture = "\n".join(
            [
                json.dumps({"type": "turn.completed", "usage": {}}),
                "HTTP 400: This content was flagged for possible cybersecurity risk.",
            ]
        )
        r = self.run_adapter(
            self.CMD,
            self.base_flags(base),
            fake_name="codex",
            fixture_text=fixture,
            env_extra={"SPECULAR_ACTIVITY_LOG": str(activity), "ADAPTER_EXIT_CODE": "9"},
            record_extra=True,
        )
        self.assertEqual(r["returncode"], 9, r["stderr"])

    def test_later_structured_record_supersedes_plain_policy_diagnostic(self) -> None:
        base = self.sandbox()
        activity = base / "out.activity.jsonl"
        fixture = "\n".join(
            [
                "HTTP 400: This content was flagged for possible cybersecurity risk.",
                json.dumps({"type": "turn.failed", "error": {"message": "unrelated transport failure"}}),
            ]
        )
        r = self.run_adapter(
            self.CMD,
            self.base_flags(base),
            fake_name="codex",
            fixture_text=fixture,
            env_extra={"SPECULAR_ACTIVITY_LOG": str(activity), "ADAPTER_EXIT_CODE": "9"},
            record_extra=True,
        )
        self.assertEqual(r["returncode"], 9, r["stderr"])

    def test_policy_error_followed_by_completed_turn_is_recovered(self) -> None:
        base = self.sandbox()
        activity = base / "out.activity.jsonl"
        fixture = "\n".join(
            [
                json.dumps(
                    {
                        "type": "turn.failed",
                        "error": {"code": "cyber_policy", "message": "content policy blocked response"},
                    }
                ),
                json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": "recovered"}}),
                json.dumps({"type": "turn.completed", "usage": {}}),
            ]
        )
        r = self.run_adapter(
            self.CMD,
            self.base_flags(base),
            fake_name="codex",
            fixture_text=fixture,
            env_extra={"SPECULAR_ACTIVITY_LOG": str(activity)},
            record_extra=True,
        )
        self.assertEqual(r["returncode"], 0, r["stderr"])

    def test_progress_off_failed_policy_diagnostic_exits_shared_status(self) -> None:
        base = self.sandbox()
        r = self.run_adapter(
            self.CMD,
            self.base_flags(base),
            fake_name="codex",
            fixture_text="HTTP 400: output blocked by content filtering policy\n",
            env_extra={"ADAPTER_EXIT_CODE": "9"},
            record_extra=True,
        )
        self.assertEqual(r["returncode"], 76, r["stderr"])

    def test_progress_off_successful_policy_quote_remains_success(self) -> None:
        base = self.sandbox()
        r = self.run_adapter(
            self.CMD,
            self.base_flags(base),
            fake_name="codex",
            fixture_text="The old log said output blocked by content filtering policy.\n",
            record_extra=True,
        )
        self.assertEqual(r["returncode"], 0, r["stderr"])

    def test_progress_off_failed_transient_diagnostic_exits_shared_status(self) -> None:
        base = self.sandbox()
        r = self.run_adapter(
            self.CMD,
            self.base_flags(base),
            fake_name="codex",
            fixture_text="Selected model is at capacity. Please try a different model.\n",
            env_extra={"ADAPTER_EXIT_CODE": "9"},
            record_extra=True,
        )
        self.assertEqual(r["returncode"], 74, r["stderr"])

    def test_progress_off_transient_quote_does_not_override_policy_or_success(self) -> None:
        fixture = "Selected model is at capacity. Please try a different model.\n"
        for native_rc, expected in (("76", 76), ("0", 0)):
            with self.subTest(native_rc=native_rc):
                base = self.sandbox()
                r = self.run_adapter(
                    self.CMD,
                    self.base_flags(base),
                    fake_name="codex",
                    fixture_text=fixture,
                    env_extra={"ADAPTER_EXIT_CODE": native_rc},
                    record_extra=True,
                )
                self.assertEqual(r["returncode"], expected, r["stderr"])

    def test_structured_turn_failure_is_logged_but_cli_owns_status(self) -> None:
        base = self.sandbox()
        activity = base / "out.activity.jsonl"
        fixture = "\n".join(
            [
                json.dumps({"type": "turn.failed", "error": {"message": "quota\u001b[2J exhausted"}}),
                json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": "recovered"}}),
                json.dumps({"type": "turn.completed", "usage": {}}),
            ]
        )
        r = self.run_adapter(
            self.CMD,
            self.base_flags(base),
            fake_name="codex",
            fixture_text=fixture,
            env_extra={"SPECULAR_ACTIVITY_LOG": str(activity)},
        )
        self.assertEqual(r["returncode"], 0, r["stderr"])
        self.assertEqual((base / "out.log").read_text(), "adapter error: quota exhausted\nrecovered\n")

    def test_recoverable_structured_errors_are_logged_without_failing(self) -> None:
        cases = [
            (
                "top-level",
                {"type": "error", "message": "websocket reconnecting"},
                "adapter error: websocket reconnecting\n",
            ),
            (
                "item",
                {"type": "item.completed", "item": {"id": "item_1", "type": "error", "message": "lagged"}},
                "adapter warning: lagged\n",
            ),
            (
                "non-terminal-policy-diagnostic",
                {"type": "error", "message": "content policy blocked one transient response"},
                "adapter error: content policy blocked one transient response\n",
            ),
        ]
        for name, record, expected_log in cases:
            with self.subTest(name):
                base = self.sandbox()
                activity = base / "out.activity.jsonl"
                r = self.run_adapter(
                    self.CMD,
                    self.base_flags(base),
                    fake_name="codex",
                    fixture_text=json.dumps(record),
                    env_extra={"SPECULAR_ACTIVITY_LOG": str(activity)},
                )
                self.assertEqual(r["returncode"], 0, r["stderr"])
                self.assertEqual((base / "out.log").read_text(), expected_log)

    def test_cli_failure_is_preserved_with_structured_error(self) -> None:
        base = self.sandbox()
        activity = base / "out.activity.jsonl"
        r = self.run_adapter(
            self.CMD,
            self.base_flags(base),
            fake_name="codex",
            fixture_text=json.dumps({"type": "turn.failed", "error": {"message": "fatal"}}),
            env_extra={"SPECULAR_ACTIVITY_LOG": str(activity), "ADAPTER_EXIT_CODE": "9"},
        )
        self.assertEqual(r["returncode"], 9, r["stderr"])

    def test_usage_write_failure_preserves_cli_status(self) -> None:
        for cli_rc, expected in (("0", 1), ("9", 9), ("75", 75)):
            with self.subTest(cli_rc=cli_rc):
                base = self.sandbox()
                activity = base / "out.activity.jsonl"
                (base / "out.usage.json").mkdir()  # only the usage write fails
                fixture = json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": "done"}})
                r = self.run_adapter(
                    self.CMD,
                    [self.with_prompt_file(base), f"--log={base}/out.log", "--max-turns=0"],
                    fake_name="codex",
                    fixture_text=fixture,
                    env_extra={"SPECULAR_ACTIVITY_LOG": str(activity), "ADAPTER_EXIT_CODE": cli_rc},
                )
                self.assertEqual(r["returncode"], expected, r["stderr"])
                self.assertEqual(activity.read_text(), fixture)

    def test_readable_log_failure_keeps_raw_stream_and_fails_adapter(self) -> None:
        for cli_rc, expected in (("0", 1), ("9", 9)):
            with self.subTest(cli_rc=cli_rc):
                base = self.sandbox()
                sink, fd = failing_sink(self)
                log = base / "out.log"
                log.symlink_to(sink)
                activity = base / "out.activity.jsonl"
                first = json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": "first"}})
                final = json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": "final"}})
                fixture = "\n".join([first, final])
                r = self.run_adapter(
                    self.CMD,
                    [self.with_prompt_file(base), f"--log={log}", "--max-turns=0"],
                    fake_name="codex",
                    fixture_text=fixture,
                    env_extra={"SPECULAR_ACTIVITY_LOG": str(activity), "ADAPTER_EXIT_CODE": cli_rc},
                    pass_fds=(fd,),
                )
                self.assertEqual(r["returncode"], expected, r["stderr"])
                self.assertIn("readable log", r["stderr"])
                self.assertEqual(activity.read_text(), fixture)

    def test_raw_activity_failure_drains_cli_without_failing_adapter(self) -> None:
        base = self.sandbox()
        activity = base / "bad-activity"
        activity.mkdir()
        log = base / "out.log"
        final = json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": "final"}})
        r = self.run_adapter(
            self.CMD,
            [self.with_prompt_file(base), f"--log={log}", "--max-turns=0"],
            fake_name="codex",
            fixture_text=final,
            env_extra={"SPECULAR_ACTIVITY_LOG": str(activity)},
        )
        self.assertEqual(r["returncode"], 0, r["stderr"])
        self.assertIn("activity log", r["stderr"])
        self.assertEqual(log.read_text(), "final\n")

    def test_usage_json_tags_agent_codex(self) -> None:
        base = self.sandbox()
        self.invoke(self.base_flags(base))
        self.assertEqual(json.loads((base / "out.usage.json").read_text())["agent"], "codex")

    def test_model_and_effort_forwarded_alias_ignored(self) -> None:
        base = self.sandbox()
        r = self.invoke(self.base_flags(base) + ["--claude-alias=x", "--model=gpt-5.5", "--effort=high"])
        self.assertEqual(r["returncode"], 0)
        # --claude-alias is ignored; --model -> -m, --effort -> -c model_reasoning_effort
        self.assertEqual(
            r["argv"],
            [
                "exec",
                "--dangerously-bypass-approvals-and-sandbox",
                "--output-last-message",
                str(base / "out.last-message.txt"),
                "-c",
                "tool_output_token_limit=10000",
                "-m",
                "gpt-5.5",
                "-c",
                "model_reasoning_effort=high",
                "--json",
                "-",
            ],
        )
        self.assertEqual(r["stdin"], "the prompt")

    def test_model_effort_from_env(self) -> None:
        base = self.sandbox()
        r = self.invoke(
            self.base_flags(base),
            env_extra={"CODEX_MODEL": "gpt-5.6-sol", "CODEX_EFFORT": "ultra"},
        )
        self.assertEqual(r["returncode"], 0)
        argv = r["argv"]
        self.assertEqual(argv[argv.index("-m") + 1], "gpt-5.6-sol")
        configs = [argv[i + 1] for i, arg in enumerate(argv[:-1]) if arg == "-c"]
        self.assertEqual(configs, ["tool_output_token_limit=10000", "model_reasoning_effort=ultra"])
        self.assertEqual(r["modelenv"], "<unset>")
        self.assertEqual(r["effortenv"], "<unset>")

    def test_flag_wins_over_env(self) -> None:
        base = self.sandbox()
        r = self.invoke(
            self.base_flags(base) + ["--model=flag-model"],
            env_extra={"CODEX_MODEL": "env-model"},
        )
        argv = r["argv"]
        self.assertEqual(argv[argv.index("-m") + 1], "flag-model")

    def test_effort_default_sentinel_skips_config(self) -> None:
        for flags, env in ((["--effort=default"], {"CODEX_EFFORT": "high"}), ([], {"CODEX_EFFORT": "default"})):
            with self.subTest(flags=flags, env=env):
                base = self.sandbox()
                r = self.invoke(self.base_flags(base) + flags, env_extra=env)
                self.assertEqual(r["returncode"], 0, r["stderr"])
                self.assertFalse(any("model_reasoning_effort" in arg for arg in r["argv"]), r["argv"])

    def test_explicit_empty_model_effort_clear_env(self) -> None:
        base = self.sandbox()
        r = self.invoke(
            self.base_flags(base) + ["--model=", "--effort="],
            env_extra={"CODEX_MODEL": "env-model", "CODEX_EFFORT": "high"},
        )
        self.assertEqual(r["returncode"], 0, r["stderr"])
        self.assertEqual(
            r["argv"],
            [
                "exec",
                "--dangerously-bypass-approvals-and-sandbox",
                "--output-last-message",
                str(base / "out.last-message.txt"),
                "-c",
                "tool_output_token_limit=10000",
                "--json",
                "-",
            ],
        )
        self.assertEqual(r["stdin"], "the prompt")
        self.assertEqual(r["modelenv"], "<unset>")
        self.assertEqual(r["effortenv"], "<unset>")

    def test_max_turns_required(self) -> None:
        base = self.sandbox()
        r = self.invoke([self.with_prompt_file(base), f"--log={base}/out.log"])
        self.assertEqual(r["returncode"], 1)
        self.assertIn("--max-turns is required", r["stderr"])

    def test_log_required(self) -> None:
        base = self.sandbox()
        r = self.invoke([self.with_prompt_file(base), "--max-turns=0"])
        self.assertEqual(r["returncode"], 1)
        self.assertIn("--log is required", r["stderr"])

    def test_prompt_xor_prompt_file(self) -> None:
        base = self.sandbox()
        r = self.invoke(["--prompt=x", self.with_prompt_file(base), f"--log={base}/out.log", "--max-turns=0"])
        self.assertEqual(r["returncode"], 1)
        self.assertIn("mutually exclusive", r["stderr"])

    def test_unknown_option(self) -> None:
        base = self.sandbox()
        r = self.invoke(self.base_flags(base) + ["--bogus"])
        self.assertEqual(r["returncode"], 1)
        self.assertIn("unknown option", r["stderr"])

    def test_help(self) -> None:
        r = self.invoke(["--help"])
        self.assertEqual(r["returncode"], 0)
        self.assertIn("Adapter: codex", r["stdout"])
