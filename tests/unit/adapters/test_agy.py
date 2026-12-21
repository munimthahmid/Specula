"""Unit tests for the Google Antigravity CLI (agy) adapter."""

from __future__ import annotations

import json
import os
import stat
import subprocess
import time
from pathlib import Path
from typing import Any

import pytest

from specular.adapters.utils.event_stream import stream_events
from specular.adapters.utils.policy import POLICY_BLOCKED_RC
from specular.adapters.utils.resume import SESSION_CHANGED_RC
from specular.adapters.utils.transient import STALL_TIMEOUT_RC, TRANSIENT_FAILURE_RC
from specular.adapters.utils.usage import UsageTotals
from specular.skill_refs import materialize_skill_refs, prompt_skill_ids

REPO_ROOT = Path(__file__).resolve().parents[3]
ADAPTER_SH = REPO_ROOT / "scripts/launch/adapters/agy.sh"


def _make_fake_agy(bin_dir: Path, script_body: str) -> Path:
    fake = bin_dir / "agy"
    fake.write_text(f"#!/usr/bin/env python3\n{script_body}\n", encoding="utf-8")
    fake.chmod(fake.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return fake


def test_agy_stream_events_and_usage(tmp_path: Path) -> None:
    lines = [
        json.dumps(
            {
                "event": "init",
                "conversation_id": "conv-123",
                "init": {"model": "gemini-4-neon-high", "cwd": "/tmp", "permission_mode": "always-proceed"},
            }
        ),
        json.dumps(
            {
                "event": "step_update",
                "step_update": {
                    "conversation_id": "conv-123",
                    "step_index": 1,
                    "state": "ACTIVE",
                    "step_type": "tool",
                    "tool_name": "run_command",
                    "tool_info": {"name": "run_command", "parameters": {"CommandLine": "echo hi"}},
                },
            }
        ),
        json.dumps(
            {
                "event": "step_update",
                "step_update": {
                    "conversation_id": "conv-123",
                    "step_index": 1,
                    "state": "DONE",
                    "step_type": "tool",
                    "tool_name": "run_command",
                    "tool_info": {"name": "run_command", "parameters": {"CommandLine": "echo hi"}, "output": "hi\n"},
                },
            }
        ),
        json.dumps(
            {
                "event": "step_update",
                "step_update": {
                    "conversation_id": "conv-123",
                    "step_index": 2,
                    "state": "DONE",
                    "step_type": "tool",
                    "tool_name": "run_command",
                    "tool_info": {
                        "name": "run_command",
                        "error": {"type": "ToolError", "message": "permission denied"},
                    },
                },
            }
        ),
        json.dumps(
            {
                "event": "step_update",
                "step_update": {
                    "conversation_id": "conv-123",
                    "step_index": 3,
                    "state": "ACTIVE",
                    "step_type": "agent_response",
                    "text_delta": "Hello ",
                },
            }
        ),
        json.dumps(
            {
                "event": "step_update",
                "step_update": {
                    "conversation_id": "conv-123",
                    "step_index": 3,
                    "state": "DONE",
                    "step_type": "agent_response",
                    "text_delta": "world!\n",
                    "usage": {
                        "input_tokens": 100,
                        "output_tokens": 25,
                        "thinking_tokens": 10,
                        "cache_read_tokens": 50,
                        "total_tokens": 125,
                    },
                },
            }
        ),
        json.dumps(
            {
                "event": "result",
                "result": {
                    "conversation_id": "conv-123",
                    "status": "SUCCESS",
                    "response": "Hello world!\n",
                    "num_turns": 2,
                    # Cumulative across turns; per-step usage above is what must be counted.
                    "usage": {
                        "input_tokens": 500,
                        "output_tokens": 90,
                        "thinking_tokens": 30,
                        "cache_read_tokens": 200,
                        "total_tokens": 590,
                    },
                },
            }
        ),
    ]
    activity = tmp_path / "activity.jsonl"
    log = tmp_path / "agent.log"
    status = stream_events("agy", activity, log, [(line + "\n").encode() for line in lines])
    assert status.successful_terminal is True
    assert status.session_id == "conv-123"
    assert status.terminal_error is None
    rendered = log.read_text(encoding="utf-8")
    assert "Hello world!" in rendered
    assert "run_command" in rendered
    assert "permission denied" in rendered
    assert status.usage["usage"] == {
        "input_tokens": 100,
        "cached_input_tokens": 50,
        "cache_write_input_tokens": 0,
        "output_tokens": 25,
        "reasoning_output_tokens": 10,
        "total_tokens": 175,
    }
    restored = UsageTotals.from_payload(status.usage)
    assert restored.as_usage() == status.usage["usage"]


def test_agy_missing_terminal_result_fails(tmp_path: Path) -> None:
    lines = [
        json.dumps({"event": "init", "conversation_id": "conv-truncated", "init": {"cwd": "/tmp"}}),
    ]
    status = stream_events("agy", tmp_path / "a.jsonl", tmp_path / "a.log", [(line + "\n").encode() for line in lines])
    assert status.successful_terminal is False
    assert status.terminal_error == "stream ended without an agy result event"


def test_agy_adapter_invocation_resume_and_system_prompt(tmp_path: Path) -> None:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    target_dir = tmp_path / "target-repo"
    target_dir.mkdir()
    capture = tmp_path / "capture.json"
    _make_fake_agy(
        bin_dir,
        f"""
import json, sys
data = {{"argv": sys.argv[1:], "stdin": sys.stdin.read()}}
open({str(capture)!r}, "w", encoding="utf-8").write(json.dumps(data))
print(json.dumps({{"event": "init", "conversation_id": "conv-abc", "init": {{"cwd": "."}}}}))
print(json.dumps({{"event": "step_update", "step_update": {{"conversation_id": "conv-abc", "step_index": 1, "state": "DONE", "step_type": "agent_response", "text_delta": "DONE_OK\\n", "usage": {{"input_tokens": 10, "output_tokens": 2, "thinking_tokens": 0, "cache_read_tokens": 0, "total_tokens": 12}}}}}}))
print(json.dumps({{"event": "result", "result": {{"conversation_id": "conv-abc", "status": "SUCCESS", "response": "DONE_OK\\n", "num_turns": 1}}}}))
""",
    )
    rules_file = tmp_path / "rules.md"
    rules_file.write_text("NEVER SKIP CHECKS", encoding="utf-8")

    env = os.environ.copy()
    env["PATH"] = f"{bin_dir}:{env.get('PATH', '')}"
    env["AGY_MODEL"] = "gemini-4-neon-high"
    env["AGY_EFFORT"] = "high"
    env["SPECULAR_TARGET_REPO_DIR"] = str(target_dir)
    log_path = tmp_path / "phase.log"
    resume_state = tmp_path / "resume.json"

    first = subprocess.run(
        [
            str(ADAPTER_SH),
            "--prompt=Check invariant",
            f"--system-prompt-file={rules_file}",
            f"--log={log_path}",
            f"--resume-state={resume_state}",
        ],
        env=env,
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=False,
    )
    assert first.returncode == 0, first.stderr
    recorded = json.loads(capture.read_text(encoding="utf-8"))
    assert "--input-format" in recorded["argv"]
    assert "--output-format" in recorded["argv"]
    assert "--dangerously-skip-permissions" in recorded["argv"]
    assert "--model" in recorded["argv"] and "gemini-4-neon-high" in recorded["argv"]
    assert "--effort" in recorded["argv"] and "high" in recorded["argv"]
    assert "--add-dir" in recorded["argv"] and str(target_dir.resolve()) in recorded["argv"]
    assert "--conversation" not in recorded["argv"]
    stdin_msg = json.loads(recorded["stdin"].strip())
    assert stdin_msg == {"event": "user", "message": {"content": "NEVER SKIP CHECKS\n\n---\n\nCheck invariant"}}
    assert "DONE_OK" in log_path.read_text(encoding="utf-8")

    # Second call with same resume_state passes --conversation conv-abc and does not duplicate rules.
    second = subprocess.run(
        [
            str(ADAPTER_SH),
            "--prompt=NEVER SKIP CHECKS\n\nContinue",
            f"--system-prompt-file={rules_file}",
            f"--log={log_path}",
            f"--resume-state={resume_state}",
        ],
        env=env,
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=False,
    )
    assert second.returncode == 0, second.stderr
    recorded2 = json.loads(capture.read_text(encoding="utf-8"))
    idx = recorded2["argv"].index("--conversation")
    assert recorded2["argv"][idx + 1] == "conv-abc"
    stdin_msg2 = json.loads(recorded2["stdin"].strip())
    assert stdin_msg2["message"]["content"].count("NEVER SKIP CHECKS") == 1


@pytest.mark.parametrize("resume_project", ["my-proj", ""])
def test_agy_adapter_project_flag_env_reset_and_resume(tmp_path: Path, resume_project: str) -> None:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    capture = tmp_path / "capture.json"
    _make_fake_agy(
        bin_dir,
        f"""
import json, os, sys
data = {{"argv": sys.argv[1:], "agy_project_env": os.environ.get("AGY_PROJECT")}}
open({str(capture)!r}, "w", encoding="utf-8").write(json.dumps(data))
print(json.dumps({{"event": "init", "conversation_id": "conv-proj", "init": {{"cwd": "."}}}}))
print(json.dumps({{"event": "result", "result": {{"conversation_id": "conv-proj", "status": "SUCCESS", "response": "OK", "num_turns": 1}}}}))
""",
    )
    base_env = os.environ.copy()
    base_env["PATH"] = f"{bin_dir}:{base_env.get('PATH', '')}"
    base_env.pop("AGY_PROJECT", None)
    log_path = tmp_path / "phase.log"
    resume_state = tmp_path / "resume.json"

    # Explicit --agy-project flag passes --project on a new conversation.
    first = subprocess.run(
        [
            str(ADAPTER_SH),
            "--prompt=hi",
            "--agy-project=my-proj",
            f"--log={log_path}",
            f"--resume-state={resume_state}",
        ],
        env=base_env,
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=False,
    )
    assert first.returncode == 0, first.stderr
    rec1 = json.loads(capture.read_text(encoding="utf-8"))
    idx = rec1["argv"].index("--project")
    assert rec1["argv"][idx + 1] == "my-proj"
    assert "--conversation" not in rec1["argv"]

    # Resuming an existing conversation passes --conversation and omits --project.
    resumed = subprocess.run(
        [
            str(ADAPTER_SH),
            "--prompt=cont",
            f"--agy-project={resume_project}",
            f"--log={log_path}",
            f"--resume-state={resume_state}",
        ],
        env={**base_env, "AGY_PROJECT": "different-project"},
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=False,
    )
    assert resumed.returncode == 0, resumed.stderr
    rec2 = json.loads(capture.read_text(encoding="utf-8"))
    assert "--conversation" in rec2["argv"]
    assert "--project" not in rec2["argv"]
    assert rec2["agy_project_env"] is None

    # AGY_PROJECT env var is used when --agy-project is omitted and stripped from child env.
    env_proj = {**base_env, "AGY_PROJECT": "env-proj"}
    from_env = subprocess.run(
        [str(ADAPTER_SH), "--prompt=hi", f"--log={log_path}"],
        env=env_proj,
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=False,
    )
    assert from_env.returncode == 0, from_env.stderr
    rec3 = json.loads(capture.read_text(encoding="utf-8"))
    idx = rec3["argv"].index("--project")
    assert rec3["argv"][idx + 1] == "env-proj"
    assert rec3["agy_project_env"] is None

    # Explicit empty --agy-project= clears AGY_PROJECT and omits --project.
    cleared = subprocess.run(
        [str(ADAPTER_SH), "--prompt=hi", "--agy-project=", f"--log={log_path}"],
        env=env_proj,
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=False,
    )
    assert cleared.returncode == 0, cleared.stderr
    rec4 = json.loads(capture.read_text(encoding="utf-8"))
    assert "--project" not in rec4["argv"]
    assert rec4["agy_project_env"] is None


def test_agy_session_change_on_resume_stops_the_cli_at_once(tmp_path: Path) -> None:
    # Another conversation on the first event, then work that would outlast the
    # test unless the adapter stops it.
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    _make_fake_agy(
        bin_dir,
        """
import json, sys, time
sys.stdin.read()
print(json.dumps({"event": "init", "conversation_id": "conv-other", "init": {"cwd": "."}}), flush=True)
time.sleep(60)
""",
    )
    resume_state = tmp_path / "resume.json"
    resume_state.write_text(
        json.dumps(
            {
                "version": 1,
                "adapter": "agy",
                "session_id": "conv-abc",
                "cwd": os.path.realpath(tmp_path),
                "model": "",
                "effort": "",
            }
        )
    )
    env = os.environ.copy()
    env["PATH"] = f"{bin_dir}:{env.get('PATH', '')}"
    for name in ("AGY_MODEL", "AGY_EFFORT", "SPECULAR_MANUAL_RESUME"):
        env.pop(name, None)
    started = time.monotonic()
    result = subprocess.run(
        [str(ADAPTER_SH), "--prompt=continue", f"--log={tmp_path / 'phase.log'}", f"--resume-state={resume_state}"],
        env=env,
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    assert time.monotonic() - started < 20
    assert result.returncode == SESSION_CHANGED_RC, result.stderr
    assert "changed session ID" in result.stderr
    assert json.loads(resume_state.read_text())["session_id"] == "conv-abc"


def test_agy_error_exit_code_classification(tmp_path: Path) -> None:
    cases = (
        ("429 RESOURCE_EXHAUSTED quota exceeded", 75),
        ("Request blocked by content policy safety filter", POLICY_BLOCKED_RC),
        ("HTTP 503 service unavailable upstream timeout", TRANSIENT_FAILURE_RC),
    )
    for error_text, expected_rc in cases:
        bin_dir = tmp_path / f"bin-{expected_rc}"
        bin_dir.mkdir()
        _make_fake_agy(
            bin_dir,
            f"""
import json, sys
print(json.dumps({{"event": "result", "result": {{"conversation_id": "c1", "status": "ERROR", "error": {error_text!r}}}}}))
sys.exit(1)
""",
        )
        env = os.environ.copy()
        env["PATH"] = f"{bin_dir}:{env.get('PATH', '')}"
        log_path = tmp_path / f"phase-{expected_rc}.log"
        res = subprocess.run(
            [str(ADAPTER_SH), "--prompt=hi", f"--log={log_path}"],
            env=env,
            cwd=tmp_path,
            capture_output=True,
            text=True,
            check=False,
        )
        assert res.returncode == expected_rc, f"{error_text}: got {res.returncode}, stderr={res.stderr}"


def test_agy_failed_result_is_reported_on_stderr(tmp_path: Path) -> None:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    _make_fake_agy(
        bin_dir,
        """
import json, sys
sys.stdin.read()
print("Loaded cached credentials.")
print(json.dumps({"event": "result", "result": {"conversation_id": "c1", "status": "ERROR", "error": "model foo is not available"}}))
sys.exit(1)
""",
    )
    env = os.environ.copy()
    env["PATH"] = f"{bin_dir}:{env.get('PATH', '')}"
    res = subprocess.run(
        [str(ADAPTER_SH), "--prompt=hi", f"--log={tmp_path / 'phase.log'}"],
        env=env,
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=False,
    )
    assert res.returncode == 1
    assert "agy adapter: CLI exited with status 1: model foo is not available" in res.stderr
    assert "Loaded cached credentials" not in res.stderr


def test_agy_skill_refs_materialize_local_paths() -> None:
    rendered = materialize_skill_refs(f"Use {prompt_skill_ids('code-analysis')}", "agy")
    assert "read the local Specular skill file at" in rendered
    assert "SKILL.md" in rendered


def _run_fake_result(tmp_path: Path, name: str, result: dict[str, object]) -> subprocess.CompletedProcess[str]:
    bin_dir = tmp_path / f"bin-{name}"
    bin_dir.mkdir()
    _make_fake_agy(
        bin_dir,
        f"""
import json, sys
sys.stdin.read()
print(json.dumps({{"event": "init", "conversation_id": "c1"}}))
print(json.dumps({{"event": "result", "result": {{"conversation_id": "c1", **{result!r}}}}}))
""",
    )
    env = os.environ.copy()
    env["PATH"] = f"{bin_dir}:{env.get('PATH', '')}"
    return subprocess.run(
        [str(ADAPTER_SH), "--prompt=hi", f"--log={tmp_path / f'{name}.log'}"],
        env=env,
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=False,
    )


def test_agy_upstream_error_texts_are_classified(tmp_path: Path) -> None:
    # Verbatim result.error strings reported upstream (google-antigravity/antigravity-cli
    # #1018, #1518, #1517, #1446); agy has already retried these in-process.
    cases = (
        (
            "API error (attempt 3): RESOURCE_EXHAUSTED (code 429): Individual quota reached. "
            "Please upgrade your subscription to increase your limits. Resets in 2h39m52s.",
            75,
        ),
        ("API error (attempt 1): UNAVAILABLE (code 503): The service is currently unavailable.", TRANSIENT_FAILURE_RC),
        (
            'API error (attempt 1): request failed: Post "https://cloudcode-pa.googleapis.com/'
            'v1internal:streamGenerateContent?alt=sse": EOF',
            TRANSIENT_FAILURE_RC,
        ),
        ("The stream was interrupted. Please continue the task you were working on.", TRANSIENT_FAILURE_RC),
        ("failed to construct executor: unknown model key MODEL_PLACEHOLDER_M359: model not found", 1),
        ("authentication failed or timed out", 1),
    )
    for index, (error_text, expected_rc) in enumerate(cases):
        res = _run_fake_result(tmp_path, f"case{index}", {"status": "ERROR", "response": "", "error": error_text})
        assert res.returncode == expected_rc, f"{error_text}: got {res.returncode}, stderr={res.stderr}"


def test_agy_agent_response_text_is_not_a_provider_error(tmp_path: Path) -> None:
    res = _run_fake_result(
        tmp_path,
        "prose",
        {
            "status": "CANCELED",
            "response": "The replica returned HTTP 503 service unavailable after an upstream timeout.",
        },
    )
    assert res.returncode == 1, res.stderr


def _sandbox_run(tmp_path: Path, **extra_env: str) -> tuple[subprocess.CompletedProcess[str], Path, Path]:
    """Run the adapter against a fake agy and a fake `node` that records the sandbox backend's arguments."""
    bin_dir, capture, calls = tmp_path / "bin", tmp_path / "capture.json", tmp_path / "sandbox-args.txt"
    bin_dir.mkdir(exist_ok=True)
    _make_fake_agy(
        bin_dir,
        f"""
import json, sys
open({str(capture)!r}, "w", encoding="utf-8").write(json.dumps({{"argv": sys.argv[1:], "stdin": sys.stdin.read()}}))
print(json.dumps({{"event": "init", "conversation_id": "conv-1", "init": {{"cwd": "."}}}}))
print(json.dumps({{"event": "result", "result": {{"conversation_id": "conv-1", "status": "SUCCESS", "response": "OK", "num_turns": 1}}}}))
""",
    )
    node = bin_dir / "node"
    node.write_text(
        f'#!/usr/bin/env bash\nprintf "%s\\n" "$@" > {str(calls)!r}\n'
        'while [[ "$1" != "--" ]]; do shift; done\nshift\nexec "$@"\n',
        encoding="utf-8",
    )
    node.chmod(0o755)
    env = {k: v for k, v in os.environ.items() if not k.startswith("SPECULAR_")}
    env.update(PATH=f"{bin_dir}:{env.get('PATH', '')}", HOME=str(tmp_path / "home"), **extra_env)
    result = subprocess.run(
        [str(ADAPTER_SH), "--prompt=Check invariant", f"--log={tmp_path / 'phase.log'}"],
        env=env,
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=False,
    )
    return result, capture, calls


def test_sandbox_wraps_agy_and_allows_only_its_cli_state(tmp_path: Path) -> None:
    work_dir = tmp_path / "run"
    work_dir.mkdir()
    result, capture, calls = _sandbox_run(
        tmp_path, SPECULAR_SANDBOX="on", SPECULAR_SANDBOX_BACKEND="/x/backend.mjs", SPECULAR_WORK_DIR=str(work_dir)
    )
    assert result.returncode == 0, result.stderr

    state = tmp_path / "home" / ".gemini" / "antigravity-cli"
    args = calls.read_text().splitlines()
    separator = args.index("--")
    # agy saves conversations, transcripts, caches and logs there; the rest of
    # ~/.gemini (settings, skills, hooks, MCP configuration) stays read-only.
    # agy runs its shell commands in a pseudo-terminal.
    assert args[:separator] == ["/x/backend.mjs", "--workspace", str(work_dir), "--write", str(state), "--allow-pty"]
    assert state.is_dir()  # srt ignores a write path that does not exist
    recorded = json.loads(capture.read_text(encoding="utf-8"))
    # The sandbox wraps the whole agy command, and the prompt still reaches it on stdin.
    assert args[separator + 1 :] == ["agy", *recorded["argv"]]
    assert json.loads(recorded["stdin"]) == {"event": "user", "message": {"content": "Check invariant"}}


def test_sandbox_off_launches_agy_directly(tmp_path: Path) -> None:
    for extra in ({}, {"SPECULAR_SANDBOX": "off"}):
        (tmp_path / "capture.json").unlink(missing_ok=True)
        result, capture, calls = _sandbox_run(tmp_path, **extra)
        assert result.returncode == 0, result.stderr
        assert capture.exists()
    assert not calls.exists()
    assert not (tmp_path / "home" / ".gemini").exists()


# ── Per-run MCP servers ─────────────────────────────────────────────────────
# The cross-adapter tests in test_tlc_tasks.py and test_single_session.py check
# which servers agy gets in which phase; these cover the temporary plugin itself.


def _recording_agy(bin_dir: Path, capture: Path, tail: str = "") -> None:
    """A fake agy that records its arguments and the Specular plugin among its --add-dir directories."""
    bin_dir.mkdir(exist_ok=True)
    _make_fake_agy(
        bin_dir,
        f"""
import json, os, stat, sys
args = sys.argv[1:]
plugin = None
for root in [args[i + 1] for i, arg in enumerate(args) if arg == "--add-dir"]:
    mcp = os.path.join(root, ".agents", "plugins", "specular", "mcp_config.json")
    if os.path.isfile(mcp):
        plugin = {{"root": root, "mcp": json.load(open(mcp)), "mode": stat.S_IMODE(os.stat(mcp).st_mode)}}
open({str(capture)!r}, "w", encoding="utf-8").write(json.dumps({{"argv": args, "plugin": plugin}}))
{tail}
print(json.dumps({{"event": "result", "result": {{"conversation_id": "c", "status": "SUCCESS", "response": "OK"}}}}))
""",
    )


def _run_agy(tmp_path: Path, cwd: Path, tail: str = "", **extra: str) -> tuple[int, dict[str, Any]]:
    bin_dir, capture = tmp_path / "bin", tmp_path / "capture.json"
    _recording_agy(bin_dir, capture, tail)
    env = {k: v for k, v in os.environ.items() if not k.startswith("SPECULAR_")}
    env.update(PATH=f"{bin_dir}:{env.get('PATH', '')}", HOME=str(tmp_path / "home"), PWD=str(cwd), **extra)
    args = [str(ADAPTER_SH), "--prompt=x", f"--log={tmp_path / 'p.log'}"]
    result = subprocess.run(args, env=env, cwd=cwd, capture_output=True, text=True, check=False)
    return result.returncode, json.loads(capture.read_text())


# Copilot CLI's "tools" field makes agy skip the server; "timeout" (ms) becomes agy's timeoutSeconds.
_TLC = {"command": "/opt/python", "args": ["mcp_server.py"], "env": {"A": "1"}}
_TLC_JSON = json.dumps({"mcpServers": {"specular_tlc": {**_TLC, "tools": ["*"], "timeout": 3720000}}})


def test_tlc_server_is_passed_as_a_temporary_plugin(tmp_path: Path) -> None:
    workspace = tmp_path / "ws"
    workspace.mkdir()
    rc, recorded = _run_agy(tmp_path, workspace, SPECULAR_TLC_TOOL_JSON=_TLC_JSON)
    assert rc == 0
    plugin = recorded["plugin"]
    assert plugin["mcp"] == {"mcpServers": {"specular_tlc": {**_TLC, "timeoutSeconds": 3720}}}
    assert plugin["mode"] == 0o600  # the context server's entry carries the run's request token
    # Removed after the launch; nothing is left in the workspace or agy's configuration.
    assert list(workspace.iterdir()) == []
    assert not (tmp_path / "home/.gemini").exists()


@pytest.mark.parametrize("tlc_json", [None, "{not json"])
def test_runs_without_specular_servers_get_no_plugin(tmp_path: Path, tlc_json: str | None) -> None:
    extra = {"SPECULAR_TLC_TOOL_JSON": tlc_json} if tlc_json else {}
    rc, recorded = _run_agy(tmp_path, tmp_path, **extra)
    assert rc == 0 and recorded["plugin"] is None
    assert not any(".agy-plugin-" in arg for arg in recorded["argv"])


@pytest.mark.parametrize("case", ["symlinked working directory", "run outside it", "no TLC configuration"])
def test_plugin_sorts_after_the_working_directory(tmp_path: Path, case: str) -> None:
    # agy runs shell commands in the workspace whose path sorts first and names its
    # working directory by $PWD, so the plugin goes inside that name. The run's TLC
    # tool directory (a resolved path) is preferred when it is inside it.
    if case == "symlinked working directory":
        (tmp_path / "a-real/ws").mkdir(parents=True)
        (tmp_path / "z-link").symlink_to(tmp_path / "a-real")
        cwd = tmp_path / "z-link/ws"
        tools: Path | None = (tmp_path / "a-real/ws/.tlc-tasks").resolve()
        expected = cwd / ".tlc-tasks"
    else:
        cwd = tmp_path / "ws"
        cwd.mkdir()
        tools = tmp_path / "elsewhere/.tlc-tasks" if case == "run outside it" else None
        expected = cwd
    extra = {"SPECULAR_TLC_TOOL_JSON": _TLC_JSON}
    if tools is not None:
        tools.mkdir(parents=True)
        (tools / "connection.json").write_text(_TLC_JSON)
        extra["SPECULAR_TLC_TOOL_CONFIG"] = str(tools / "connection.json")
    rc, recorded = _run_agy(tmp_path, cwd, **extra)
    assert rc == 0
    assert Path(recorded["plugin"]["root"]).parent == expected


def test_plugin_is_removed_when_agy_fails(tmp_path: Path) -> None:
    rc, recorded = _run_agy(tmp_path, tmp_path, tail="raise SystemExit(1)", SPECULAR_TLC_TOOL_JSON=_TLC_JSON)
    assert rc != 0
    assert not Path(recorded["plugin"]["root"]).exists()


# A fake agy that finds the stop-gate plugin among its --add-dir directories
# and runs its Stop hook as agy does: `sh -c` in the plugin folder, with the
# hook input on stdin.
_GATE_AGY = """
import json, os, subprocess, sys
argv = sys.argv[1:]
added = [argv[i + 1] for i, arg in enumerate(argv) if arg == "--add-dir"]
record = {"argv": argv, "added": added, "plugins": []}
for root in added:
    plugin = os.path.join(root, ".agents", "plugins", "specular-stop-gate")
    if not os.path.isdir(plugin):
        continue
    hooks = json.load(open(os.path.join(plugin, "hooks.json")))
    payload = {"hookEventName": "Stop", "terminationReason": "NO_TOOL_CALL", "continuationActive": False}
    hook = hooks["specular-stop-gate"]["Stop"][0]
    run = subprocess.run(["sh", "-c", hook["command"]], cwd=plugin, input=json.dumps(payload), capture_output=True, text=True)
    record["plugins"].append({
        "root": root,
        "manifest": json.load(open(os.path.join(plugin, "plugin.json"))),
        "hooks": hooks,
        "hook_rc": run.returncode,
        "hook_stdout": run.stdout,
    })
open(os.environ["GATE_CAPTURE"], "w").write(json.dumps(record))
print(json.dumps({"event": "init", "conversation_id": "conv-1", "init": {"cwd": "."}}))
print(json.dumps({"event": "result", "result": {"conversation_id": "conv-1", "status": "SUCCESS", "response": "OK", "num_turns": 1}}))
sys.exit(int(os.environ.get("GATE_AGY_EXIT", "0")))
"""


def _gate_run(
    tmp_path: Path, cwd: Path, *, pwd: str | None = None, **extra_env: str
) -> tuple[subprocess.CompletedProcess[str], dict[str, Any]]:
    bin_dir, capture = tmp_path / "bin", tmp_path / "gate-capture.json"
    bin_dir.mkdir(exist_ok=True)
    capture.unlink(missing_ok=True)
    _make_fake_agy(bin_dir, _GATE_AGY)
    env = {k: v for k, v in os.environ.items() if not k.startswith("SPECULAR_")}
    env.update(PATH=f"{bin_dir}:{env.get('PATH', '')}", HOME=str(tmp_path / "home"), GATE_CAPTURE=str(capture))
    env["PWD"] = pwd if pwd is not None else str(cwd)
    env.update(extra_env)
    result = subprocess.run(
        [str(ADAPTER_SH), "--prompt=Check invariant", f"--log={tmp_path / 'phase.log'}"],
        env=env,
        cwd=cwd,
        capture_output=True,
        text=True,
        check=False,
    )
    return result, json.loads(capture.read_text()) if capture.exists() else {}


def test_stop_gate_plugin_runs_the_gate_and_is_removed(tmp_path: Path) -> None:
    run_dir = (tmp_path / "run").resolve()
    work = run_dir / "case" / ".specular-output"
    (work / ".stop-gate").mkdir(parents=True)
    (work / ".stop-gate" / "blocks").write_text("3\n")
    (work / ".stop-gate" / "FAILED-HOOK-CAP").write_text("x\n")
    for code in (0, 1):
        result, record = _gate_run(
            tmp_path,
            run_dir,
            SPECULAR_PHASE="spec_validation",
            SPECULAR_WORK_DIR=str(work),
            GATE_AGY_EXIT=str(code),
        )
        assert result.returncode == code, result.stderr
        [plugin] = record["plugins"]
        root = Path(plugin["root"])
        assert root.parent == work / ".stop-gate" and root.name.startswith(".agy-stop-gate-")
        assert record["added"][-1] == str(root)
        assert plugin["manifest"] == {"name": "specular-stop-gate"}
        gate = REPO_ROOT / "src" / "specular" / "stop_gate.py"
        [stop] = plugin["hooks"]["specular-stop-gate"]["Stop"]
        assert set(plugin["hooks"]) == {"specular-stop-gate"} and set(plugin["hooks"]["specular-stop-gate"]) == {"Stop"}
        assert stop["type"] == "command" and stop["timeout"] == 60
        assert stop["command"].endswith(f" {gate} agy")
        assert plugin["hook_rc"] == 0
        decision = json.loads(plugin["hook_stdout"])
        assert decision["decision"] == "continue" and "bug-report.md" in decision["reason"]
        assert (work / ".stop-gate" / "blocks").read_text() == "1\n"
        assert not (work / ".stop-gate" / "FAILED-HOOK-CAP").exists()
        assert not root.exists()
        assert sorted(p.name for p in (work / ".stop-gate").iterdir()) == ["blocks", "gate.log"]


def test_stop_gate_plugin_sorts_after_the_working_directory(tmp_path: Path) -> None:
    # agy runs shell commands in the first workspace by path, so the plugin
    # directory must never sort before the working directory.
    real = (tmp_path / "real-run").resolve()
    real.mkdir()
    link = tmp_path / "a-link"
    link.symlink_to(real)
    outside = (tmp_path / "elsewhere" / ".specular-output").resolve()
    outside.mkdir(parents=True)
    env = {"SPECULAR_PHASE": "spec_validation", "SPECULAR_WORK_DIR": str(outside)}

    _, record = _gate_run(tmp_path, real, **env)
    [plugin] = record["plugins"]
    assert Path(plugin["root"]).parent == real

    # agy names the working directory by $PWD when it is a symlink to it, as Go's os.Getwd does.
    _, record = _gate_run(tmp_path, link, pwd=str(link), **env)
    [plugin] = record["plugins"]
    assert plugin["root"].startswith(f"{link}/.agy-stop-gate-")
    _, record = _gate_run(tmp_path, link, pwd=f"{link}/", **env)
    [plugin] = record["plugins"]
    assert plugin["root"].startswith(f"{link}/.agy-stop-gate-")

    inside = real / "case" / ".specular-output"
    inside.mkdir(parents=True)
    _, record = _gate_run(tmp_path, link, pwd=str(link), SPECULAR_PHASE="main", SPECULAR_WORK_DIR=str(inside))
    [plugin] = record["plugins"]
    assert plugin["root"].startswith(f"{link}/case/.specular-output/.stop-gate/.agy-stop-gate-")

    _, record = _gate_run(tmp_path, real, pwd=str(tmp_path), **env)
    [plugin] = record["plugins"]
    assert Path(plugin["root"]).parent == real
    assert not any(p.name.startswith(".agy-stop-gate-") for p in real.iterdir())


def test_stop_gate_plugin_uses_the_worker_scope(tmp_path: Path) -> None:
    run_dir = (tmp_path / "run").resolve()
    work = run_dir / ".specular-output"
    scope = work / "confirmation" / "MC-1"
    scope.mkdir(parents=True)
    (scope / ".stop-gate").mkdir()
    (scope / ".stop-gate" / "blocks").write_text("4\n")
    result, record = _gate_run(
        tmp_path,
        run_dir,
        SPECULAR_PHASE="bug_confirmation_turn",
        SPECULAR_WORK_DIR=str(work),
        SPECULAR_STOP_GATE_WORK_DIR=str(scope),
    )
    assert result.returncode == 0, result.stderr
    [plugin] = record["plugins"]
    assert Path(plugin["root"]).parent == scope / ".stop-gate"
    assert plugin["hook_stdout"] == "{}\n"
    assert not (scope / ".stop-gate" / "blocks").exists()
    assert not (work / ".stop-gate").exists()


def test_stop_gate_is_not_armed_without_phase_context_or_when_off(tmp_path: Path) -> None:
    run_dir = (tmp_path / "run").resolve()
    work = run_dir / ".specular-output"
    (work / ".stop-gate").mkdir(parents=True)
    cases: tuple[dict[str, str], ...] = (
        {},
        {"SPECULAR_WORK_DIR": str(work)},
        {"SPECULAR_PHASE": "main"},
        {"SPECULAR_PHASE": "main", "SPECULAR_WORK_DIR": str(tmp_path / "missing")},
        {"SPECULAR_PHASE": "main", "SPECULAR_WORK_DIR": str(work), "SPECULAR_STOP_GATE_WORK_DIR": str(tmp_path / "x")},
        {"SPECULAR_PHASE": "main", "SPECULAR_WORK_DIR": str(work), "SPECULAR_STOP_GATE": "off"},
        {"SPECULAR_PHASE": "main", "SPECULAR_WORK_DIR": str(work), "SPECULAR_STOP_GATE": "OFF"},
    )
    for env in cases:
        (work / ".stop-gate" / "blocks").write_text("2\n")
        result, record = _gate_run(tmp_path, run_dir, **env)
        assert result.returncode == 0, (env, result.stderr)
        assert record["plugins"] == [], env
        assert (work / ".stop-gate" / "blocks").read_text() == "2\n", env
    assert sorted(p.name for p in run_dir.iterdir()) == [".specular-output"]
    result, record = _gate_run(tmp_path, run_dir, SPECULAR_PHASE="main", SPECULAR_WORK_DIR=str(work))
    assert len(record["plugins"]) == 1
    for value in ("On", "on", ""):
        _, record = _gate_run(
            tmp_path, run_dir, SPECULAR_PHASE="main", SPECULAR_WORK_DIR=str(work), SPECULAR_STOP_GATE=value
        )
        assert len(record["plugins"]) == 1, value


def test_stop_gate_setup_failure_runs_without_the_gate(tmp_path: Path) -> None:
    run_dir = (tmp_path / "run").resolve()
    run_dir.mkdir()
    work = (tmp_path / "out" / ".specular-output").resolve()
    work.mkdir(parents=True)
    run_dir.chmod(0o500)
    try:
        result, record = _gate_run(tmp_path, run_dir, SPECULAR_PHASE="main", SPECULAR_WORK_DIR=str(work))
    finally:
        run_dir.chmod(0o700)
    assert result.returncode == 0, result.stderr
    assert "agy adapter: stop-gate setup failed" in result.stderr
    assert "continuing without the gate" in result.stderr
    assert record["plugins"] == []
    assert list(run_dir.iterdir()) == []


def test_sandbox_runs_agy_with_the_stop_gate_plugin(tmp_path: Path) -> None:
    run_dir = tmp_path.resolve()
    work = run_dir / "case" / ".specular-output"
    work.mkdir(parents=True)
    result, capture, calls = _sandbox_run(
        tmp_path,
        SPECULAR_SANDBOX="on",
        SPECULAR_SANDBOX_BACKEND="/x/backend.mjs",
        SPECULAR_WORK_DIR=str(work),
        SPECULAR_PHASE="main",
        PWD=str(run_dir),
    )
    assert result.returncode == 0, result.stderr
    argv = json.loads(capture.read_text(encoding="utf-8"))["argv"]
    root = Path(argv[len(argv) - 1 - argv[::-1].index("--add-dir") + 1])
    assert root.parent == work / ".stop-gate"
    args = calls.read_text().splitlines()
    assert args[args.index("--") + 1 :] == ["agy", *argv]
    assert not root.exists()


def _pid_alive(pid: int) -> bool:
    """True when PID exists and is not a zombie (works on Linux and macOS)."""
    ps = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True, check=False)
    if ps.stderr:
        raise RuntimeError(ps.stderr)
    return ps.stdout.strip()[:1] not in ("", "Z")


def _wait_pid_dead(pid: int, timeout_s: float = 3.0) -> bool:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if not _pid_alive(pid):
            return True
        time.sleep(0.05)
    return not _pid_alive(pid)


def test_agy_post_result_shutdown_hang_preserves_success_and_kills_grandchildren(tmp_path: Path) -> None:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    grandchild_pid_file = tmp_path / "grandchild.pid"
    _make_fake_agy(
        bin_dir,
        f"""
import json, signal, subprocess, sys, time
sys.stdin.read()
signal.signal(signal.SIGTERM, signal.SIG_IGN)
# Grandchild inherits stdout pipe and ignores SIGTERM, mimicking a stuck
# language server or PTY-backed daemon holding the pipe open after SUCCESS.
gc = subprocess.Popen(
    [sys.executable, "-c", "import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(60)"]
)
open({str(grandchild_pid_file)!r}, "w", encoding="utf-8").write(str(gc.pid))
print(json.dumps({{"event": "init", "conversation_id": "conv-post"}}), flush=True)
print(json.dumps({{"event": "step_update", "step_update": {{"conversation_id": "conv-post", "step_index": 1, "state": "DONE", "step_type": "agent_response", "text_delta": "DONE_OK\\n"}}}}), flush=True)
print(json.dumps({{"event": "result", "result": {{"conversation_id": "conv-post", "status": "SUCCESS", "response": "DONE_OK\\n", "num_turns": 1}}}}), flush=True)
time.sleep(60)
""",
    )
    env = os.environ.copy()
    env.update(
        PATH=f"{bin_dir}:{env.get('PATH', '')}",
        HOME=str(tmp_path / "home"),
        SPECULAR_AGY_POST_RESULT_GRACE="0.3",
        SPECULAR_AGY_POLL_INTERVAL="0.05",
        SPECULAR_AGY_KILL_GRACE="0.2",
        SPECULAR_AGY_IDLE_TIMEOUT="10",
    )
    log_path = tmp_path / "phase.log"
    res = subprocess.run(
        [str(ADAPTER_SH), "--prompt=hi", f"--log={log_path}"],
        env=env,
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    assert res.returncode == 0, res.stderr
    assert "DONE_OK" in log_path.read_text(encoding="utf-8")
    gc_pid = int(grandchild_pid_file.read_text(encoding="utf-8").strip())
    assert _wait_pid_dead(gc_pid), f"grandchild {gc_pid} survived process-group teardown"


def test_agy_eof_before_exit_hang_preserves_success_and_kills_child(tmp_path: Path) -> None:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    child_pid_file = tmp_path / "child.pid"
    _make_fake_agy(
        bin_dir,
        f"""
import json, os, signal, sys, time
sys.stdin.read()
signal.signal(signal.SIGTERM, signal.SIG_IGN)
open({str(child_pid_file)!r}, "w", encoding="utf-8").write(str(os.getpid()))
print(json.dumps({{"event": "init", "conversation_id": "conv-eof"}}), flush=True)
print(json.dumps({{"event": "step_update", "step_update": {{"conversation_id": "conv-eof", "step_index": 1, "state": "DONE", "step_type": "agent_response", "text_delta": "EOF_OK\\n"}}}}), flush=True)
print(json.dumps({{"event": "result", "result": {{"conversation_id": "conv-eof", "status": "SUCCESS", "response": "EOF_OK\\n", "num_turns": 1}}}}), flush=True)
sys.stdout.flush()
os.close(1)
os.close(2)
time.sleep(60)
""",
    )
    env = os.environ.copy()
    env.update(
        PATH=f"{bin_dir}:{env.get('PATH', '')}",
        HOME=str(tmp_path / "home"),
        SPECULAR_AGY_EOF_EXIT_GRACE="0.3",
        SPECULAR_AGY_POST_RESULT_GRACE="10",
        SPECULAR_AGY_POLL_INTERVAL="0.05",
        SPECULAR_AGY_KILL_GRACE="0.2",
    )
    log_path = tmp_path / "phase.log"
    res = subprocess.run(
        [str(ADAPTER_SH), "--prompt=hi", f"--log={log_path}"],
        env=env,
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    assert res.returncode == 0, res.stderr
    assert "EOF_OK" in log_path.read_text(encoding="utf-8")
    child_pid = int(child_pid_file.read_text(encoding="utf-8").strip())
    assert _wait_pid_dead(child_pid), f"child {child_pid} survived EOF-before-exit teardown"


def test_agy_mid_turn_silent_idle_hang_returns_stall_rc_and_captures_session(tmp_path: Path) -> None:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    child_pid_file = tmp_path / "hung.pid"
    _make_fake_agy(
        bin_dir,
        f"""
import json, os, signal, sys, time
sys.stdin.read()
signal.signal(signal.SIGTERM, signal.SIG_IGN)
open({str(child_pid_file)!r}, "w", encoding="utf-8").write(str(os.getpid()))
print(json.dumps({{"event": "init", "conversation_id": "conv-stall-1"}}), flush=True)
time.sleep(60)
""",
    )
    resume_state = tmp_path / "resume.json"
    env = os.environ.copy()
    env.update(
        PATH=f"{bin_dir}:{env.get('PATH', '')}",
        HOME=str(tmp_path / "home"),
        SPECULAR_AGY_IDLE_TIMEOUT="0.4",
        SPECULAR_AGY_TOOL_TIMEOUT="0.6",
        SPECULAR_AGY_POLL_INTERVAL="0.05",
        SPECULAR_AGY_PROBE_INTERVAL="0.1",
        SPECULAR_AGY_KILL_GRACE="0.2",
    )
    res = subprocess.run(
        [str(ADAPTER_SH), "--prompt=hi", f"--log={tmp_path / 'phase.log'}", f"--resume-state={resume_state}"],
        env=env,
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    assert res.returncode == STALL_TIMEOUT_RC, res.stderr
    assert "hung_idle" in res.stderr
    assert "conv-stall-1" in res.stderr
    assert json.loads(resume_state.read_text(encoding="utf-8"))["session_id"] == "conv-stall-1"
    child_pid = int(child_pid_file.read_text(encoding="utf-8").strip())
    assert _wait_pid_dead(child_pid), f"hung child {child_pid} survived stall teardown"


def test_agy_hung_tool_detected_while_workspace_and_transcript_progress_prevent_false_kill(tmp_path: Path) -> None:
    # Part 1: hung active tool with zero progress -> hung_tool -> STALL_TIMEOUT_RC
    bin_hung = tmp_path / "bin-hung"
    bin_hung.mkdir()
    _make_fake_agy(
        bin_hung,
        """
import json, sys, time
sys.stdin.read()
print(json.dumps({"event": "init", "conversation_id": "conv-tool-hung"}), flush=True)
print(json.dumps({"event": "step_update", "step_update": {"conversation_id": "conv-tool-hung", "step_index": 1, "state": "ACTIVE", "step_type": "tool", "tool_name": "run_command"}}), flush=True)
time.sleep(60)
""",
    )
    gate_dir = tmp_path / "finding-1"
    gate_dir.mkdir()
    env_hung = os.environ.copy()
    env_hung.update(
        PATH=f"{bin_hung}:{env_hung.get('PATH', '')}",
        HOME=str(tmp_path / "home"),
        SPECULAR_WORK_DIR=str(tmp_path),
        SPECULAR_STOP_GATE_WORK_DIR=str(gate_dir),
        SPECULAR_AGY_IDLE_TIMEOUT="0.3",
        SPECULAR_AGY_TOOL_TIMEOUT="0.5",
        SPECULAR_AGY_POLL_INTERVAL="0.05",
        SPECULAR_AGY_PROBE_INTERVAL="0.1",
        SPECULAR_AGY_KILL_GRACE="0.2",
    )
    res_hung = subprocess.run(
        [str(ADAPTER_SH), "--prompt=hi", f"--log={gate_dir / 'turn.log'}"],
        env=env_hung,
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    assert res_hung.returncode == STALL_TIMEOUT_RC, res_hung.stderr
    assert "hung_tool" in res_hung.stderr
    assert "run_command" in res_hung.stderr

    # Part 2: stdout is silent past tool_timeout + idle_timeout, but workspace file and
    # agy transcript keep advancing -> no false positive; completes with exit 0.
    bin_active = tmp_path / "bin-active"
    bin_active.mkdir()
    home_dir = tmp_path / "home-active"
    transcript = (
        home_dir
        / ".gemini"
        / "antigravity-cli"
        / "brain"
        / "conv-active"
        / ".system_generated"
        / "logs"
        / "transcript.jsonl"
    )
    progress_file = gate_dir / "repro.log"
    _make_fake_agy(
        bin_active,
        f"""
import json, pathlib, sys, time
sys.stdin.read()
print(json.dumps({{"event": "init", "conversation_id": "conv-active"}}), flush=True)
print(json.dumps({{"event": "step_update", "step_update": {{"conversation_id": "conv-active", "step_index": 1, "state": "ACTIVE", "step_type": "tool", "tool_name": "run_command"}}}}), flush=True)
transcript = pathlib.Path({str(transcript)!r})
transcript.parent.mkdir(parents=True, exist_ok=True)
progress = pathlib.Path({str(progress_file)!r})
for i in range(6):
    time.sleep(0.18)
    if i < 3:
        with progress.open("a", encoding="utf-8") as fh:
            fh.write(f"build step {{i}}\\n")
    else:
        with transcript.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({{"step": i}}) + "\\n")
print(json.dumps({{"event": "step_update", "step_update": {{"conversation_id": "conv-active", "step_index": 1, "state": "DONE", "step_type": "tool", "tool_name": "run_command"}}}}), flush=True)
print(json.dumps({{"event": "step_update", "step_update": {{"conversation_id": "conv-active", "step_index": 2, "state": "DONE", "step_type": "agent_response", "text_delta": "ACTIVE_OK\\n"}}}}), flush=True)
print(json.dumps({{"event": "result", "result": {{"conversation_id": "conv-active", "status": "SUCCESS", "response": "ACTIVE_OK\\n", "num_turns": 1}}}}), flush=True)
""",
    )
    env_active = os.environ.copy()
    env_active.update(
        PATH=f"{bin_active}:{env_active.get('PATH', '')}",
        HOME=str(home_dir),
        SPECULAR_WORK_DIR=str(tmp_path),
        SPECULAR_STOP_GATE_WORK_DIR=str(gate_dir),
        SPECULAR_AGY_IDLE_TIMEOUT="0.45",
        SPECULAR_AGY_TOOL_TIMEOUT="0.6",
        SPECULAR_AGY_POLL_INTERVAL="0.05",
        SPECULAR_AGY_PROBE_INTERVAL="0.08",
        SPECULAR_AGY_KILL_GRACE="0.2",
    )
    log_active = gate_dir / "turn-active.log"
    res_active = subprocess.run(
        [str(ADAPTER_SH), "--prompt=hi", f"--log={log_active}"],
        env=env_active,
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    assert res_active.returncode == 0, res_active.stderr
    assert "ACTIVE_OK" in log_active.read_text(encoding="utf-8")


def test_agy_wall_timeout_and_native_stall_rc_masking(tmp_path: Path) -> None:
    # Wall ceiling terminates an endlessly chatty loop.
    bin_wall = tmp_path / "bin-wall"
    bin_wall.mkdir()
    _make_fake_agy(
        bin_wall,
        """
import json, sys, time
sys.stdin.read()
print(json.dumps({"event": "init", "conversation_id": "conv-wall"}), flush=True)
for i in range(100):
    print(json.dumps({"event": "step_update", "step_update": {"conversation_id": "conv-wall", "step_index": i + 1, "state": "ACTIVE", "step_type": "agent_response", "text_delta": "tick\\n"}}), flush=True)
    time.sleep(0.08)
""",
    )
    env_wall = os.environ.copy()
    env_wall.update(
        PATH=f"{bin_wall}:{env_wall.get('PATH', '')}",
        HOME=str(tmp_path / "home"),
        SPECULAR_AGY_IDLE_TIMEOUT="0",
        SPECULAR_AGY_TOOL_TIMEOUT="0",
        SPECULAR_AGY_WALL_TIMEOUT="0.35",
        SPECULAR_AGY_POLL_INTERVAL="0.05",
        SPECULAR_AGY_KILL_GRACE="0.2",
    )
    res_wall = subprocess.run(
        [str(ADAPTER_SH), "--prompt=hi", f"--log={tmp_path / 'wall.log'}"],
        env=env_wall,
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    assert res_wall.returncode == STALL_TIMEOUT_RC, res_wall.stderr
    assert "hung_wall" in res_wall.stderr

    # A native CLI exit matching STALL_TIMEOUT_RC (not triggered by our watchdog) must be masked to 1.
    bin_mask = tmp_path / "bin-mask"
    bin_mask.mkdir()
    _make_fake_agy(
        bin_mask,
        f"""
import sys
sys.stdin.read()
sys.exit({STALL_TIMEOUT_RC})
""",
    )
    env_mask = os.environ.copy()
    env_mask.update(PATH=f"{bin_mask}:{env_mask.get('PATH', '')}", HOME=str(tmp_path / "home"))
    res_mask = subprocess.run(
        [str(ADAPTER_SH), "--prompt=hi", f"--log={tmp_path / 'mask.log'}"],
        env=env_mask,
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    assert res_mask.returncode == 1, res_mask.stderr
