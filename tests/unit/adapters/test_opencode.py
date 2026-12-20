"""Behavior tests for the OpenCode adapter (opencode.sh)."""

from __future__ import annotations

import contextlib
import json
import os
import sqlite3
import subprocess
import sys
from fnmatch import fnmatchcase
from pathlib import Path
from typing import Any

from specular.adapters import opencode

from .harness import (
    OPENCODE_SH,
    AdapterCase,
    AdapterRun,
)


class OpenCodeAdapter(AdapterCase):
    CMD = [str(OPENCODE_SH)]
    RECORDS = [
        {
            "type": "text",
            "sessionID": "ses_first",
            "part": {"type": "text", "text": "finished"},
        },
        {
            "type": "step_finish",
            "sessionID": "ses_first",
            "part": {
                "tokens": {
                    "input": 10,
                    "output": 20,
                    "reasoning": 30,
                    "cache": {"read": 40, "write": 50},
                },
                "cost": 0.25,
                "reason": "tool-calls",
            },
        },
        {
            "type": "step_finish",
            "sessionID": "ses_later",
            "part": {
                "tokens": {
                    "input": 1,
                    "output": 2,
                    "reasoning": 3,
                    "cache": {"read": 4, "write": 5},
                },
                "cost": 0.75,
                "reason": "stop",
            },
        },
    ]
    FIXTURE = "\n".join(json.dumps(record) for record in RECORDS) + "\n"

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
            fake_name="opencode",
            fixture_text=self.FIXTURE,
            record_extra=True,
            env_extra=env_extra,
            with_fake=with_fake,
        )

    def base_flags(self, base: Path) -> list[str]:
        return [self.with_prompt_file(base), f"--log={base}/out.log"]

    def _failed_run(self, fixture_text: str, exit_code: str) -> AdapterRun:
        base = self.sandbox()
        return self.run_adapter(
            self.CMD,
            self.base_flags(base),
            fake_name="opencode",
            fixture_text=fixture_text,
            env_extra={"ADAPTER_EXIT_CODE": exit_code},
            run_dir=base,
        )

    def test_failed_cli_reports_its_last_diagnostic_on_stderr(self) -> None:
        # Not logged in, unknown model, and similar failures end with a plain
        # diagnostic; without it on stderr only the phase log shows the reason.
        fixture = self.FIXTURE + "Warning: retrying\nError: Model not found: no-such/model\n\n"
        result = self._failed_run(fixture, "3")
        self.assertEqual(result["returncode"], 3)
        # Two lines follow the last JSON event, so the line names the log with the rest.
        self.assertRegex(
            result["stderr"],
            r"opencode adapter: CLI exited with status 3: Error: Model not found: no-such/model "
            r"\(2 lines; full message in /\S+/out\.log\)\n",
        )
        self.assertNotIn("Warning: retrying", result["stderr"])

    def test_failed_cli_without_a_diagnostic_adds_nothing_to_stderr(self) -> None:
        result = self._failed_run(self.FIXTURE, "3")
        self.assertEqual(result["returncode"], 3)
        self.assertNotIn("CLI exited with status", result["stderr"])

    def test_successful_cli_does_not_echo_plain_output(self) -> None:
        result = self._failed_run("note: plain output\n" + self.FIXTURE, "0")
        self.assertEqual(result["returncode"], 0, result["stderr"])
        self.assertNotIn("note: plain output", result["stderr"])

    def test_resume_state_captures_then_resumes_exact_opencode_session(self) -> None:
        base = self.sandbox()
        state = base / "resume.json"
        session_id = "ses_exact"
        fixture = "\n".join(
            [
                json.dumps(
                    {
                        "type": "text",
                        "sessionID": session_id,
                        "part": {"type": "text", "text": "finished"},
                    }
                ),
                json.dumps(
                    {
                        "type": "step_finish",
                        "sessionID": session_id,
                        "part": {"tokens": {}, "cost": 0, "reason": "stop"},
                    }
                ),
            ]
        )
        flags = [*self.base_flags(base), f"--resume-state={state}"]

        fresh = self.run_adapter(
            self.CMD,
            flags,
            fake_name="opencode",
            fixture_text=fixture,
            record_extra=True,
            run_dir=base,
        )
        self.assertEqual(fresh["returncode"], 0, fresh["stderr"])
        self.assertNotIn("--session", fresh["argv"])
        self.assertEqual(json.loads(state.read_text())["session_id"], session_id)

        resumed = self.run_adapter(
            self.CMD,
            flags,
            fake_name="opencode",
            fixture_text=fixture,
            record_extra=True,
            run_dir=base,
        )
        self.assertEqual(resumed["returncode"], 0, resumed["stderr"])
        index = resumed["argv"].index("--session")
        self.assertEqual(resumed["argv"][index + 1], session_id)
        self.assertNotIn("--continue", resumed["argv"])

    def test_resume_state_binding_mismatch_fails_before_opencode_launch(self) -> None:
        base = self.sandbox()
        state = base / "resume.json"
        state.write_text(
            json.dumps(
                {
                    "version": 1,
                    "adapter": "opencode",
                    "session_id": "ses_exact",
                    "cwd": str(base),
                    "model": "old-model",
                    "effort": "",
                }
            )
        )
        result = self.run_adapter(
            self.CMD,
            [*self.base_flags(base), "--model=new-model", f"--resume-state={state}"],
            fake_name="opencode",
            fixture_text=self.FIXTURE,
            record_extra=True,
            run_dir=base,
        )
        self.assertEqual(result["returncode"], 1)
        self.assertIn("resume state", result["stderr"])
        self.assertEqual(result["argv"], [])

    def test_resume_state_symlink_fails_before_opencode_launch(self) -> None:
        base = self.sandbox()
        target = base / "target.json"
        target.write_text(
            json.dumps(
                {
                    "version": 1,
                    "adapter": "opencode",
                    "session_id": "ses_first",
                    "cwd": str(base),
                    "model": "",
                    "effort": "",
                }
            )
        )
        state = base / "resume.json"
        state.symlink_to(target)
        result = self.run_adapter(
            self.CMD,
            [*self.base_flags(base), f"--resume-state={state}"],
            fake_name="opencode",
            fixture_text=self.FIXTURE,
            record_extra=True,
            run_dir=base,
        )
        self.assertEqual(result["returncode"], 1)
        self.assertIn("not a regular file", result["stderr"])
        self.assertEqual(result["argv"], [])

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

    def test_command_construction_from_environment(self) -> None:
        base = self.sandbox()
        result = self.invoke(
            self.base_flags(base),
            env_extra={
                "OPENCODE_MODEL": "zai-coding-plan/glm-5.2",
                "OPENCODE_EFFORT": "high",
            },
        )
        self.assertEqual(result["returncode"], 0, result["stderr"])
        self.assertEqual(
            result["argv"],
            [
                "run",
                "--format=json",
                "--thinking",
                "--dangerously-skip-permissions",
                "--model",
                "zai-coding-plan/glm-5.2",
                "--variant",
                "high",
            ],
        )
        self.assertEqual(result["stdin"], "the prompt\n")
        self.assertEqual(result["modelenv"], "<unset>")
        self.assertEqual(result["effortenv"], "<unset>")
        self.assertEqual(result["vcsenv"], "git")

    def test_external_specular_and_artifact_paths_are_allowed(self) -> None:
        base = self.sandbox()
        specular_root = base / "Specular"
        target_repo = base / "target"
        work_dir = base / "run" / "kilo" / ".specular-output"
        result = self.invoke(
            self.base_flags(base),
            env_extra={
                "SPECULAR_ROOT": str(specular_root),
                "SPECULAR_TARGET_REPO_DIR": str(target_repo),
                "SPECULAR_WORK_DIR": str(work_dir),
            },
        )

        self.assertEqual(result["returncode"], 0, result["stderr"])
        self.assertEqual(result["configdir"], "<unset>")
        external = json.loads(result["opencode_permission"])["external_directory"]
        self.assertEqual(external[str(specular_root)], "allow")
        self.assertEqual(external[f"{specular_root}/**"], "allow")
        self.assertEqual(external[str(target_repo)], "allow")
        self.assertEqual(external[f"{target_repo}/**"], "allow")
        self.assertEqual(external[str(work_dir)], "allow")
        self.assertEqual(external[f"{work_dir}/**"], "allow")

    def test_native_config_is_not_copied_or_rebased(self) -> None:
        base = self.sandbox()
        config_path = base / "config" / "custom.jsonc"
        config_path.parent.mkdir()
        config_text = """{
  // OpenCode accepts JSONC and resolves these relative to this file.
  \"plugin\": [\"./plugin.js\"],
  \"instructions\": [\"{file:./instructions.md}\"],
}
"""
        config_path.write_text(config_text)

        result = self.invoke(
            self.base_flags(base),
            env_extra={"OPENCODE_CONFIG": str(config_path)},
        )

        self.assertEqual(result["returncode"], 0, result["stderr"])
        self.assertEqual(result["configdir"], str(config_path))
        self.assertEqual(result["opencode_config"], config_text)
        self.assertIn("external_directory", json.loads(result["opencode_permission"]))

    def test_native_permission_override_is_preserved(self) -> None:
        base = self.sandbox()
        result = self.invoke(
            self.base_flags(base),
            env_extra={
                "SPECULAR_ROOT": str(base / "Specular"),
                "OPENCODE_PERMISSION": json.dumps(
                    {
                        "bash": "deny",
                        "external_directory": {"*": "deny", "/keep-denied": "deny"},
                    }
                ),
            },
        )

        self.assertEqual(result["returncode"], 0, result["stderr"])
        permission = json.loads(result["opencode_permission"])
        self.assertEqual(permission["bash"], "deny")
        self.assertEqual(permission["external_directory"]["*"], "deny")
        self.assertEqual(permission["external_directory"]["/keep-denied"], "deny")
        self.assertEqual(permission["external_directory"][str(base / "Specular")], "allow")

    def test_native_specific_rules_win_by_opencode_last_match_order(self) -> None:
        base = self.sandbox()
        specular_root = base / "Specular"
        private = specular_root / "private"
        exception = private / "allowed"
        result = self.invoke(
            self.base_flags(base),
            env_extra={
                "SPECULAR_ROOT": str(specular_root),
                "OPENCODE_PERMISSION": json.dumps(
                    {
                        "external_directory": {
                            "*": "deny",
                            f"{private}/**": "deny",
                            f"{exception}/**": "allow",
                        }
                    }
                ),
            },
        )

        self.assertEqual(result["returncode"], 0, result["stderr"])
        rules = json.loads(result["opencode_permission"])["external_directory"]

        def last_match(path: Path) -> str | None:
            actions = [action for pattern, action in rules.items() if fnmatchcase(str(path), pattern)]
            return actions[-1] if actions else None

        self.assertEqual(last_match(specular_root / "public" / "file.txt"), "allow")
        self.assertEqual(last_match(private / "secret.txt"), "deny")
        self.assertEqual(last_match(exception / "kept.txt"), "allow")

    def test_native_rule_order_and_same_pattern_are_preserved(self) -> None:
        base = self.sandbox()
        specular_root = base / "Specular"
        unrelated = base / "unrelated"
        target_pattern = f"{specular_root}/**"
        native_rules = {
            f"{unrelated}/**": "allow",
            "*": "deny",
            target_pattern: "deny",
        }
        result = self.invoke(
            self.base_flags(base),
            env_extra={
                "SPECULAR_ROOT": str(specular_root),
                "OPENCODE_PERMISSION": json.dumps({"external_directory": native_rules}),
            },
        )

        self.assertEqual(result["returncode"], 0, result["stderr"])
        rules = json.loads(result["opencode_permission"])["external_directory"]
        self.assertEqual([pattern for pattern in rules if pattern in native_rules], list(native_rules))
        self.assertEqual(rules[target_pattern], "deny")

        def last_match(path: Path) -> str | None:
            actions = [action for pattern, action in rules.items() if fnmatchcase(str(path), pattern)]
            return actions[-1] if actions else None

        # The catch-all originally followed this allow, so it must still win.
        self.assertEqual(last_match(unrelated / "file.txt"), "deny")
        # A native rule identical to a generated pattern keeps its deny value.
        self.assertEqual(last_match(specular_root / "private.txt"), "deny")

    def test_scalar_native_permission_becomes_catch_all(self) -> None:
        base = self.sandbox()
        result = self.invoke(
            self.base_flags(base),
            env_extra={
                "SPECULAR_ROOT": str(base / "Specular"),
                "OPENCODE_PERMISSION": json.dumps("deny"),
            },
        )

        self.assertEqual(result["returncode"], 0, result["stderr"])
        permission = json.loads(result["opencode_permission"])
        self.assertEqual(permission["*"], "deny")
        self.assertEqual(permission["external_directory"][str(base / "Specular")], "allow")

    def test_prompt_file_and_large_prompt_use_stdin(self) -> None:
        for prompt in ("prompt from file\n", "x" * 200_000):
            with self.subTest(size=len(prompt)):
                base = self.sandbox()
                result = self.invoke([self.with_prompt_file(base, prompt), f"--log={base}/out.log"])
                self.assertEqual(result["returncode"], 0, result["stderr"])
                self.assertEqual(result["stdin"], prompt)
                self.assertEqual(
                    result["argv"],
                    ["run", "--format=json", "--thinking", "--dangerously-skip-permissions"],
                )

    def test_direct_prompt_uses_stdin(self) -> None:
        base = self.sandbox()
        result = self.invoke(["--prompt=the prompt\n", f"--log={base}/out.log"])
        self.assertEqual(result["returncode"], 0, result["stderr"])
        self.assertEqual(result["stdin"], "the prompt\n")
        self.assertEqual(
            result["argv"],
            ["run", "--format=json", "--thinking", "--dangerously-skip-permissions"],
        )

    def test_compatibility_flags_are_accepted_but_not_forwarded(self) -> None:
        base = self.sandbox()
        result = self.invoke(self.base_flags(base) + ["--max-turns=8", "--background", "--claude-alias=profile"])
        self.assertEqual(result["returncode"], 0, result["stderr"])
        self.assertEqual(
            result["argv"],
            ["run", "--format=json", "--thinking", "--dangerously-skip-permissions"],
        )

    def test_flag_values_override_environment_defaults(self) -> None:
        base = self.sandbox()
        result = self.invoke(
            self.base_flags(base) + ["--model=flag-model", "--effort=max"],
            env_extra={"OPENCODE_MODEL": "env-model", "OPENCODE_EFFORT": "low"},
        )
        self.assertEqual(
            result["argv"],
            [
                "run",
                "--format=json",
                "--thinking",
                "--dangerously-skip-permissions",
                "--model",
                "flag-model",
                "--variant",
                "max",
            ],
        )
        self.assertEqual(result["modelenv"], "<unset>")
        self.assertEqual(result["effortenv"], "<unset>")

    def test_explicit_empty_model_and_effort_clear_environment_defaults(self) -> None:
        base = self.sandbox()
        result = self.invoke(
            self.base_flags(base) + ["--model=", "--effort="],
            env_extra={"OPENCODE_MODEL": "env-model", "OPENCODE_EFFORT": "low"},
        )
        self.assertEqual(result["returncode"], 0, result["stderr"])
        self.assertEqual(
            result["argv"],
            ["run", "--format=json", "--thinking", "--dangerously-skip-permissions"],
        )
        self.assertEqual(result["modelenv"], "<unset>")
        self.assertEqual(result["effortenv"], "<unset>")

    def test_stream_and_normalized_usage_reach_sidecars(self) -> None:
        base = self.sandbox()
        activity = base / "out.activity.jsonl"
        result = self.invoke(
            self.base_flags(base),
            env_extra={"SPECULAR_ACTIVITY_LOG": str(activity)},
        )
        self.assertEqual(result["returncode"], 0, result["stderr"])
        self.assertEqual(activity.read_text(), self.FIXTURE)
        self.assertEqual((base / "out.log").read_text(), "finished\n")
        parent_usage = {
            "input_tokens": 11,
            "cached_input_tokens": 44,
            "cache_write_input_tokens": 55,
            "output_tokens": 22,
            "reasoning_output_tokens": 33,
            "total_tokens": 132,
        }
        self.assertEqual(
            json.loads((base / "out.usage.json").read_text()),
            {
                "agent": "opencode",
                "session_id": "ses_first",
                "session_file": None,
                "total_cost_usd": 1.0,
                "usage": parent_usage,
                "usage_scope": "partial",
                "usage_complete": False,
                "usage_warning": "OpenCode session database unavailable",
                "parent": {
                    "session_id": "ses_first",
                    "total_cost_usd": 1.0,
                    "usage": parent_usage,
                },
                "subagents": {
                    "complete": False,
                    "session_count": 0,
                    "total_cost_usd": None,
                    "usage": {
                        "input_tokens": 0,
                        "cached_input_tokens": 0,
                        "cache_write_input_tokens": 0,
                        "output_tokens": 0,
                        "reasoning_output_tokens": 0,
                        "total_tokens": 0,
                    },
                    "sessions": [],
                },
                "combined": {"complete": False, "total_cost_usd": 1.0, "usage": parent_usage},
            },
        )

    def test_subagent_sessions_are_included_in_combined_usage(self) -> None:
        base = self.sandbox()
        data_home = base / "xdg-data"
        database_path = data_home / "opencode" / "opencode.db"
        database_path.parent.mkdir(parents=True)
        with sqlite3.connect(database_path) as database:
            database.executescript(
                """
                CREATE TABLE session (id TEXT PRIMARY KEY, parent_id TEXT);
                CREATE TABLE part (
                    id TEXT PRIMARY KEY,
                    session_id TEXT,
                    time_created INTEGER,
                    data TEXT
                );
                """
            )
            database.executemany(
                "INSERT INTO session (id, parent_id) VALUES (?, ?)",
                (
                    ("ses_first", None),
                    ("child_a", "ses_first"),
                    ("child_b", "child_a"),
                    ("unrelated", None),
                    ("unrelated_child", "unrelated"),
                ),
            )
            database.executemany(
                "INSERT INTO part (id, session_id, time_created, data) VALUES (?, ?, ?, ?)",
                (
                    (
                        "part_a",
                        "child_a",
                        1,
                        json.dumps(
                            {
                                "type": "step-finish",
                                "cost": 0.5,
                                "tokens": {
                                    "input": 5,
                                    "output": 6,
                                    "reasoning": 2,
                                    "cache": {"read": 7, "write": 8},
                                },
                            }
                        ),
                    ),
                    (
                        "part_b",
                        "child_b",
                        2,
                        json.dumps(
                            {
                                "type": "step-finish",
                                "cost": 0.25,
                                "tokens": {
                                    "input": 1,
                                    "output": 2,
                                    "reasoning": 1,
                                    "cache": {"read": 3, "write": 4},
                                },
                            }
                        ),
                    ),
                    (
                        "part_unrelated",
                        "unrelated_child",
                        3,
                        json.dumps(
                            {
                                "type": "step-finish",
                                "tokens": {"input": 1000, "output": 1000},
                            }
                        ),
                    ),
                ),
            )

        result = self.invoke(
            self.base_flags(base),
            env_extra={"XDG_DATA_HOME": str(data_home)},
        )
        self.assertEqual(result["returncode"], 0, result["stderr"])
        usage = json.loads((base / "out.usage.json").read_text())
        self.assertEqual(usage["parent"]["usage"]["total_tokens"], 132)
        self.assertEqual(usage["usage_scope"], "combined")
        self.assertTrue(usage["usage_complete"])
        self.assertTrue(usage["subagents"]["complete"])
        self.assertEqual(usage["subagents"]["session_count"], 2)
        self.assertEqual(usage["subagents"]["usage"]["total_tokens"], 36)
        self.assertEqual(
            [session["session_id"] for session in usage["subagents"]["sessions"]],
            ["child_a", "child_b"],
        )
        self.assertEqual(usage["combined"]["usage"]["total_tokens"], 168)
        self.assertEqual(usage["usage"]["total_tokens"], 168)
        self.assertEqual(usage["total_cost_usd"], 1.75)

    def test_unrelated_session_database_is_reported_as_partial_usage(self) -> None:
        base = self.sandbox()
        data_home = base / "xdg-data"
        database_path = data_home / "opencode" / "opencode.db"
        database_path.parent.mkdir(parents=True)
        with sqlite3.connect(database_path) as database:
            database.executescript(
                """
                CREATE TABLE session (id TEXT PRIMARY KEY, parent_id TEXT);
                CREATE TABLE part (
                    id TEXT PRIMARY KEY,
                    session_id TEXT,
                    time_created INTEGER,
                    data TEXT
                );
                INSERT INTO session (id, parent_id) VALUES ('another_session', NULL);
                """
            )

        result = self.invoke(
            self.base_flags(base),
            env_extra={"XDG_DATA_HOME": str(data_home)},
        )
        self.assertEqual(result["returncode"], 0, result["stderr"])
        usage = json.loads((base / "out.usage.json").read_text())
        self.assertEqual(usage["usage_scope"], "partial")
        self.assertFalse(usage["usage_complete"])
        self.assertEqual(
            usage["usage_warning"],
            "OpenCode parent session not found in session database",
        )

    def test_structured_policy_block_maps_to_shared_status(self) -> None:
        base = self.sandbox()
        records = [
            {
                "type": "error",
                "sessionID": "ses_blocked",
                "error": {
                    "name": "APIError",
                    "data": {
                        "code": "content_policy_violation",
                        "message": "Output blocked by content filtering policy",
                        "statusCode": 400,
                    },
                },
            },
            {
                "type": "step_finish",
                "sessionID": "ses_blocked",
                "part": {"type": "step-finish", "reason": "stop", "tokens": {}},
            },
        ]
        result = self.run_adapter(
            self.CMD,
            self.base_flags(base),
            fake_name="opencode",
            fixture_text="\n".join(json.dumps(record) for record in records) + "\n",
            env_extra={"ADAPTER_EXIT_CODE": "1"},
            record_extra=True,
        )
        self.assertEqual(result["returncode"], 76, result["stderr"])

    def test_plain_policy_diagnostic_uses_failed_cli_status(self) -> None:
        fixture = "\n".join(
            [
                json.dumps({"type": "step_start", "sessionID": "ses_blocked", "part": {}}),
                "HTTP 400: This content was flagged for possible cybersecurity risk.",
            ]
        )
        for native_rc, expected in (("9", 76), ("75", 75)):
            with self.subTest(native_rc=native_rc):
                base = self.sandbox()
                result = self.run_adapter(
                    self.CMD,
                    self.base_flags(base),
                    fake_name="opencode",
                    fixture_text=fixture,
                    env_extra={"ADAPTER_EXIT_CODE": native_rc},
                    record_extra=True,
                )
                self.assertEqual(result["returncode"], expected, result["stderr"])

    def test_structured_transient_failure_maps_to_resume_status(self) -> None:
        fixture = json.dumps(
            {
                "type": "error",
                "sessionID": "ses_capacity",
                "error": {
                    "name": "APIError",
                    "data": {
                        "code": "model_at_capacity",
                        "message": "Selected model is at capacity. Please try again.",
                        "statusCode": 503,
                    },
                },
            }
        )
        for native_rc, expected in (("0", 74), ("9", 74), ("75", 75), ("76", 76)):
            with self.subTest(native_rc=native_rc):
                base = self.sandbox()
                result = self.run_adapter(
                    self.CMD,
                    self.base_flags(base),
                    fake_name="opencode",
                    fixture_text=fixture,
                    env_extra={"ADAPTER_EXIT_CODE": native_rc},
                    record_extra=True,
                )
                self.assertEqual(result["returncode"], expected, result["stderr"])

    def test_camel_case_transport_error_maps_to_resume_status(self) -> None:
        base = self.sandbox()
        fixture = json.dumps(
            {
                "type": "error",
                "sessionID": "ses_transport",
                "error": {"name": "APIConnectionError"},
            }
        )
        result = self.run_adapter(
            self.CMD,
            self.base_flags(base),
            fake_name="opencode",
            fixture_text=fixture,
            env_extra={"ADAPTER_EXIT_CODE": "9"},
            record_extra=True,
        )
        self.assertEqual(result["returncode"], 74, result["stderr"])

    def test_plain_transient_diagnostic_requires_failed_cli_status(self) -> None:
        fixture = "\n".join(
            [
                json.dumps({"type": "step_start", "sessionID": "ses_capacity", "part": {}}),
                "Selected model is at capacity. Please try again.",
            ]
        )
        for native_rc, expected in (("9", 74), ("75", 75), ("76", 76), ("0", 1)):
            with self.subTest(native_rc=native_rc):
                base = self.sandbox()
                result = self.run_adapter(
                    self.CMD,
                    self.base_flags(base),
                    fake_name="opencode",
                    fixture_text=fixture,
                    env_extra={"ADAPTER_EXIT_CODE": native_rc},
                    record_extra=True,
                )
                self.assertEqual(result["returncode"], expected, result["stderr"])

    def test_policy_error_followed_by_new_output_and_stop_is_recovered(self) -> None:
        base = self.sandbox()
        records = [
            {
                "type": "error",
                "sessionID": "ses_recovered",
                "error": {"data": {"code": "cyber_policy", "message": "content policy blocked response"}},
            },
            {
                "type": "text",
                "sessionID": "ses_recovered",
                "part": {"type": "text", "text": "continued successfully"},
            },
            {
                "type": "step_finish",
                "sessionID": "ses_recovered",
                "part": {"type": "step-finish", "reason": "stop", "tokens": {}},
            },
        ]
        result = self.run_adapter(
            self.CMD,
            self.base_flags(base),
            fake_name="opencode",
            fixture_text="\n".join(json.dumps(record) for record in records) + "\n",
            record_extra=True,
        )
        self.assertEqual(result["returncode"], 0, result["stderr"])

    def test_transient_error_followed_by_new_empty_step_and_stop_is_recovered(self) -> None:
        base = self.sandbox()
        records = [
            {
                "type": "error",
                "sessionID": "ses_recovered",
                "error": {"name": "OverloadedError"},
            },
            {
                "type": "step_start",
                "sessionID": "ses_recovered",
                "part": {"type": "step-start"},
            },
            {
                "type": "step_finish",
                "sessionID": "ses_recovered",
                "part": {"type": "step-finish", "reason": "stop", "tokens": {}},
            },
        ]
        result = self.run_adapter(
            self.CMD,
            self.base_flags(base),
            fake_name="opencode",
            fixture_text="\n".join(json.dumps(record) for record in records) + "\n",
            record_extra=True,
        )
        self.assertEqual(result["returncode"], 0, result["stderr"])

    def test_native_rate_limit_wins_over_structured_policy_block(self) -> None:
        base = self.sandbox()
        fixture = json.dumps(
            {
                "type": "error",
                "sessionID": "ses_blocked",
                "error": {"data": {"code": "cyber_policy", "message": "content policy blocked response"}},
            }
        )
        result = self.run_adapter(
            self.CMD,
            self.base_flags(base),
            fake_name="opencode",
            fixture_text=fixture,
            env_extra={"ADAPTER_EXIT_CODE": "75"},
            record_extra=True,
        )
        self.assertEqual(result["returncode"], 75, result["stderr"])

    def test_structured_rate_limit_maps_native_failure_to_retry_status(self) -> None:
        base = self.sandbox()
        records = [
            {
                "type": "error",
                "sessionID": "ses_limited",
                "error": {
                    "name": "APIError",
                    "data": {
                        "message": "quota exhausted",
                        "statusCode": 429,
                        "isRetryable": True,
                    },
                },
            },
            {
                "type": "step_finish",
                "sessionID": "ses_limited",
                "part": {"type": "step-finish", "reason": "stop", "tokens": {}},
            },
        ]
        result = self.run_adapter(
            self.CMD,
            self.base_flags(base),
            fake_name="opencode",
            fixture_text="\n".join(json.dumps(record) for record in records) + "\n",
            env_extra={"ADAPTER_EXIT_CODE": "1"},
            record_extra=True,
        )
        self.assertEqual(result["returncode"], 75, result["stderr"])
        self.assertIn("rate limit hit", result["stderr"])

    def test_plan_usage_limit_maps_to_retry_status(self) -> None:
        # OpenCode Go's limit messages name a usage limit, not a rate limit.
        base = self.sandbox()
        record = {
            "type": "error",
            "sessionID": "ses_go",
            "error": {"name": "APIError", "data": {"message": "5-hour usage limit reached. Resets in 2h13m."}},
        }
        result = self.run_adapter(
            self.CMD,
            self.base_flags(base),
            fake_name="opencode",
            fixture_text=json.dumps(record) + "\n",
            env_extra={"ADAPTER_EXIT_CODE": "1"},
            record_extra=True,
        )
        self.assertEqual(result["returncode"], 75, result["stderr"])

    def test_rate_limit_phrase_in_agent_text_is_not_a_retry_signal(self) -> None:
        base = self.sandbox()
        records = [
            {
                "type": "text",
                "sessionID": "ses_success",
                "part": {"type": "text", "text": "The old log said HTTP 429 quota exhausted."},
            },
            {
                "type": "step_finish",
                "sessionID": "ses_success",
                "part": {"type": "step-finish", "reason": "stop", "tokens": {}},
            },
        ]
        result = self.run_adapter(
            self.CMD,
            self.base_flags(base),
            fake_name="opencode",
            fixture_text="\n".join(json.dumps(record) for record in records) + "\n",
            record_extra=True,
        )
        self.assertEqual(result["returncode"], 0, result["stderr"])

    def test_native_failures_are_preserved(self) -> None:
        for native_status in (9, 75):
            with self.subTest(native_status=native_status):
                base = self.sandbox()
                result = self.invoke(
                    self.base_flags(base),
                    env_extra={"ADAPTER_EXIT_CODE": str(native_status)},
                )
                self.assertEqual(result["returncode"], native_status, result["stderr"])

    def test_native_retry_statuses_are_not_passed_through(self) -> None:
        for native_status in (72, 74):
            with self.subTest(native_status=native_status):
                base = self.sandbox()
                result = self.invoke(
                    self.base_flags(base),
                    env_extra={"ADAPTER_EXIT_CODE": str(native_status)},
                )
                self.assertEqual(result["returncode"], 1, result["stderr"])

    def test_incomplete_terminal_event_overrides_zero_native_exit(self) -> None:
        for name, fixture, diagnostic in (
            (
                "tool-calls",
                json.dumps(
                    {
                        "type": "step_finish",
                        "sessionID": "ses_incomplete",
                        "part": {"type": "step-finish", "reason": "tool-calls", "tokens": {}},
                    }
                ),
                "tool-calls",
            ),
            ("missing", json.dumps({"type": "text", "part": {"type": "text", "text": "partial"}}), "without"),
        ):
            with self.subTest(name=name):
                base = self.sandbox()
                result = self.run_adapter(
                    self.CMD,
                    self.base_flags(base),
                    fake_name="opencode",
                    fixture_text=fixture,
                    record_extra=True,
                )
                self.assertEqual(result["returncode"], 1, result["stderr"])
                self.assertIn(diagnostic, result["stderr"])

    def test_tool_error_is_preserved_in_readable_log(self) -> None:
        base = self.sandbox()
        records = [
            {
                "type": "tool_use",
                "sessionID": "ses_recovered",
                "part": {
                    "type": "tool",
                    "tool": "write",
                    "state": {
                        "status": "error",
                        "input": {"path": "/blocked/file"},
                        "error": "Permission denied: write access rejected",
                    },
                },
            },
            {
                "type": "step_finish",
                "sessionID": "ses_recovered",
                "part": {"type": "step-finish", "reason": "stop", "tokens": {}},
            },
        ]
        result = self.run_adapter(
            self.CMD,
            self.base_flags(base),
            fake_name="opencode",
            fixture_text="\n".join(json.dumps(record) for record in records) + "\n",
            record_extra=True,
        )
        self.assertEqual(result["returncode"], 0, result["stderr"])
        self.assertEqual(
            (base / "out.log").read_text(),
            "editing /blocked/file\nadapter tool error: write: Permission denied: write access rejected\n",
        )

    def test_raw_activity_failure_does_not_fail_adapter(self) -> None:
        base = self.sandbox()
        activity = base / "bad-activity"
        activity.mkdir()
        result = self.invoke(
            self.base_flags(base),
            env_extra={"SPECULAR_ACTIVITY_LOG": str(activity)},
        )
        self.assertEqual(result["returncode"], 0, result["stderr"])
        self.assertIn("activity log", result["stderr"])
        self.assertEqual((base / "out.log").read_text(), "finished\n")

    def test_missing_executable_returns_127_and_writes_diagnostic(self) -> None:
        base = self.sandbox()
        result = self.invoke(self.base_flags(base), with_fake=False)
        self.assertEqual(result["returncode"], 127, result["stderr"])
        self.assertIn("opencode adapter: failed to launch opencode", (base / "out.log").read_text())
        usage = json.loads((base / "out.usage.json").read_text())
        self.assertEqual(usage["agent"], "opencode")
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


class OpenCodeSubagentRounds(AdapterCase):
    def setUp(self) -> None:
        self.base = self.sandbox()
        self.database = self.base / "data" / "opencode" / "opencode.db"
        stub = self.base / "bin" / "opencode"
        stub.parent.mkdir()
        stub.write_text(
            f"#!{sys.executable}\n"
            "import json, os, sqlite3, sys\n"
            "sys.stdin.read()\n"
            "path = os.environ['OPENCODE_DB']\n"
            "try:\n"
            "    sqlite3.connect(path).execute('SELECT 1 FROM sqlite_master').fetchall()\n"
            "except sqlite3.DatabaseError:\n"
            "    os.unlink(path)\n"
            "db = sqlite3.connect(path)\n"
            "db.execute('CREATE TABLE IF NOT EXISTS session (id TEXT PRIMARY KEY, parent_id TEXT)')\n"
            "db.execute('CREATE TABLE IF NOT EXISTS part (id TEXT PRIMARY KEY, session_id TEXT, time_created INTEGER, data TEXT)')\n"
            "db.execute('INSERT OR IGNORE INTO session VALUES (?, NULL)', ('ses_p',))\n"
            "for part_id, session_id, parent_id, tokens in json.loads(os.environ['NEW_STEPS']):\n"
            "    db.execute('INSERT OR IGNORE INTO session VALUES (?, ?)', (session_id, parent_id))\n"
            "    step = {'type': 'step-finish', 'cost': tokens / 100, 'tokens': {'input': tokens, 'output': 0}}\n"
            "    db.execute('INSERT INTO part VALUES (?, ?, 0, ?)', (part_id, session_id, json.dumps(step)))\n"
            "db.commit()\n"
            "step = {'type': 'step-finish', 'reason': 'stop', 'cost': 0.1, 'tokens': {'input': 10, 'output': 0}}\n"
            "print(json.dumps({'type': 'step_finish', 'sessionID': 'ses_p', 'part': step}))\n"
        )
        stub.chmod(0o755)

    def launch(
        self, new_steps: list[tuple[str, str, str, int]]
    ) -> tuple[subprocess.CompletedProcess[str], dict[str, Any]]:
        env = {
            "PATH": f"{self.base / 'bin'}:/usr/bin:/bin",
            "HOME": str(self.base / "home"),
            "XDG_DATA_HOME": str(self.base / "data"),
            "OPENCODE_DB": str(self.database),
            "NEW_STEPS": json.dumps(new_steps),
        }
        self.database.parent.mkdir(parents=True, exist_ok=True)
        log = self.base / "main.log"
        result = subprocess.run(
            [*OpenCodeAdapter.CMD, "--prompt=go", f"--log={log}", f"--resume-state={self.base / 'resume.json'}"],
            env=env,
            cwd=self.base,
            capture_output=True,
            text=True,
            check=False,
        )
        return result, json.loads(log.with_suffix(".usage.json").read_text())

    def test_each_round_counts_only_its_own_subagent_steps(self) -> None:
        first, usage = self.launch([("prt_1", "ses_c1", "ses_p", 100)])
        self.assertEqual(first.returncode, 0, first.stderr)
        self.assertEqual(usage["subagents"]["usage"]["total_tokens"], 100)

        steps = [("prt_2", "ses_c1", "ses_p", 7), ("prt_3", "ses_c2", "ses_c1", 20), ("prt_4", "ses_c3", "ses_p", 3)]
        second, usage = self.launch(steps)
        self.assertEqual(second.returncode, 0, second.stderr)
        self.assertEqual(usage["parent"]["usage"]["total_tokens"], 10)
        self.assertEqual(usage["subagents"]["usage"]["total_tokens"], 30)
        self.assertEqual([s["session_id"] for s in usage["subagents"]["sessions"]], ["ses_c1", "ses_c2", "ses_c3"])
        self.assertEqual(usage["subagents"]["sessions"][0]["usage"]["total_tokens"], 7)
        self.assertEqual(usage["usage"]["total_tokens"], 40)
        self.assertAlmostEqual(usage["total_cost_usd"], 0.4)
        self.assertTrue(usage["usage_complete"])

        third, usage = self.launch([])
        self.assertEqual(third.returncode, 0, third.stderr)
        self.assertEqual(usage["subagents"]["usage"]["total_tokens"], 0)
        self.assertEqual(usage["subagents"]["sessions"], [])
        self.assertEqual(usage["usage"]["total_tokens"], 10)
        self.assertTrue(usage["usage_complete"])

    def test_unreadable_database_before_a_resume_marks_usage_incomplete(self) -> None:
        for name, break_database in (
            ("missing", lambda: self.database.unlink()),
            ("not a database", lambda: self.database.write_text("not sqlite\n")),
            ("symlink loop", self._loop_database),
            ("parent session missing", self._drop_parent),
        ):
            with self.subTest(name=name):
                self.database.unlink(missing_ok=True)
                (self.base / "resume.json").unlink(missing_ok=True)
                first, _ = self.launch([("prt_1", "ses_c1", "ses_p", 100)])
                self.assertEqual(first.returncode, 0, first.stderr)
                break_database()
                result, usage = self.launch([("prt_2", "ses_c9", "ses_p", 50)])
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn("adapter usage warning: OpenCode session database before the launch:", result.stderr)
                self.assertFalse(usage["usage_complete"])
                self.assertFalse(usage["subagents"]["complete"])
                self.assertEqual(usage["subagents"]["usage"]["total_tokens"], 0)
                self.assertEqual(usage["usage"]["total_tokens"], 10)
                self.assertTrue(usage["usage_warning"].startswith("OpenCode session database before the launch:"))

    def _loop_database(self) -> None:
        self.database.unlink()
        self.database.symlink_to(self.database)

    def _drop_parent(self) -> None:
        with contextlib.closing(sqlite3.connect(self.database)) as database:
            database.execute("DELETE FROM session WHERE id = 'ses_p'")
            database.commit()


class OpenCodeSandbox(AdapterCase):
    """SPECULAR_SANDBOX=on runs OpenCode through the sandbox backend, recorded by a fake `node`."""

    def setUp(self) -> None:
        self.base = self.sandbox()
        self.home = self.base / "home"
        self.cwd = self.base / "outer" / "repo" / "sub"
        self.cwd.mkdir(parents=True)
        self.home.mkdir()
        (self.base / ".git").mkdir()  # Keeps OpenCode's .opencode search inside this test.
        self.bin = self.base / "bin"
        self._write_fake(self.bin, "opencode", self._fixture(), record_extra=True)
        self.calls = self.base / "sandbox-calls.txt"
        node = self.bin / "node"
        node.write_text(
            f'#!/usr/bin/env bash\nprintf "%s\\n" "$@" "<end>" >> {str(self.calls)!r}\n'
            'while [[ "$1" != "--" ]]; do shift; done\nshift\nexec "$@"\n',
            encoding="utf-8",
        )
        node.chmod(0o755)

    def _fixture(self) -> Path:
        fixture = self.base / "fixture.txt"
        fixture.write_text(OpenCodeAdapter.FIXTURE)
        return fixture

    def run_sandboxed(self, **extra: str) -> subprocess.CompletedProcess[str]:
        env = {
            k: v
            for k, v in os.environ.items()
            if not k.startswith(("SPECULAR_", "XDG_", "OPENCODE_", "ADAPTER_")) and k not in ("HOME", "PATH")
        }
        env.update(
            HOME=str(self.home),
            PATH=f"{self.bin}:/usr/bin:/bin",
            SPECULAR_SANDBOX="on",
            SPECULAR_SANDBOX_BACKEND="/x/backend.mjs",
            SPECULAR_WORK_DIR=str(self.cwd),
            ADAPTER_ARGV_FILE=str(self.base / "argv.txt"),
            ADAPTER_STDIN_FILE=str(self.base / "stdin.txt"),
        )
        env.update(extra)
        prompt = self.base / "prompt.md"
        prompt.write_text("the prompt\n")
        return subprocess.run(
            [str(OPENCODE_SH), f"--prompt-file={prompt}", f"--log={self.base}/out.log"],
            cwd=self.cwd,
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

    def expected_prefix(self, *writable: Path) -> list[str]:
        prefix = ["/x/backend.mjs", "--workspace", str(self.cwd)]
        for path in writable:
            prefix += ["--write", str(path)]
        return [*prefix, "--"]

    def default_state(self) -> list[Path]:
        return [
            self.home / ".local" / "share" / "opencode",
            self.home / ".local" / "state" / "opencode",
            self.home / ".cache" / "opencode",
        ]

    def test_sandbox_wraps_opencode_and_allows_only_its_state(self) -> None:
        for value in ("on", "ON", "On"):
            with self.subTest(value=value):
                self.calls.unlink(missing_ok=True)
                result = self.run_sandboxed(SPECULAR_SANDBOX=value)
                self.assertEqual(result.returncode, 0, result.stderr)
                prefix = self.expected_prefix(*self.default_state())
                probe, launch = self.sandbox_calls()
                self.assertEqual(probe, [*prefix, "opencode", "--version"])
                argv = (self.base / "argv.txt").read_text().splitlines()
                self.assertEqual(launch, [*prefix, "opencode", *argv])
                self.assertEqual(argv[:2], ["run", "--format=json"])
                self.assertEqual((self.base / "stdin.txt").read_text(), "the prompt\n")
                for path in self.default_state():
                    self.assertTrue(path.is_dir(), path)  # srt ignores a write path that does not exist
                self.assertTrue((self.home / ".config" / "opencode").is_dir())

    def test_opencode_2_runs_with_a_private_server(self) -> None:
        (self.cwd / ".opencode").mkdir()
        config_dir = self.base / "missing-config"
        for version in ("opencode v2.0.0", "opencode v2.6.6"):
            with self.subTest(version=version):
                self.calls.unlink(missing_ok=True)
                result = self.run_sandboxed(OPENCODE_VERSION_TEXT=version, OPENCODE_CONFIG_DIR=str(config_dir))
                self.assertEqual(result.returncode, 0, result.stderr)
                probe, launch = self.sandbox_calls()
                self.assertEqual(probe[-2:], ["opencode", "--version"])
                argv = (self.base / "argv.txt").read_text().splitlines()
                self.assertEqual(argv[:3], ["run", "--standalone", "--format=json"])
                self.assertEqual(launch[launch.index("--") + 1 :], ["opencode", *argv])
        self.assertTrue(config_dir.is_dir())
        self.assertFalse((config_dir / ".gitignore").exists())
        self.assertFalse((self.cwd / ".opencode" / ".gitignore").exists())
        self.assertFalse((self.home / ".config" / "opencode" / ".gitignore").exists())

    def test_opencode_1_runs_without_standalone(self) -> None:
        result = self.run_sandboxed(OPENCODE_VERSION_TEXT="1.19.6")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn("--standalone", (self.base / "argv.txt").read_text().splitlines())
        self.assertTrue((self.home / ".config" / "opencode" / ".gitignore").is_file())

    def test_unknown_opencode_version_stops_before_launch(self) -> None:
        for extra in (
            {"OPENCODE_VERSION_TEXT": "unknown"},
            {"OPENCODE_VERSION_EXIT": "1"},
            {"OPENCODE_VERSION_TEXT": ""},
        ):
            with self.subTest(extra=extra):
                self.calls.unlink(missing_ok=True)
                result = self.run_sandboxed(**extra)
                self.assertEqual(result.returncode, 1)
                self.assertIn("opencode adapter: cannot read the OpenCode version", result.stderr)
                self.assertEqual([call[-1] for call in self.sandbox_calls()], ["--version"])
                self.assertFalse((self.base / "argv.txt").exists())

    def test_xdg_directories_are_used_and_resolved(self) -> None:
        real = self.base / "real-data"
        real.mkdir()
        (self.base / "data").symlink_to(real)
        result = self.run_sandboxed(
            XDG_DATA_HOME=str(self.base / "data"),
            XDG_STATE_HOME=str(self.base / "state"),
            XDG_CACHE_HOME=str(self.base / "cache"),
            XDG_CONFIG_HOME=str(self.base / "config"),
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        writable = [real / "opencode", self.base / "state" / "opencode", self.base / "cache" / "opencode"]
        call = self.sandbox_calls()[0]
        self.assertEqual(call[: call.index("--") + 1], self.expected_prefix(*writable))
        self.assertEqual((self.base / "config" / "opencode" / ".gitignore").read_text(), opencode.CONFIG_GITIGNORE)
        self.assertFalse((self.home / ".local").exists())
        self.assertFalse((self.home / ".config").exists())

    def test_a_database_inside_the_data_directory_adds_no_write_path(self) -> None:
        data = self.home / ".local" / "share" / "opencode"
        for database in ("custom.db", ":memory:", "sub/../x.db", str(data / "sub" / "x.db")):
            with self.subTest(database=database):
                self.calls.unlink(missing_ok=True)
                result = self.run_sandboxed(OPENCODE_DB=database)
                self.assertEqual(result.returncode, 0, result.stderr)
                for call in self.sandbox_calls():
                    self.assertEqual(call[: call.index("--") + 1], self.expected_prefix(*self.default_state()))

    def test_a_database_outside_the_data_directory_stops_before_launch(self) -> None:
        elsewhere = self.base / "db"
        elsewhere.mkdir()
        data = self.home / ".local" / "share" / "opencode"
        data.mkdir(parents=True)
        (data / "link.db").symlink_to(elsewhere / "x.db")
        for database in (str(elsewhere / "x.db"), "../x.db", "link.db"):
            with self.subTest(database=database):
                result = self.run_sandboxed(OPENCODE_DB=database)
                self.assertEqual(result.returncode, 1)
                self.assertIn(
                    f"cannot prepare OpenCode's state directories for the sandbox: OPENCODE_DB is outside {data}",
                    result.stderr,
                )
                self.assertEqual(self.sandbox_calls(), [])
                self.assertFalse((self.base / "argv.txt").exists())
        self.assertEqual(list(elsewhere.iterdir()), [])

    def test_missing_config_gitignores_are_written_where_opencode_writes_them(self) -> None:
        repo = self.base / "outer" / "repo"
        (repo / ".git").mkdir()
        config_dir = self.base / "extra-config"
        for directory in (repo / ".opencode", self.cwd / ".opencode", self.home / ".opencode", config_dir):
            directory.mkdir()
        (self.base / "outer" / ".opencode").mkdir()  # Above the Git work tree: OpenCode does not look there.
        kept = self.home / ".config" / "opencode" / ".gitignore"
        kept.parent.mkdir(parents=True)
        kept.write_text("user content\n")
        result = self.run_sandboxed(OPENCODE_CONFIG_DIR=str(config_dir))
        self.assertEqual(result.returncode, 0, result.stderr)
        for directory in (repo / ".opencode", self.cwd / ".opencode", self.home / ".opencode", config_dir):
            self.assertEqual((directory / ".gitignore").read_text(), opencode.CONFIG_GITIGNORE, directory)
        self.assertEqual(kept.read_text(), "user content\n")
        self.assertFalse((self.base / "outer" / ".opencode" / ".gitignore").exists())

    def test_without_git_the_search_reaches_the_root(self) -> None:
        # A path outside any repository (the test directory itself may be inside one).
        cwd = Path("/nonexistent-specular-test/a")
        dirs = opencode._config_dirs({"HOME": str(self.home)}, cwd)
        self.assertEqual(dirs[1:4], [cwd / ".opencode", cwd.parent / ".opencode", Path("/.opencode")])

    def test_disabled_project_config_skips_project_directories(self) -> None:
        (self.cwd / ".opencode").mkdir()
        (self.home / ".opencode").mkdir()
        for value in ("true", "1", "TRUE"):
            with self.subTest(value=value):
                result = self.run_sandboxed(OPENCODE_DISABLE_PROJECT_CONFIG=value)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertFalse((self.cwd / ".opencode" / ".gitignore").exists())
        self.assertTrue((self.home / ".opencode" / ".gitignore").is_file())
        result = self.run_sandboxed(OPENCODE_DISABLE_PROJECT_CONFIG="yes")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue((self.cwd / ".opencode" / ".gitignore").is_file())

    def test_a_file_named_like_a_config_directory_is_left_alone(self) -> None:
        (self.cwd / ".opencode").write_text("not a directory\n")
        result = self.run_sandboxed()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((self.cwd / ".opencode").read_text(), "not a directory\n")

    def test_unwritable_config_gitignore_does_not_stop_the_launch(self) -> None:
        if os.geteuid() == 0:
            self.skipTest("root ignores directory permissions")
        locked = self.home / ".opencode"
        locked.mkdir()
        locked.chmod(0o555)
        self.addCleanup(locked.chmod, 0o755)
        result = self.run_sandboxed()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse((locked / ".gitignore").exists())
        self.assertEqual(len(self.sandbox_calls()), 2)

    def test_state_that_cannot_be_prepared_stops_before_launch(self) -> None:
        (self.home / ".local").write_text("a file where a directory belongs\n")
        result = self.run_sandboxed()
        self.assertEqual(result.returncode, 1)
        self.assertIn("opencode adapter: cannot prepare OpenCode's state directories for the sandbox:", result.stderr)
        self.assertEqual(self.sandbox_calls(), [])
        self.assertFalse((self.base / "argv.txt").exists())

    def test_symlink_loop_stops_before_launch(self) -> None:
        loop = self.base / "loop"
        loop.symlink_to(loop)
        result = self.run_sandboxed(XDG_STATE_HOME=str(loop))
        self.assertEqual(result.returncode, 1)
        self.assertIn("cannot prepare OpenCode's state directories for the sandbox", result.stderr)
        self.assertEqual(self.sandbox_calls(), [])

    def test_flag_probe_runs_in_the_sandbox(self) -> None:
        context = {"mcpServers": {"specular_context": {"command": "python3", "args": ["server.py"], "env": {}}}}
        result = self.run_sandboxed(SPECULAR_PHASE="incremental", SPECULAR_CONTEXT_MCP_JSON=json.dumps(context))
        self.assertEqual(result.returncode, 0, result.stderr)
        version, probe, launch = self.sandbox_calls()
        prefix = self.expected_prefix(*self.default_state())
        self.assertEqual(version, [*prefix, "opencode", "--version"])
        self.assertEqual(probe, [*prefix, "opencode", "run", "--help"])
        self.assertEqual(launch[: len(prefix)], prefix)
        self.assertEqual(launch[len(prefix)], "opencode")

    def test_sandbox_off_launches_opencode_directly(self) -> None:
        (self.home / ".opencode").mkdir()
        for value in ("off", ""):
            with self.subTest(value=value):
                result = self.run_sandboxed(SPECULAR_SANDBOX=value)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual((self.base / "argv.txt").read_text().splitlines()[0], "run")
        self.assertEqual(self.sandbox_calls(), [])
        self.assertFalse((self.home / ".local").exists())
        self.assertFalse((self.home / ".cache").exists())
        self.assertFalse((self.home / ".config").exists())
        self.assertFalse((self.home / ".opencode" / ".gitignore").exists())
