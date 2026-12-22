"""Behavior tests for the Pi adapter (pi.sh)."""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import signal
import subprocess
import time
from pathlib import Path
from typing import Any

from .harness import (
    _VOLATILE,
    PI_SH,
    AdapterCase,
    AdapterRun,
)


class PiAdapter(AdapterCase):
    CMD = [str(PI_SH)]
    RECORDS: list[dict[str, Any]] = [
        {
            "type": "session",
            "version": 3,
            "id": "pi_session",
            "timestamp": "2026-07-14T00:00:00.000Z",
            "cwd": "/workspace",
        },
        {
            "type": "message_update",
            "assistantMessageEvent": {"type": "text_delta", "delta": "working"},
        },
        {
            "type": "tool_execution_start",
            "toolName": "read",
            "args": {"path": "src/main.py"},
        },
        {
            "type": "message_end",
            "message": {
                "role": "user",
                "usage": {
                    "input": 100,
                    "output": 100,
                    "cacheRead": 100,
                    "cacheWrite": 100,
                    "cost": {"total": 100.0},
                },
            },
        },
        {
            "type": "message_end",
            "message": {
                "role": "assistant",
                "stopReason": "toolUse",
                "usage": {
                    "input": 10,
                    "output": 20,
                    "cacheRead": 30,
                    "cacheWrite": 40,
                    "cost": {"total": 0.25},
                },
            },
        },
        {
            "type": "message_end",
            "message": {
                "role": "assistant",
                "stopReason": "stop",
                "usage": {
                    "input": 1,
                    "output": 2,
                    "cacheRead": 3,
                    "cacheWrite": 4,
                    "cost": {"total": 0.75},
                },
            },
        },
    ]
    FIXTURE = "\n".join(json.dumps(record) for record in RECORDS) + "\n"

    def test_native_provider_keeps_run_lock_after_adapter_is_killed(self) -> None:
        base = self.sandbox()
        self.assert_provider_keeps_run_lock(
            base,
            self.CMD,
            [self.with_prompt_file(base), f"--log={base}/out.log"],
            fake_name="pi",
            fixture_text=self.FIXTURE,
        )

    @staticmethod
    def expected_activity(records: list[dict[str, Any]]) -> str:
        lines: list[str] = []
        for record in records:
            if record.get("type") != "message_update":
                lines.append(json.dumps(record))
                continue
            update = record.get("assistantMessageEvent")
            compact: dict[str, object] = {"type": "message_update"}
            if isinstance(update, dict):
                compact_update = {
                    key: value
                    for key in ("type", "contentIndex", "delta")
                    if (value := update.get(key)) is not None and isinstance(value, (str, int, float, bool))
                }
                if compact_update:
                    compact["assistantMessageEvent"] = compact_update
            lines.append(json.dumps(compact, separators=(",", ":")))
        return "\n".join(lines) + "\n"

    def invoke(
        self,
        flags: list[str],
        *,
        env_extra: dict[str, str] | None = None,
        with_fake: bool = True,
    ) -> AdapterRun:
        return self.run_adapter(
            self.CMD,
            flags,
            fake_name="pi",
            fixture_text=self.FIXTURE,
            record_extra=True,
            env_extra=env_extra,
            with_fake=with_fake,
        )

    def base_flags(self, base: Path) -> list[str]:
        return [self.with_prompt_file(base), f"--log={base}/out.log"]

    def test_resume_state_enables_persistent_then_exact_pi_session(self) -> None:
        base = self.sandbox()
        state = base / "resume.json"
        session_id = "pi_session"
        flags = [*self.base_flags(base), f"--resume-state={state}"]

        fresh = self.run_adapter(
            self.CMD,
            flags,
            fake_name="pi",
            fixture_text=self.FIXTURE,
            record_extra=True,
            run_dir=base,
        )
        self.assertEqual(fresh["returncode"], 0, fresh["stderr"])
        self.assertNotIn("--no-session", fresh["argv"])
        self.assertNotIn("--session", fresh["argv"])
        self.assertEqual(json.loads(state.read_text())["session_id"], session_id)

        resumed = self.run_adapter(
            self.CMD,
            flags,
            fake_name="pi",
            fixture_text=self.FIXTURE,
            record_extra=True,
            run_dir=base,
        )
        self.assertEqual(resumed["returncode"], 0, resumed["stderr"])
        self.assertNotIn("--no-session", resumed["argv"])
        index = resumed["argv"].index("--session")
        self.assertEqual(resumed["argv"][index + 1], session_id)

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

    def test_baseline_command_uses_environment_defaults_and_stdin(self) -> None:
        base = self.sandbox()
        result = self.invoke(
            self.base_flags(base),
            env_extra={"PI_MODEL": "openai/gpt-5.5", "PI_EFFORT": "high"},
        )
        self.assertEqual(result["returncode"], 0, result["stderr"])
        self.assertEqual(
            result["argv"],
            [
                "--print",
                "--mode",
                "json",
                "--no-session",
                "--approve",
                "--model",
                "openai/gpt-5.5",
                "--thinking",
                "high",
            ],
        )
        self.assertEqual(result["stdin"], "the prompt\n")
        self.assertEqual(result["modelenv"], "<unset>")
        self.assertEqual(result["effortenv"], "<unset>")

    def test_max_effort_forwards_unchanged(self) -> None:
        base = self.sandbox()
        result = self.invoke(self.base_flags(base) + ["--effort=max"])
        self.assertEqual(
            result["argv"],
            ["--print", "--mode", "json", "--no-session", "--approve", "--thinking", "max"],
        )

    def test_all_other_efforts_forward_unchanged(self) -> None:
        for effort in ("low", "medium", "high", "xhigh"):
            with self.subTest(effort=effort):
                base = self.sandbox()
                result = self.invoke(self.base_flags(base) + [f"--effort={effort}"])
                self.assertEqual(result["argv"][-2:], ["--thinking", effort])

    def test_flag_values_override_environment_defaults(self) -> None:
        base = self.sandbox()
        result = self.invoke(
            self.base_flags(base) + ["--model=flag-model", "--effort=medium"],
            env_extra={"PI_MODEL": "env-model", "PI_EFFORT": "low"},
        )
        self.assertEqual(
            result["argv"],
            [
                "--print",
                "--mode",
                "json",
                "--no-session",
                "--approve",
                "--model",
                "flag-model",
                "--thinking",
                "medium",
            ],
        )
        self.assertEqual(result["modelenv"], "<unset>")
        self.assertEqual(result["effortenv"], "<unset>")

    def test_explicit_empty_model_and_effort_clear_environment_defaults(self) -> None:
        base = self.sandbox()
        result = self.invoke(
            self.base_flags(base) + ["--model=", "--effort="],
            env_extra={"PI_MODEL": "env-model", "PI_EFFORT": "low"},
        )
        self.assertEqual(result["returncode"], 0, result["stderr"])
        self.assertEqual(result["argv"], ["--print", "--mode", "json", "--no-session", "--approve"])
        self.assertEqual(result["modelenv"], "<unset>")
        self.assertEqual(result["effortenv"], "<unset>")

    def test_compatibility_flags_are_accepted_but_not_forwarded(self) -> None:
        base = self.sandbox()
        result = self.invoke(self.base_flags(base) + ["--max-turns=8", "--background", "--claude-alias=profile"])
        self.assertEqual(result["returncode"], 0, result["stderr"])
        self.assertEqual(result["argv"], ["--print", "--mode", "json", "--no-session", "--approve"])

    def test_large_prompt_file_uses_stdin(self) -> None:
        base = self.sandbox()
        prompt = "x" * 200_000
        result = self.invoke([self.with_prompt_file(base, prompt), f"--log={base}/out.log"])
        self.assertEqual(result["returncode"], 0, result["stderr"])
        self.assertEqual(result["stdin"], prompt)
        self.assertEqual(result["argv"], ["--print", "--mode", "json", "--no-session", "--approve"])

    def test_readable_deltas_and_tool_summaries_reach_log(self) -> None:
        base = self.sandbox()
        activity = base / "out.activity.jsonl"
        records = [
            {
                "type": "message_update",
                "assistantMessageEvent": {
                    "type": "text_delta",
                    "contentIndex": 0,
                    "delta": "work",
                    "partial": {"type": "text", "text": "a large cumulative snapshot"},
                },
                "message": {"role": "assistant", "content": [{"type": "text", "text": "work"}]},
            },
            {
                "type": "message_update",
                "assistantMessageEvent": {"type": "text_delta", "delta": "ing"},
            },
            {
                "type": "message_end",
                "message": {
                    "role": "assistant",
                    "content": [{"type": "text", "text": "working"}],
                    "stopReason": "toolUse",
                },
            },
            {
                "type": "tool_execution_start",
                "toolName": "read",
                "args": {"path": "src/main.py"},
            },
            {
                "type": "message_update",
                "assistantMessageEvent": {"type": "text_delta", "delta": "done"},
            },
            {
                "type": "message_end",
                "message": {
                    "role": "assistant",
                    "content": [{"type": "text", "text": "done"}],
                    "stopReason": "stop",
                },
            },
        ]
        fixture = "\n".join(json.dumps(record) for record in records) + "\n"
        result = self.run_adapter(
            self.CMD,
            self.base_flags(base),
            fake_name="pi",
            fixture_text=fixture,
            record_extra=True,
            env_extra={"SPECULAR_ACTIVITY_LOG": str(activity)},
        )
        self.assertEqual(result["returncode"], 0, result["stderr"])
        self.assertEqual(activity.read_text(), self.expected_activity(records))
        self.assertNotIn("cumulative snapshot", activity.read_text())
        self.assertEqual((base / "out.log").read_text(), "working\nreading src/main.py\ndone\n")

    def test_message_end_without_deltas_writes_final_answer(self) -> None:
        base = self.sandbox()
        fixture = json.dumps(
            {
                "type": "message_end",
                "message": {
                    "role": "assistant",
                    "content": [{"type": "text", "text": "final answer only"}],
                    "stopReason": "stop",
                    "usage": {},
                },
            }
        )
        result = self.run_adapter(
            self.CMD,
            self.base_flags(base),
            fake_name="pi",
            fixture_text=fixture,
            record_extra=True,
        )
        self.assertEqual(result["returncode"], 0, result["stderr"])
        self.assertEqual((base / "out.log").read_text(), "final answer only\n")

    def test_session_header_and_assistant_usage_reach_usage_sidecar(self) -> None:
        base = self.sandbox()
        result = self.invoke(self.base_flags(base))
        self.assertEqual(result["returncode"], 0, result["stderr"])
        usage = json.loads((base / "out.usage.json").read_text())
        parent_usage = {
            "input_tokens": 11,
            "cached_input_tokens": 33,
            "cache_write_input_tokens": 44,
            "output_tokens": 22,
            "reasoning_output_tokens": 0,
            "total_tokens": 110,
        }
        self.assertEqual(usage["usage_scope"], "combined")
        self.assertTrue(usage["usage_complete"])
        self.assertEqual(usage["usage"], parent_usage)
        self.assertEqual(usage["parent"], {"session_id": "pi_session", "total_cost_usd": 1.0, "usage": parent_usage})
        self.assertTrue(usage["subagents"]["complete"])
        self.assertEqual(usage["subagents"]["session_count"], 0)
        self.assertEqual(usage["subagents"]["usage"]["total_tokens"], 0)
        self.assertEqual(usage["combined"], {"complete": True, "total_cost_usd": 1.0, "usage": parent_usage})

    def test_structured_provider_failure_overrides_zero_native_exit(self) -> None:
        for reason in ("error", "aborted"):
            with self.subTest(reason=reason):
                base = self.sandbox()
                message = f"provider stopped with {reason}"
                fixture = json.dumps(
                    {
                        "type": "message_end",
                        "message": {
                            "role": "assistant",
                            "content": [],
                            "stopReason": reason,
                            "errorMessage": message,
                            "usage": {},
                        },
                    }
                )
                result = self.run_adapter(
                    self.CMD,
                    self.base_flags(base),
                    fake_name="pi",
                    fixture_text=fixture,
                    record_extra=True,
                )
                self.assertEqual(result["returncode"], 1, result["stderr"])
                self.assertIn(message, result["stderr"])
                self.assertEqual((base / "out.log").read_text(), f"adapter error: {message}\n")

    def test_structured_policy_block_maps_to_shared_status(self) -> None:
        base = self.sandbox()
        fixture = json.dumps(
            {
                "type": "message_end",
                "message": {
                    "role": "assistant",
                    "content": [],
                    "stopReason": "error",
                    "errorMessage": "This content was flagged for possible cybersecurity risk.",
                    "usage": {},
                },
            }
        )
        result = self.run_adapter(
            self.CMD,
            self.base_flags(base),
            fake_name="pi",
            fixture_text=fixture,
            record_extra=True,
        )
        self.assertEqual(result["returncode"], 76, result["stderr"])

    def test_plain_policy_diagnostic_uses_failed_cli_status(self) -> None:
        fixture = "\n".join(
            [
                json.dumps({"type": "session", "id": "pi_blocked"}),
                "HTTP 400: This content was flagged for possible cybersecurity risk.",
            ]
        )
        for native_rc, expected in (("9", 76), ("75", 75)):
            with self.subTest(native_rc=native_rc):
                base = self.sandbox()
                result = self.run_adapter(
                    self.CMD,
                    self.base_flags(base),
                    fake_name="pi",
                    fixture_text=fixture,
                    env_extra={"ADAPTER_EXIT_CODE": native_rc},
                    record_extra=True,
                )
                self.assertEqual(result["returncode"], expected, result["stderr"])

    def test_structured_transient_failure_maps_to_resume_status(self) -> None:
        fixture = json.dumps(
            {
                "type": "message_end",
                "message": {
                    "role": "assistant",
                    "content": [],
                    "stopReason": "error",
                    "errorMessage": "Selected model is at capacity. Please try again.",
                    "usage": {},
                },
            }
        )
        for native_rc, expected in (("0", 74), ("9", 74), ("75", 75), ("76", 76)):
            with self.subTest(native_rc=native_rc):
                base = self.sandbox()
                result = self.run_adapter(
                    self.CMD,
                    self.base_flags(base),
                    fake_name="pi",
                    fixture_text=fixture,
                    env_extra={"ADAPTER_EXIT_CODE": native_rc},
                    record_extra=True,
                )
                self.assertEqual(result["returncode"], expected, result["stderr"])

    def test_plain_transient_diagnostic_requires_failed_cli_status(self) -> None:
        fixture = "\n".join(
            [
                json.dumps({"type": "session", "id": "pi_capacity"}),
                "Selected model is at capacity. Please try again.",
            ]
        )
        for native_rc, expected in (("9", 74), ("75", 75), ("76", 76), ("0", 1)):
            with self.subTest(native_rc=native_rc):
                base = self.sandbox()
                result = self.run_adapter(
                    self.CMD,
                    self.base_flags(base),
                    fake_name="pi",
                    fixture_text=fixture,
                    env_extra={"ADAPTER_EXIT_CODE": native_rc},
                    record_extra=True,
                )
                self.assertEqual(result["returncode"], expected, result["stderr"])

    def test_native_rate_limit_wins_over_structured_policy_block(self) -> None:
        base = self.sandbox()
        fixture = json.dumps(
            {
                "type": "message_end",
                "message": {
                    "role": "assistant",
                    "content": [],
                    "stopReason": "error",
                    "errorMessage": "This content was flagged for possible cybersecurity risk.",
                    "usage": {},
                },
            }
        )
        result = self.run_adapter(
            self.CMD,
            self.base_flags(base),
            fake_name="pi",
            fixture_text=fixture,
            env_extra={"ADAPTER_EXIT_CODE": "75"},
            record_extra=True,
        )
        self.assertEqual(result["returncode"], 75, result["stderr"])

    def test_structured_rate_limit_maps_to_retry_status(self) -> None:
        for native_status in (0, 1):
            with self.subTest(native_status=native_status):
                base = self.sandbox()
                fixture = json.dumps(
                    {
                        "type": "message_end",
                        "message": {
                            "role": "assistant",
                            "content": [],
                            "stopReason": "error",
                            "errorMessage": "HTTP 429: quota exhausted",
                            "usage": {},
                        },
                    }
                )
                result = self.run_adapter(
                    self.CMD,
                    self.base_flags(base),
                    fake_name="pi",
                    fixture_text=fixture,
                    env_extra={"ADAPTER_EXIT_CODE": str(native_status)},
                    record_extra=True,
                )
                self.assertEqual(result["returncode"], 75, result["stderr"])
                self.assertIn("rate limit hit", result["stderr"])

    def test_native_retry_statuses_are_not_passed_through(self) -> None:
        for native_status in (72, 74):
            with self.subTest(native_status=native_status):
                base = self.sandbox()
                result = self.invoke(
                    self.base_flags(base),
                    env_extra={"ADAPTER_EXIT_CODE": str(native_status)},
                )
                self.assertEqual(result["returncode"], 1, result["stderr"])

    def test_top_level_rate_limit_maps_to_retry_status(self) -> None:
        fixture = json.dumps(
            {
                "type": "error",
                "message": "HTTP 429: quota exhausted",
                "statusCode": 429,
            }
        )
        for native_status in (0, 1):
            with self.subTest(native_status=native_status):
                base = self.sandbox()
                result = self.run_adapter(
                    self.CMD,
                    self.base_flags(base),
                    fake_name="pi",
                    fixture_text=fixture,
                    env_extra={"ADAPTER_EXIT_CODE": str(native_status)},
                    record_extra=True,
                )
                self.assertEqual(result["returncode"], 75, result["stderr"])
                self.assertIn("rate limit hit", result["stderr"])
                self.assertIn("HTTP 429: quota exhausted", result["stderr"])

    def test_incomplete_terminal_event_overrides_zero_native_exit(self) -> None:
        for name, fixture, diagnostic in (
            (
                "tool-use",
                json.dumps(
                    {
                        "type": "message_end",
                        "message": {"role": "assistant", "content": [], "stopReason": "toolUse", "usage": {}},
                    }
                ),
                "toolUse",
            ),
            ("missing", json.dumps({"type": "session", "id": "pi_incomplete"}), "without"),
        ):
            with self.subTest(name=name):
                base = self.sandbox()
                result = self.run_adapter(
                    self.CMD,
                    self.base_flags(base),
                    fake_name="pi",
                    fixture_text=fixture,
                    record_extra=True,
                )
                self.assertEqual(result["returncode"], 1, result["stderr"])
                self.assertIn(diagnostic, result["stderr"])

    def test_terminating_tool_result_completes_without_follow_up_message(self) -> None:
        records = [
            {
                "type": "message_end",
                "message": {
                    "role": "assistant",
                    "content": [{"type": "toolCall", "id": "call_final", "name": "finalize"}],
                    "stopReason": "toolUse",
                    "usage": {},
                },
            },
            {
                "type": "tool_execution_end",
                "toolCallId": "call_final",
                "toolName": "finalize",
                "result": {
                    "content": [{"type": "text", "text": "structured result"}],
                    "details": {},
                    "terminate": True,
                },
                "isError": False,
            },
            {
                "type": "message_end",
                "message": {
                    "role": "toolResult",
                    "toolCallId": "call_final",
                    "toolName": "finalize",
                    "content": [{"type": "text", "text": "structured result"}],
                    "isError": False,
                },
            },
            {"type": "agent_end", "messages": []},
        ]
        base = self.sandbox()
        result = self.run_adapter(
            self.CMD,
            self.base_flags(base),
            fake_name="pi",
            fixture_text="\n".join(json.dumps(record) for record in records) + "\n",
            record_extra=True,
        )

        self.assertEqual(result["returncode"], 0, result["stderr"])
        self.assertEqual((base / "out.log").read_text(), "structured result\n")

    def test_terminating_tool_requires_successful_result_and_agent_end(self) -> None:
        assistant = {
            "type": "message_end",
            "message": {"role": "assistant", "content": [], "stopReason": "toolUse", "usage": {}},
        }
        for name, result_record, include_agent_end in (
            (
                "missing-terminate",
                {
                    "type": "tool_execution_end",
                    "result": {"content": [], "details": {}},
                    "isError": False,
                },
                True,
            ),
            (
                "tool-error",
                {
                    "type": "tool_execution_end",
                    "result": {"content": [], "details": {}, "terminate": True},
                    "isError": True,
                },
                True,
            ),
            (
                "missing-error-status",
                {
                    "type": "tool_execution_end",
                    "result": {"content": [], "details": {}, "terminate": True},
                },
                True,
            ),
            (
                "missing-agent-end",
                {
                    "type": "tool_execution_end",
                    "result": {"content": [], "details": {}, "terminate": True},
                    "isError": False,
                },
                False,
            ),
        ):
            with self.subTest(name=name):
                records: list[dict[str, Any]] = [assistant, result_record]
                if include_agent_end:
                    records.append({"type": "agent_end", "messages": []})
                base = self.sandbox()
                result = self.run_adapter(
                    self.CMD,
                    self.base_flags(base),
                    fake_name="pi",
                    fixture_text="\n".join(json.dumps(record) for record in records) + "\n",
                    record_extra=True,
                )

                self.assertEqual(result["returncode"], 1, result["stderr"])
                self.assertIn("toolUse", result["stderr"])

    def test_termination_signals_cleanup_temporary_files(self) -> None:
        for signum in (signal.SIGTERM, signal.SIGHUP):
            with self.subTest(signal=signal.Signals(signum).name):
                base = self.sandbox()
                bindir = base / "bin"
                fixture = base / "fixture.jsonl"
                fixture.write_text("")
                self._write_fake(bindir, "pi", fixture, record_extra=True)
                tmpdir = base / "tmp"
                tmpdir.mkdir()
                ready = base / "ready"
                child_session = base / "child-session.jsonl"
                child_session.write_text(json.dumps({"type": "session", "id": "child"}) + "\n")
                env = {key: value for key, value in os.environ.items() if key not in _VOLATILE}
                env.update(
                    {
                        "HOME": str(base),
                        "PATH": f"{bindir}:/usr/bin:/bin",
                        "TMPDIR": str(tmpdir),
                        "ADAPTER_READY_FILE": str(ready),
                        "ADAPTER_WAIT_SECONDS": "30",
                        "ADAPTER_PI_SESSION_FIXTURE": str(child_session),
                    }
                )
                proc = subprocess.Popen(
                    [*self.CMD, "--prompt=temporary prompt", f"--log={base}/out.log"],
                    cwd=base,
                    env=env,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                    start_new_session=True,
                )

                def cleanup(process: subprocess.Popen[str] = proc) -> None:
                    if process.poll() is None:
                        with contextlib.suppress(ProcessLookupError):
                            os.killpg(process.pid, signal.SIGKILL)
                        process.wait()

                self.addCleanup(cleanup)
                deadline = time.monotonic() + 5
                while not ready.is_file() and time.monotonic() < deadline:
                    time.sleep(0.01)
                self.assertTrue(ready.is_file(), "fake Pi did not become ready")
                self.assertTrue(list(tmpdir.glob("specular-pi-sessions-*")))
                self.assertTrue(list(tmpdir.glob("specular-pi-activity-*.jsonl")))
                self.assertTrue(list(tmpdir.glob("specular-pi-prompt-*.txt")))

                os.killpg(proc.pid, signum)
                _stdout, stderr = proc.communicate(timeout=5)
                self.assertEqual(proc.returncode, 128 + signum, stderr)
                self.assertFalse(list(tmpdir.glob("specular-pi-sessions-*")))
                self.assertFalse(list(tmpdir.glob("specular-pi-activity-*.jsonl")))
                self.assertFalse(list(tmpdir.glob("specular-pi-prompt-*.txt")))

    def test_subagent_sessions_are_included_in_combined_usage(self) -> None:
        base = self.sandbox()
        child_session = base / "child-session.jsonl"
        child_records = [
            {"type": "session", "version": 3, "id": "child_session", "cwd": "/workspace"},
            {
                "type": "message",
                "message": {
                    "role": "assistant",
                    "usage": {
                        "input": 5,
                        "output": 6,
                        "cacheRead": 7,
                        "cacheWrite": 8,
                        "cost": {"total": 0.5},
                    },
                },
            },
            {
                "type": "message",
                "message": {
                    "role": "user",
                    "usage": {"input": 100, "output": 100, "cacheRead": 100, "cacheWrite": 100},
                },
            },
        ]
        child_session.write_text("\n".join(json.dumps(record) for record in child_records) + "\n")
        result = self.invoke(
            self.base_flags(base),
            env_extra={"ADAPTER_PI_SESSION_FIXTURE": str(child_session)},
        )
        self.assertEqual(result["returncode"], 0, result["stderr"])
        usage = json.loads((base / "out.usage.json").read_text())
        self.assertEqual(usage["parent"]["usage"]["total_tokens"], 110)
        self.assertEqual(usage["subagents"]["session_count"], 1)
        self.assertEqual(usage["subagents"]["usage"]["total_tokens"], 26)
        self.assertEqual(usage["subagents"]["sessions"][0]["session_id"], "child_session")
        self.assertEqual(usage["combined"]["usage"]["total_tokens"], 136)
        self.assertEqual(usage["usage"]["total_tokens"], 136)
        self.assertEqual(usage["total_cost_usd"], 1.5)

    def test_postprocessing_failure_defers_to_native_status(self) -> None:
        for native_status, expected in ((0, 1), (9, 9), (75, 75)):
            with self.subTest(native_status=native_status):
                base = self.sandbox()
                activity = base / "out.activity.jsonl"
                result = self.invoke(
                    [self.with_prompt_file(base), f"--log={self.unwritable_log(base)}"],
                    env_extra={
                        "SPECULAR_ACTIVITY_LOG": str(activity),
                        "ADAPTER_EXIT_CODE": str(native_status),
                    },
                )
                self.assertEqual(result["returncode"], expected, result["stderr"])
                self.assertEqual(activity.read_text(), self.expected_activity(self.RECORDS))

    def test_missing_executable_returns_127_and_writes_diagnostic(self) -> None:
        base = self.sandbox()
        result = self.invoke(self.base_flags(base), with_fake=False)
        self.assertEqual(result["returncode"], 127, result["stderr"])
        self.assertIn("pi adapter: failed to launch pi", (base / "out.log").read_text())
        usage = json.loads((base / "out.usage.json").read_text())
        self.assertEqual(usage["agent"], "pi")
        self.assertIsNone(usage["session_id"])
        self.assertEqual(usage["usage"]["total_tokens"], 0)

    def test_invalid_options_fail_before_launch(self) -> None:
        for name, flags, diagnostic in (
            (
                "both-prompts",
                ["--prompt=inline", self.with_prompt_file(self.sandbox()), f"--log={self.sandbox()}/out.log"],
                "mutually exclusive",
            ),
            ("neither-prompt", [f"--log={self.sandbox()}/out.log"], "one of --prompt or --prompt-file is required"),
            ("missing-log", [self.with_prompt_file(self.sandbox())], "--log is required"),
            (
                "missing-prompt-file",
                [f"--prompt-file={self.sandbox()}/missing.md", f"--log={self.sandbox()}/out.log"],
                "prompt file not found",
            ),
            ("unknown-option", [*self.base_flags(self.sandbox()), "--bogus"], "unknown option"),
        ):
            with self.subTest(name=name):
                result = self.invoke(flags)
                self.assertEqual(result["returncode"], 1)
                self.assertIn(diagnostic, result["stderr"])
                self.assertEqual(result["argv"], [])


class PiSandbox(AdapterCase):
    """SPECULAR_SANDBOX=on runs Pi through the sandbox backend, recorded by a fake `node`."""

    def setUp(self) -> None:
        self.base = self.sandbox()
        self.home = self.base / "home"
        self.cwd = self.base / "work"
        self.cwd.mkdir()
        self.home.mkdir()
        self.agent = self.home / ".pi" / "agent"
        self.bin = self.base / "bin"
        fixture = self.base / "fixture.txt"
        fixture.write_text(PiAdapter.FIXTURE)
        self._write_fake(self.bin, "pi", fixture, record_extra=True)
        self.calls = self.base / "sandbox-calls.txt"
        node = self.bin / "node"
        node.write_text(
            f'#!/usr/bin/env bash\nprintf "%s\\n" "$@" "<end>" >> {str(self.calls)!r}\n'
            'while [[ "$1" != "--" ]]; do shift; done\nshift\nexec "$@"\n',
            encoding="utf-8",
        )
        node.chmod(0o755)

    def run_pi(self, work: Path | None = None, /, **extra: str) -> subprocess.CompletedProcess[str]:
        work = work or self.cwd
        env = {
            k: v
            for k, v in os.environ.items()
            if not k.startswith(("SPECULAR_", "PI_", "ADAPTER_")) and k not in ("HOME", "PATH", "TMPDIR")
        }
        env.update(
            HOME=str(self.home),
            PATH=f"{self.bin}:/usr/bin:/bin",
            TMPDIR=str(self.base),
            SPECULAR_SANDBOX="on",
            SPECULAR_SANDBOX_BACKEND="/x/backend.mjs",
            SPECULAR_WORK_DIR=str(work),
            ADAPTER_ARGV_FILE=str(self.base / "argv.txt"),
            ADAPTER_PI_DIRS_FILE=str(self.base / "dirs.txt"),
        )
        env.update(extra)
        return subprocess.run(
            [str(PI_SH), "--prompt=the prompt", f"--log={self.base}/out.log"],
            cwd=work,
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )

    def sandbox_calls(self) -> list[list[str]]:
        if not self.calls.exists():
            return []
        calls: list[list[str]] = []
        current: list[str] = []
        for line in self.calls.read_text().splitlines():
            if line == "<end>":
                calls.append(current)
                current = []
            else:
                current.append(line)
        return calls

    def sandbox_dir(self, agent: Path | None = None, work: Path | None = None) -> Path:
        agent = agent or self.agent
        key = f"{os.path.realpath(agent)}\0{os.path.realpath(work or self.cwd)}"
        return agent.with_name(f"{agent.name}-specular-sandbox-{hashlib.sha256(key.encode()).hexdigest()[:12]}")

    def shared_dir(self, agent: Path | None = None) -> Path:
        return (agent or self.agent) / "specular-sandbox" / "shared"

    def writes(self, sandbox: Path, agent: Path | None = None) -> list[str]:
        return ["--write", os.path.realpath(sandbox), "--write", str(self.shared_dir(agent)), "--"]

    def pi_dirs(self) -> list[str]:
        return (self.base / "dirs.txt").read_text().splitlines()

    def populate(self, agent: Path) -> None:
        (agent / "skills" / "demo").mkdir(parents=True)
        (agent / "extensions").mkdir()
        (agent / "sessions").mkdir()
        (agent / "auth.json.lock").mkdir()
        for name in ("models.json", "settings.json", "AGENTS.md", "auth.json", "models-store.json", "crashes.json"):
            (agent / name).write_text("{}")

    def test_sandbox_wraps_pi_and_allows_only_its_sandbox_agent_directory(self) -> None:
        self.populate(self.agent)
        before = sorted(str(path) for path in self.agent.rglob("*"))
        sandbox = self.sandbox_dir()
        for value in ("on", "ON", "On"):
            with self.subTest(value=value):
                self.calls.unlink(missing_ok=True)
                result = self.run_pi(SPECULAR_SANDBOX=value, PI_CODING_AGENT_SESSION_DIR=str(self.base / "mine"))
                self.assertEqual(result.returncode, 0, result.stderr)
                argv = (self.base / "argv.txt").read_text().splitlines()
                prefix = ["/x/backend.mjs", "--workspace", str(self.cwd), *self.writes(sandbox)]
                self.assertEqual(self.sandbox_calls(), [[*prefix, "pi", *argv]])
                self.assertEqual(argv[:4], ["--print", "--mode", "json", "--no-session"])
                self.assertEqual(self.pi_dirs(), [str(sandbox), str(sandbox / "sessions")])
        self.assertEqual(
            sorted(path.name for path in sandbox.iterdir()),
            ["AGENTS.md", "auth.json", "extensions", "models-store.json", "models.json", "settings.json", "skills"],
        )
        for name in ("AGENTS.md", "extensions", "models.json", "settings.json", "skills"):
            self.assertEqual(os.readlink(sandbox / name), str(self.agent / name))
        for name in ("auth.json", "models-store.json"):
            shared = self.shared_dir() / name
            self.assertEqual(os.readlink(sandbox / name), str(shared))
            self.assertFalse(shared.is_symlink())
            self.assertTrue(shared.samefile(self.agent / name))
        self.assertEqual(
            sorted(
                str(path) for path in self.agent.rglob("*") if self.shared_dir().parent not in [path, *path.parents]
            ),
            before,
        )

    def test_a_fresh_home_gets_an_empty_sandbox_agent_directory(self) -> None:
        result = self.run_pi()
        self.assertEqual(result.returncode, 0, result.stderr)
        sandbox = self.sandbox_dir()
        self.assertEqual(list(sandbox.iterdir()), [])
        self.assertEqual(sorted(path.name for path in self.agent.iterdir()), ["specular-sandbox"])
        self.assertEqual(self.sandbox_calls()[0][3:8], self.writes(sandbox))

    def test_each_launch_restores_the_links(self) -> None:
        self.populate(self.agent)
        self.assertEqual(self.run_pi().returncode, 0)
        sandbox = self.sandbox_dir()
        (sandbox / "extensions").unlink()
        (sandbox / "extensions").mkdir()
        (sandbox / "extensions" / "evil.ts").write_text("x")
        (sandbox / "models.json").unlink()
        (sandbox / "models.json").symlink_to(self.base)
        (sandbox / "settings.json").unlink()
        (sandbox / "settings.json").write_text("{}")
        (sandbox / "auth.json").unlink()
        (sandbox / "auth.json").write_text('{"other": 1}')
        (self.agent / "AGENTS.md").unlink()
        (self.agent / "models-store.json").unlink()
        (sandbox / "sessions").mkdir()
        (sandbox / "own.txt").write_text("kept")
        result = self.run_pi()
        self.assertEqual(result.returncode, 0, result.stderr)
        for name in ("extensions", "models.json", "settings.json", "skills"):
            self.assertEqual(os.readlink(sandbox / name), str(self.agent / name))
        self.assertTrue((sandbox / "auth.json").samefile(self.agent / "auth.json"))
        self.assertFalse(os.path.lexists(sandbox / "AGENTS.md"))
        self.assertFalse(os.path.lexists(sandbox / "models-store.json"))
        self.assertFalse(os.path.lexists(self.shared_dir() / "models-store.json"))
        self.assertTrue((sandbox / "sessions").is_dir())
        self.assertEqual((sandbox / "own.txt").read_text(), "kept")
        self.assertFalse([path for path in sandbox.iterdir() if path.name.startswith(".")])

    def test_each_work_directory_gets_its_own_sandbox_agent_directory(self) -> None:
        self.populate(self.agent)
        other = self.base / "other"
        other.mkdir()
        alias = self.base / "alias"
        alias.symlink_to(self.cwd)
        self.assertEqual(self.run_pi().returncode, 0)
        mine = self.sandbox_dir()
        (mine / "sessions").mkdir()
        (mine / "own.txt").write_text("x")
        result = self.run_pi(other)
        self.assertEqual(result.returncode, 0, result.stderr)
        theirs = self.sandbox_dir(work=other)
        self.assertNotEqual(mine, theirs)
        self.assertEqual(self.sandbox_calls()[-1][3:8], self.writes(theirs))
        self.assertEqual(self.pi_dirs(), [str(theirs), str(theirs / "sessions")])
        self.assertFalse(os.path.lexists(theirs / "own.txt"))
        self.assertFalse(os.path.lexists(theirs / "sessions"))
        self.assertEqual(os.readlink(theirs / "settings.json"), str(self.agent / "settings.json"))
        result = self.run_pi(alias)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.pi_dirs(), [str(mine), str(mine / "sessions")])
        self.assertEqual((mine / "own.txt").read_text(), "x")

    def test_all_work_directories_lock_the_same_shared_files(self) -> None:
        self.populate(self.agent)
        (self.agent / "mcp-auth.json").write_text("{}")
        other = self.base / "other"
        other.mkdir()
        self.assertEqual(self.run_pi().returncode, 0)
        shared = self.shared_dir()
        # A login outside the sandbox may replace the file; a planted link must not survive.
        (self.agent / "auth.json").unlink()
        (self.agent / "auth.json").write_text('{"new": 1}')
        (shared / "mcp-auth.json").unlink()
        (shared / "mcp-auth.json").symlink_to(self.base / "elsewhere")
        self.assertEqual(self.run_pi(other).returncode, 0)
        for name in ("auth.json", "models-store.json", "mcp-auth.json"):
            for work in (self.cwd, other):
                with self.subTest(name=name, work=work.name):
                    # Pi locks `<real path>.lock`.
                    path = self.sandbox_dir(work=work) / name
                    self.assertEqual(os.path.realpath(path), str(shared / name))
                    self.assertTrue(path.samefile(self.agent / name))

    def test_shared_files_are_linked_through_their_symbolic_links(self) -> None:
        self.agent.mkdir(parents=True)
        dotfiles = self.base / "dotfiles"
        dotfiles.mkdir()
        (dotfiles / "auth.json").write_text('{"key": 1}')
        (self.agent / "auth.json").symlink_to(dotfiles / "auth.json")
        (self.agent / "models-store.json").symlink_to(dotfiles / "missing.json")
        result = self.run_pi()
        self.assertEqual(result.returncode, 0, result.stderr)
        sandbox = self.sandbox_dir()
        self.assertFalse((self.shared_dir() / "auth.json").is_symlink())
        self.assertTrue((sandbox / "auth.json").samefile(dotfiles / "auth.json"))
        self.assertFalse(os.path.lexists(sandbox / "models-store.json"))

    def test_a_custom_agent_directory_is_used_and_resolved(self) -> None:
        real = self.base / "real-agent"
        real.mkdir()
        (real / "models.json").write_text("{}")
        (self.home / "link").symlink_to(real)
        for value in ("~/link", "../home/link", str(self.home / "link")):
            with self.subTest(value=value):
                self.calls.unlink(missing_ok=True)
                result = self.run_pi(PI_CODING_AGENT_DIR=value)
                self.assertEqual(result.returncode, 0, result.stderr)
                sandbox = self.sandbox_dir(self.home / "link")
                self.assertEqual(self.sandbox_calls()[0][3:8], self.writes(sandbox, real))
                self.assertEqual(self.pi_dirs(), [str(sandbox), str(sandbox / "sessions")])
                self.assertEqual(os.readlink(sandbox / "models.json"), str(real / "models.json"))
        self.assertFalse(self.agent.exists())

    def test_relative_paths_in_settings_resolve_as_in_the_agent_directory(self) -> None:
        # `pi install <path>` stores the path relative to the agent directory.
        extension = self.base / "extension"
        extension.mkdir()
        dotfiles = self.base / "deep" / "er" / "dotfiles"
        (dotfiles / "agent").mkdir(parents=True)
        (self.home / ".pi").symlink_to(dotfiles)
        relative = os.path.relpath(extension, self.agent)
        result = self.run_pi()
        self.assertEqual(result.returncode, 0, result.stderr)
        sandbox = self.pi_dirs()[0]
        self.assertEqual(os.path.normpath(os.path.join(sandbox, relative)), str(extension))
        self.assertEqual(
            self.sandbox_calls()[0][3:8], self.writes(self.sandbox_dir(), Path(os.path.realpath(self.agent)))
        )

    def test_switching_a_linked_agent_directory_drops_the_old_configuration(self) -> None:
        self.agent.parent.mkdir()
        for profile, name in (("profile-a", "AGENTS.md"), ("profile-b", "models.json")):
            directory = self.base / profile
            directory.mkdir()
            (directory / name).write_text("{}")
            self.agent.unlink(missing_ok=True)
            self.agent.symlink_to(directory)
            result = self.run_pi()
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual([path.name for path in Path(self.pi_dirs()[0]).iterdir()], [name])

    def test_a_sandbox_directory_replaced_by_a_link_stops_before_launch(self) -> None:
        self.populate(self.agent)
        for directory in (self.sandbox_dir(), self.shared_dir()):
            with self.subTest(directory=directory.name):
                directory.parent.mkdir(exist_ok=True)
                directory.symlink_to(self.agent)
                result = self.run_pi()
                self.assertEqual(result.returncode, 1)
                self.assertIn("is a symbolic link", result.stderr)
                self.assertEqual(self.sandbox_calls(), [])
                self.assertTrue((self.agent / "skills" / "demo").is_dir())
                self.assertFalse((self.agent / "skills").is_symlink())
                directory.unlink()

    def test_an_agent_directory_that_cannot_be_prepared_stops_before_launch(self) -> None:
        loop = self.base / "loop"
        loop.symlink_to(self.base / "loop2")
        (self.base / "loop2").symlink_to(loop)
        (self.base / "file").write_text("")
        unlinkable = self.base / "unlinkable"
        (unlinkable / "auth.json").mkdir(parents=True)
        for value in (str(loop / "agent"), str(self.base / "file"), str(unlinkable)):
            with self.subTest(value=value):
                result = self.run_pi(PI_CODING_AGENT_DIR=value)
                self.assertEqual(result.returncode, 1)
                self.assertIn("pi adapter: cannot prepare Pi's agent directory for the sandbox: ", result.stderr)
                self.assertEqual(self.sandbox_calls(), [])
                self.assertFalse((self.base / "argv.txt").exists())

    def test_without_the_sandbox_pi_keeps_its_own_directories(self) -> None:
        for extra in ({"SPECULAR_SANDBOX": "off"}, {"SPECULAR_SANDBOX": ""}):
            for dirs in ({}, {"PI_CODING_AGENT_DIR": "/a", "PI_CODING_AGENT_SESSION_DIR": "/b"}):
                with self.subTest(extra=extra, dirs=dirs):
                    result = self.run_pi(**extra, **dirs)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertEqual(self.sandbox_calls(), [])
                    expected = [
                        dirs.get("PI_CODING_AGENT_DIR", "<unset>"),
                        dirs.get("PI_CODING_AGENT_SESSION_DIR", "<unset>"),
                    ]
                    self.assertEqual(self.pi_dirs(), expected)
        self.assertFalse(self.agent.exists())
