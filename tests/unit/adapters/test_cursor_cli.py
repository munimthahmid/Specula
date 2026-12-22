"""Unit tests for the Cursor CLI (cursor-cli) adapter.

The stream fixtures under fixtures/cursor-cli/ are recorded Cursor CLI
2026.11.22-e9042b2 `stream-json` output (paths and prose sanitized). Invocation
tests put a fake `cursor-agent` first on PATH.
"""

from __future__ import annotations

import hashlib
import json
import os
import stat
import subprocess
import sys
import time
from pathlib import Path

import pytest

from specular.adapters import cursor_cli
from specular.adapters.utils.event_stream import stream_events
from specular.adapters.utils.policy import POLICY_BLOCKED_RC
from specular.adapters.utils.resume import SESSION_CHANGED_RC
from specular.adapters.utils.transient import TRANSIENT_FAILURE_RC
from specular.adapters.utils.usage import UsageTotals
from specular.skill_refs import materialize_skill_refs, prompt_skill_ids

REPO_ROOT = Path(__file__).resolve().parents[3]
ADAPTER_SH = REPO_ROOT / "scripts/launch/adapters/cursor-cli.sh"
ADAPTER_PY = REPO_ROOT / "src/specular/adapters/cursor_cli.py"
FIXTURES = Path(__file__).parents[1] / "fixtures/cursor-cli"
RATE_LIMIT_RC = 75
SESSION = "8da3b009-4d34-436f-ae86-081f11d665b8"


def _lines(name: str) -> list[bytes]:
    return [line.encode() + b"\n" for line in (FIXTURES / name).read_text(encoding="utf-8").splitlines()]


# ── Event stream ────────────────────────────────────────────────────────────


def test_recorded_tool_stream_renders_log_usage_and_session(tmp_path: Path) -> None:
    activity = tmp_path / "agent.activity.jsonl"
    log = tmp_path / "agent.log"
    status = stream_events("cursor-cli", activity, log, _lines("tools-success.jsonl"))

    assert status.successful_terminal is True
    assert status.terminal_error is None
    assert status.structured_error is None
    assert status.session_id == "e4d69556-c809-46bb-985c-afbf55440e62"
    assert log.read_text(encoding="utf-8").splitlines() == [
        "Reading `a.txt` and running the shell command.",
        "reading /work/a.txt",
        "running echo shell-ok",
        "editing /work/b.txt",
        "DONE",
    ]
    assert status.usage["total_cost_usd"] is None  # Cursor reports no cost: usage is incomplete
    assert status.usage["usage"] == {
        "input_tokens": 11168,
        "cached_input_tokens": 34304,
        "cache_write_input_tokens": 0,
        "output_tokens": 222,
        "reasoning_output_tokens": 130,  # already inside output_tokens
        "total_tokens": 11168 + 34304 + 222,
    }
    assert UsageTotals.from_payload(status.usage).as_usage() == status.usage["usage"]

    # Completed successful tool calls replay file contents and command output;
    # they are dropped from the activity sidecar, their `started` events kept.
    records = [json.loads(line) for line in activity.read_text(encoding="utf-8").splitlines()]
    tool_records = [record for record in records if record["type"] == "tool_call"]
    assert [record["subtype"] for record in tool_records] == ["started"] * 3
    assert records[-1]["type"] == "result"


def test_recorded_builtin_tools_have_specific_log_lines(tmp_path: Path) -> None:
    # Read, Grep, Glob, Write/Edit, Delete, Shell (pipe and background), AwaitShell,
    # TodoWrite, WebFetch and Task, recorded in one headless run.
    log = tmp_path / "agent.log"
    status = stream_events("cursor-cli", tmp_path / "a.jsonl", log, _lines("builtin-tools.jsonl"))
    assert status.successful_terminal is True
    lines = log.read_text(encoding="utf-8").splitlines()
    assert lines[0] == "Working through the steps in order."
    assert lines[1:12] == [
        "reading /work/data.txt",
        "searching for beta",
        "searching for *.txt",
        "editing /work/notes.md",  # write then edit; repeated lines are collapsed
        "deleting /work/remove-me.txt",
        "running printf 'a\\nb\\n' | wc -l > count.txt && cat count.txt",
        "running sleep 3 && echo bg-done > bg.txt",
        "waiting for a background shell command",
        "using updateTodos",
        "using webFetch: https://example.com",
        "spawning subagent: Count data.txt lines",
    ]
    assert not any("getMcpTools" in line for line in lines)
    # This message arrived whole, right after the notice that the background command finished.
    assert lines[-1] == "All ten steps succeeded."


def test_text_after_a_background_task_starts_a_new_line(tmp_path: Path) -> None:
    # Recorded with --stream-partial-output: the agent ends with "VERDICT: OK" while
    # a background command runs; when it finishes Cursor resumes the agent, which
    # keeps writing into the same message (the result text shows them joined).
    lines = _lines("background-task-partial.jsonl")
    assert "VERDICT: OKThe background command finished" in json.loads(lines[-1])["result"]
    log = tmp_path / "agent.log"
    status = stream_events("cursor-cli", tmp_path / "a.jsonl", log, lines)
    assert status.successful_terminal is True
    rendered = log.read_text(encoding="utf-8").splitlines()
    assert "VERDICT: OK" in rendered
    assert rendered[-1].startswith("The background command finished successfully")
    assert sum("VERDICT: OK" in line for line in rendered) == 1  # repeated whole messages are not re-logged


def test_whole_message_events_are_logged_without_deltas(tmp_path: Path) -> None:
    lines = [
        json.dumps({"type": "assistant", "session_id": "s", "message": {"content": [{"type": "text", "text": "a"}]}}),
        json.dumps(
            {
                "type": "assistant",
                "session_id": "s",
                "model_call_id": "m",
                "timestamp_ms": 1,
                "message": {"content": [{"type": "text", "text": "b"}]},
            }
        ),
        json.dumps({"type": "result", "subtype": "success", "result": "ab", "session_id": "s"}),
    ]
    log = tmp_path / "agent.log"
    stream_events("cursor-cli", tmp_path / "a.jsonl", log, [line.encode() + b"\n" for line in lines])
    assert log.read_text().splitlines() == ["a", "b"]


def test_rejected_tool_call_is_reported(tmp_path: Path) -> None:
    activity = tmp_path / "agent.activity.jsonl"
    log = tmp_path / "agent.log"
    status = stream_events("cursor-cli", activity, log, _lines("shell-rejected.jsonl"))

    rendered = log.read_text(encoding="utf-8")
    assert status.successful_terminal is True
    assert rendered.count("adapter tool error: shell: rejected by Cursor permissions") == 2
    # Rejections stay in the sidecar so a permission problem is diagnosable.
    records = [json.loads(line) for line in activity.read_text().splitlines()]
    completed = [json.dumps(r) for r in records if r["type"] == "tool_call" and r["subtype"] == "completed"]
    assert len(completed) == 2 and all("rejected" in line for line in completed)


def test_failed_shell_command_reports_its_exit_code(tmp_path: Path) -> None:
    completed = {
        "type": "tool_call",
        "subtype": "completed",
        "session_id": "s",
        "tool_call": {
            "shellToolCall": {
                "args": {"command": "gh issue view 1"},
                "result": {"failure": {"command": "gh issue view 1", "exitCode": 1, "stdout": "", "stderr": "x"}},
            }
        },
    }
    stream_events("cursor-cli", tmp_path / "a.jsonl", tmp_path / "a.log", [json.dumps(completed).encode()])
    assert (tmp_path / "a.log").read_text().strip() == "adapter tool error: shell: exit code 1"


def test_resumed_stream_keeps_the_same_session(tmp_path: Path) -> None:
    status = stream_events("cursor-cli", tmp_path / "a.jsonl", tmp_path / "a.log", _lines("resume.jsonl"))
    assert status.successful_terminal is True
    assert status.session_id == "e4d69556-c809-46bb-985c-afbf55440e62"
    assert (tmp_path / "a.log").read_text().strip() == "b.txt"


def test_stream_without_result_fails(tmp_path: Path) -> None:
    lines = _lines("tools-success.jsonl")[:-1]
    status = stream_events("cursor-cli", tmp_path / "a.jsonl", tmp_path / "a.log", lines)
    assert status.successful_terminal is False
    assert status.terminal_error == "stream ended without a Cursor result event"


def test_failed_result_is_a_structured_error(tmp_path: Path) -> None:
    record = {"type": "result", "subtype": "error", "is_error": True, "result": "Model call failed", "session_id": "s"}
    status = stream_events("cursor-cli", tmp_path / "a.jsonl", tmp_path / "a.log", [json.dumps(record).encode()])
    assert status.successful_terminal is False
    assert status.structured_error == "Model call failed"
    assert "final Cursor result was 'error'" in str(status.terminal_error)
    assert "adapter error: Model call failed" in (tmp_path / "a.log").read_text()


def test_mcp_tool_call_is_named_by_server_and_tool(tmp_path: Path) -> None:
    started = {
        "type": "tool_call",
        "subtype": "started",
        "session_id": "s",
        "tool_call": {
            "mcpToolCall": {
                "args": {"name": "specular_tlc-wait_tlc", "providerIdentifier": "specular_tlc", "toolName": "wait_tlc"}
            }
        },
    }
    status = stream_events("cursor-cli", tmp_path / "a.jsonl", tmp_path / "a.log", [json.dumps(started).encode()])
    assert status.session_id == "s"
    assert (tmp_path / "a.log").read_text().strip() == "using specular_tlc.wait_tlc"


def test_malformed_and_oversized_lines_do_not_break_the_stream(tmp_path: Path) -> None:
    lines = [
        b"not json at all\n",
        b"{truncated json\n",
        json.dumps({"type": "assistant", "message": {"content": [{"type": "text", "text": "x" * 500_000}]}}).encode()
        + b"\n",
        *_lines("resume.jsonl"),
    ]
    status = stream_events("cursor-cli", tmp_path / "a.jsonl", tmp_path / "a.log", lines)
    assert status.successful_terminal is True
    assert status.plain_diagnostics[:2] == ("not json at all\n", "{truncated json\n")


# ── Adapter invocation (fake cursor-agent) ──────────────────────────────────


def _fake_cli(bin_dir: Path, body: str, *, version: str = "2026.11.22-e9042b2") -> None:
    """Install a fake `cursor-agent`; it answers `--version` and otherwise runs ``body``."""
    bin_dir.mkdir(parents=True, exist_ok=True)
    fake = bin_dir / "cursor-agent"
    fake.write_text(
        f"#!{sys.executable}\n"
        "import json, os, sys\n"
        f"if sys.argv[1:] == ['--version']:\n    print({version!r}); raise SystemExit(0)\n"
        # The adapter must never run an `mcp` subcommand (approval, registration).
        "if sys.argv[1:2] == ['mcp']:\n"
        "    os.makedirs(os.environ['CURSOR_CONFIG_DIR'], exist_ok=True)\n"
        "    with open(os.path.join(os.environ['CURSOR_CONFIG_DIR'], 'mcp-subcommands.log'), 'a') as log:\n"
        "        log.write(' '.join(sys.argv[1:]) + '\\n')\n"
        "    raise SystemExit(0)\n"
        f"{body}\n",
        encoding="utf-8",
    )
    fake.chmod(fake.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)


def _recording_cli(bin_dir: Path, capture: Path, *, session: str = SESSION, text: str = "DONE_OK") -> None:
    """A fake that records argv/stdin/env, creates its chat like Cursor, and succeeds."""
    _fake_cli(
        bin_dir,
        f"""
def plugin_contents():
    if "--plugin-dir" not in sys.argv:
        return None
    plugin = sys.argv[sys.argv.index("--plugin-dir") + 1]
    mcp = os.path.join(plugin, "mcp.json")
    return {{
        "dir": plugin,
        "manifest": json.load(open(os.path.join(plugin, ".cursor-plugin", "plugin.json"))),
        "mcp": json.load(open(mcp)),
        "mcp_mode": os.stat(mcp).st_mode & 0o777,
        "parent_mode": os.stat(os.path.dirname(plugin)).st_mode & 0o777,
    }}
stdin = sys.stdin.read()
json.dump({{
    "argv": sys.argv[1:],
    "stdin": stdin,
    "stdin_sha256": __import__("hashlib").sha256(stdin.encode()).hexdigest(),
    "env": {{k: v for k, v in os.environ.items() if k.startswith("CURSOR_")}},
    "plugin": plugin_contents(),
}}, open({str(capture)!r}, "w"))
chat = os.path.join(os.environ["CURSOR_CONFIG_DIR"], "chats", "0123abcd", {session!r})
os.makedirs(chat, exist_ok=True)
open(os.path.join(chat, "meta.json"), "w").write("{{}}")
sid = {session!r}
print(json.dumps({{"type": "system", "subtype": "init", "session_id": sid, "model": "Grok 4.7 256K Low"}}))
print(json.dumps({{"type": "assistant", "message": {{"role": "assistant", "content": [{{"type": "text", "text": {text!r}}}]}}, "session_id": sid}}))
print(json.dumps({{"type": "result", "subtype": "success", "is_error": False, "result": {text!r}, "session_id": sid,
    "usage": {{"inputTokens": 10, "outputTokens": 3, "cacheReadTokens": 5, "cacheWriteTokens": 1, "reasoningTokens": 2}}}}))
""",
    )


def _env(tmp_path: Path, bin_dir: Path, **extra: str) -> dict[str, str]:
    env = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith(
            (
                "CURSOR_",
                "SPECULAR_TLC_TOOL_",
                "SPECULAR_CONTEXT_",
                "SPECULAR_PHASE",
                "SPECULAR_TARGET",
                "SPECULAR_WORK",
                "SPECULAR_SANDBOX",
            )
        )
    }
    env["PATH"] = f"{bin_dir}{os.pathsep}{env.get('PATH', '')}"
    env["CURSOR_CONFIG_DIR"] = str(tmp_path / "cursor-config")
    env["HOME"] = str(tmp_path / "home")
    env.update(extra)
    return env


def _run(argv: list[str], env: dict[str, str], cwd: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run([str(ADAPTER_SH), *argv], env=env, cwd=cwd, capture_output=True, text=True, check=False)


def test_invocation_rules_resume_and_usage(tmp_path: Path) -> None:
    bin_dir, capture = tmp_path / "bin", tmp_path / "capture.json"
    _recording_cli(bin_dir, capture)
    target = tmp_path / "target-repo"
    target.mkdir()
    rules = tmp_path / "rules.md"
    rules.write_text("NEVER SKIP CHECKS", encoding="utf-8")
    env = _env(tmp_path, bin_dir, CURSOR_MODEL="grok-4.7-low", SPECULAR_TARGET_REPO_DIR=str(target))
    log, state = tmp_path / "phase.log", tmp_path / "resume.json"

    first = _run(
        ["--prompt=Check invariant", f"--system-prompt-file={rules}", f"--log={log}", f"--resume-state={state}"],
        env,
        tmp_path,
    )
    assert first.returncode == 0, first.stderr
    recorded = json.loads(capture.read_text())
    argv = recorded["argv"]
    assert argv[:7] == [
        "-p",
        "--output-format",
        "stream-json",
        "--stream-partial-output",
        "--trust",
        "--force",
        "--model",
    ]
    assert argv[argv.index("--model") + 1] == "grok-4.7-low"
    added = [argv[index + 1] for index, arg in enumerate(argv) if arg == "--add-dir"]
    assert added == [str(REPO_ROOT), str(target.resolve())]  # Specular root and the target repository
    assert "--resume" not in argv and "--continue" not in argv
    assert not any("Check invariant" in arg for arg in argv)  # the prompt travels on stdin only
    assert recorded["stdin"] == "NEVER SKIP CHECKS\n\n---\n\nCheck invariant"
    assert log.read_text().strip() == "DONE_OK"
    assert json.loads(state.read_text())["session_id"] == SESSION
    usage = json.loads(log.with_suffix(".usage.json").read_text())
    assert usage["agent"] == "cursor-cli" and usage["session_id"] == SESSION and usage["total_cost_usd"] is None
    assert usage["usage"]["total_tokens"] == 10 + 5 + 1 + 3

    # A resume continues the exact chat and does not duplicate the rules.
    second = _run(
        [
            "--prompt=NEVER SKIP CHECKS\n\nContinue",
            f"--system-prompt-file={rules}",
            f"--log={log}",
            f"--resume-state={state}",
        ],
        env,
        tmp_path,
    )
    assert second.returncode == 0, second.stderr
    argv = json.loads(capture.read_text())["argv"]
    assert argv[argv.index("--resume") + 1] == SESSION
    assert "--continue" not in argv
    assert json.loads(capture.read_text())["stdin"].count("NEVER SKIP CHECKS") == 1


def test_resume_of_a_vanished_chat_is_refused(tmp_path: Path) -> None:
    bin_dir, capture = tmp_path / "bin", tmp_path / "capture.json"
    _recording_cli(bin_dir, capture)
    env = _env(tmp_path, bin_dir)
    log, state = tmp_path / "phase.log", tmp_path / "resume.json"
    assert _run(["--prompt=first", f"--log={log}", f"--resume-state={state}"], env, tmp_path).returncode == 0
    capture.unlink()
    for meta in (tmp_path / "cursor-config/chats").glob(f"*/{SESSION}/meta.json"):
        meta.unlink()

    refused = _run(["--prompt=again", f"--log={log}", f"--resume-state={state}"], env, tmp_path)
    assert refused.returncode == 1
    assert f"Cursor chat {SESSION}" in refused.stderr and "refusing to start an empty chat" in refused.stderr
    assert not capture.exists()  # Cursor was never started


def test_resume_into_a_different_chat_fails(tmp_path: Path) -> None:
    bin_dir, capture = tmp_path / "bin", tmp_path / "capture.json"
    _recording_cli(bin_dir, capture, session="other-chat")
    env = _env(tmp_path, bin_dir)
    state = tmp_path / "resume.json"
    chat = tmp_path / "cursor-config/chats/0123abcd" / SESSION
    chat.mkdir(parents=True)
    (chat / "meta.json").write_text("{}")
    state.write_text(
        json.dumps(
            {
                "version": 1,
                "adapter": "cursor-cli",
                "session_id": SESSION,
                "cwd": os.path.realpath(tmp_path),
                "model": "",
                "effort": "",
            }
        )
    )
    result = _run(["--prompt=continue", f"--log={tmp_path / 'p.log'}", f"--resume-state={state}"], env, tmp_path)
    assert result.returncode == 79
    assert "changed session ID" in result.stderr
    assert json.loads(state.read_text())["session_id"] == SESSION


def test_session_change_on_resume_stops_the_cli_at_once(tmp_path: Path) -> None:
    # A new chat on the first event, then work that would outlast the test
    # unless the adapter stops it.
    bin_dir = tmp_path / "bin"
    _fake_cli(
        bin_dir,
        """
sys.stdin.read()
print(json.dumps({"type": "system", "subtype": "init", "session_id": "other-chat"}), flush=True)
__import__("time").sleep(60)
""",
    )
    env = _env(tmp_path, bin_dir)
    state = tmp_path / "resume.json"
    chat = tmp_path / "cursor-config/chats/0123abcd" / SESSION
    chat.mkdir(parents=True)
    (chat / "meta.json").write_text("{}")
    state.write_text(
        json.dumps(
            {
                "version": 1,
                "adapter": "cursor-cli",
                "session_id": SESSION,
                "cwd": os.path.realpath(tmp_path),
                "model": "",
                "effort": "",
            }
        )
    )
    started = time.monotonic()
    result = _run(["--prompt=continue", f"--log={tmp_path / 'p.log'}", f"--resume-state={state}"], env, tmp_path)
    assert time.monotonic() - started < 20
    assert result.returncode == SESSION_CHANGED_RC, result.stderr
    assert "changed session ID" in result.stderr
    assert json.loads(state.read_text())["session_id"] == SESSION


@pytest.mark.parametrize(
    ("field", "value"),
    [("adapter", "agy"), ("model", "grok-4.7-high"), ("effort", "high"), ("cwd", "/elsewhere")],
)
def test_mismatched_resume_state_is_rejected_before_launch(tmp_path: Path, field: str, value: str) -> None:
    bin_dir, capture = tmp_path / "bin", tmp_path / "capture.json"
    _recording_cli(bin_dir, capture)
    state = tmp_path / "resume.json"
    payload = {
        "version": 1,
        "adapter": "cursor-cli",
        "session_id": SESSION,
        "cwd": os.path.realpath(tmp_path),
        "model": "grok-4.7-low",
        "effort": "",
    }
    payload[field] = value
    state.write_text(json.dumps(payload))
    result = _run(
        ["--prompt=x", "--model=grok-4.7-low", f"--log={tmp_path / 'p.log'}", f"--resume-state={state}"],
        _env(tmp_path, bin_dir),
        tmp_path,
    )
    assert result.returncode == 1
    assert result.stderr.startswith("cursor-cli adapter: resume state")
    assert not capture.exists()


@pytest.mark.parametrize("session_id", ["-rf", " padded ", "bad\x01id"])
def test_unsafe_session_ids_are_rejected(tmp_path: Path, session_id: str) -> None:
    bin_dir, capture = tmp_path / "bin", tmp_path / "capture.json"
    _recording_cli(bin_dir, capture)
    state = tmp_path / "resume.json"
    state.write_text(
        json.dumps(
            {
                "version": 1,
                "adapter": "cursor-cli",
                "session_id": session_id,
                "cwd": os.path.realpath(tmp_path),
                "model": "",
                "effort": "",
            }
        )
    )
    result = _run(
        ["--prompt=x", f"--log={tmp_path / 'p.log'}", f"--resume-state={state}"], _env(tmp_path, bin_dir), tmp_path
    )
    assert result.returncode == 1 and not capture.exists()


def test_large_prompt_reaches_stdin_intact(tmp_path: Path) -> None:
    bin_dir, capture = tmp_path / "bin", tmp_path / "capture.json"
    _recording_cli(bin_dir, capture)
    prompt = tmp_path / "prompt.md"
    text = "".join(f"line {index} of a large Specular prompt\n" for index in range(60_000))  # ~2 MB
    prompt.write_text(text, encoding="utf-8")
    result = _run([f"--prompt-file={prompt}", f"--log={tmp_path / 'p.log'}"], _env(tmp_path, bin_dir), tmp_path)
    assert result.returncode == 0, result.stderr
    recorded = json.loads(capture.read_text())
    assert recorded["stdin_sha256"] == hashlib.sha256(text.encode()).hexdigest()
    assert all(len(arg) < 4096 for arg in recorded["argv"])


def test_model_and_effort_options(tmp_path: Path) -> None:
    bin_dir, capture = tmp_path / "bin", tmp_path / "capture.json"
    _recording_cli(bin_dir, capture)
    env = _env(tmp_path, bin_dir, CURSOR_MODEL="grok-4.7-low", CURSOR_EFFORT="high")
    log = tmp_path / "p.log"

    result = _run(["--prompt=x", f"--log={log}"], env, tmp_path)
    assert result.returncode == 0, result.stderr
    recorded = json.loads(capture.read_text())
    assert recorded["argv"][recorded["argv"].index("--model") + 1] == "grok-4.7-low"
    assert "--effort" not in recorded["argv"]
    assert "Cursor CLI has no effort option, so effort='high' is ignored" in result.stderr
    assert "for example grok-4.7-low" in result.stderr and "`cursor-agent models`" in result.stderr
    assert "CURSOR_MODEL" not in recorded["env"] and "CURSOR_EFFORT" not in recorded["env"]

    # An explicit empty value clears the environment fallback.
    result = _run(["--prompt=x", "--model=", "--effort=", f"--log={log}"], env, tmp_path)
    assert result.returncode == 0, result.stderr
    assert "--model" not in json.loads(capture.read_text())["argv"]
    assert "effort" not in result.stderr


def test_options_help_and_errors(tmp_path: Path) -> None:
    env = _env(tmp_path, tmp_path / "bin")
    shown = _run(["--help"], env, tmp_path)
    assert shown.returncode == 0 and "Adapter: cursor-cli" in shown.stdout and "cursor-agent models" in shown.stdout
    for argv, message in (
        (["--prompt=x"], "--log is required"),
        ([f"--log={tmp_path / 'l'}"], "one of --prompt or --prompt-file is required"),
        (["--prompt=x", "--prompt-file=y", f"--log={tmp_path / 'l'}"], "mutually exclusive"),
        (["--prompt=x", f"--log={tmp_path / 'l'}", "--bogus"], "unknown option: --bogus"),
        (["--prompt-file=/nonexistent", f"--log={tmp_path / 'l'}"], "prompt file not found"),
    ):
        result = _run(argv, env, tmp_path)
        assert result.returncode == 1 and result.stderr.startswith("cursor-cli adapter:"), (argv, result.stderr)
        assert message in result.stderr


def test_ignored_launcher_options_are_accepted(tmp_path: Path) -> None:
    bin_dir, capture = tmp_path / "bin", tmp_path / "capture.json"
    _recording_cli(bin_dir, capture)
    result = _run(
        ["--prompt=x", "--max-turns=30", "--claude-alias=claude", "--background", f"--log={tmp_path / 'p.log'}"],
        _env(tmp_path, bin_dir),
        tmp_path,
    )
    assert result.returncode == 0, result.stderr
    assert not any(
        arg.startswith(("--max-turns", "--claude-alias", "--background"))
        for arg in json.loads(capture.read_text())["argv"]
    )


def test_missing_cli_is_reported(tmp_path: Path) -> None:
    log = tmp_path / "p.log"
    env = _env(tmp_path, tmp_path / "empty-bin")
    env["PATH"] = str(tmp_path / "empty-bin")
    result = subprocess.run(
        [sys.executable, str(ADAPTER_PY), "--prompt=x", f"--log={log}"],
        env=env,
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 127
    assert "failed to launch cursor-agent" in log.read_text()
    assert json.loads(log.with_suffix(".usage.json").read_text())["agent"] == "cursor-cli"


def test_older_cli_version_warns(tmp_path: Path) -> None:
    bin_dir = tmp_path / "bin"
    _fake_cli(
        bin_dir,
        'sys.stdin.read(); print(json.dumps({"type": "result", "subtype": "success", "result": "ok", "session_id": "s"}))',
        version="2026.01.05-abcdef0",
    )
    result = _run(["--prompt=x", f"--log={tmp_path / 'p.log'}"], _env(tmp_path, bin_dir), tmp_path)
    assert result.returncode == 0
    assert "older than the oldest tested version 2026.11.22" in result.stderr


def test_api_key_is_never_written_to_logs(tmp_path: Path) -> None:
    bin_dir, capture = tmp_path / "bin", tmp_path / "capture.json"
    _recording_cli(bin_dir, capture)
    secret = "key_" + "s3cr3t" * 6
    log = tmp_path / "p.log"
    env = _env(tmp_path, bin_dir, CURSOR_API_KEY=secret, SPECULAR_ACTIVITY_LOG=str(tmp_path / "p.activity.jsonl"))
    assert _run(["--prompt=x", f"--log={log}"], env, tmp_path).returncode == 0
    assert json.loads(capture.read_text())["env"]["CURSOR_API_KEY"] == secret  # passed to Cursor via env only
    assert secret not in " ".join(json.loads(capture.read_text())["argv"])
    for path in (log, log.with_suffix(".usage.json"), tmp_path / "p.activity.jsonl"):
        assert secret not in path.read_text()


# ── Failure classification ──────────────────────────────────────────────────


def _failing_cli(
    bin_dir: Path, stderr_lines: list[str], exit_code: int = 1, events: list[dict[str, object]] | None = None
) -> None:
    _fake_cli(
        bin_dir,
        "sys.stdin.read()\n"
        f"for event in {events or []!r}:\n    print(json.dumps(event), flush=True)\n"
        f"for line in {stderr_lines!r}:\n    print(line, file=sys.stderr, flush=True)\n"
        f"raise SystemExit({exit_code})",
    )


@pytest.mark.parametrize(
    ("stderr_lines", "expected_rc"),
    [
        # Verbatim Cursor CLI 2026.11.22 diagnostics.
        (
            [
                "Error: Authentication required. Please run 'agent login' first, or set CURSOR_API_KEY environment variable."
            ],
            1,
        ),
        (["\x1b[33m⚠ Warning: The provided API key is invalid.\x1b[0m", "Please check you have the right key."], 1),
        (["Cannot use this model: nope. Available models: auto, grok-4.7-low"], 1),
        # Provider failures in the CLI's own text (not yet observed verbatim).
        (["Error: 429 Too Many Requests: rate limit exceeded"], RATE_LIMIT_RC),
        # Plan usage limit as reported on the Cursor forum (cursor-agent 2025.08.09).
        (
            [
                "You've hit your usage limit",
                "Switch to Auto for more usage or set a Spend Limit to continue with Sonnet.",
                "Your usage limits will reset when your monthly cycle ends on 12/1/2026.",
            ],
            RATE_LIMIT_RC,
        ),
        (["Error: HTTP 503 service unavailable"], TRANSIENT_FAILURE_RC),
        (["Error: output blocked by content filtering policy"], POLICY_BLOCKED_RC),
    ],
)
def test_cli_diagnostics_are_classified(tmp_path: Path, stderr_lines: list[str], expected_rc: int) -> None:
    bin_dir = tmp_path / "bin"
    _failing_cli(bin_dir, stderr_lines)
    log = tmp_path / "p.log"
    result = _run(["--prompt=x", f"--log={log}"], _env(tmp_path, bin_dir), tmp_path)
    assert result.returncode == expected_rc, result.stderr
    # The CLI's own diagnostic stays in the phase log for the user to read.
    assert stderr_lines[-1][-20:] in log.read_text()


@pytest.mark.parametrize(
    "diagnostic",
    [
        # Verbatim Cursor CLI 2026.11.22 output when logged out and for an unknown model.
        "Error: Authentication required. Please run 'agent login' first, or set CURSOR_API_KEY environment variable.",
        "Cannot use this model: nope. Available models: auto, grok-4.7-low",
    ],
)
def test_unclassified_cli_failure_shows_its_reason_on_stderr(tmp_path: Path, diagnostic: str) -> None:
    bin_dir = tmp_path / "bin"
    _failing_cli(bin_dir, [diagnostic])
    result = _run(["--prompt=x", f"--log={tmp_path / 'p.log'}"], _env(tmp_path, bin_dir), tmp_path)
    assert result.returncode == 1
    # A short one-line reason is complete, so the line does not point at the log.
    assert f"cursor-cli adapter: CLI exited with status 1: {diagnostic}\n" in result.stderr


def test_multi_line_failure_points_at_the_phase_log(tmp_path: Path) -> None:
    bin_dir = tmp_path / "bin"
    # Verbatim Cursor CLI 2026.11.22 output for an invalid API key.
    _failing_cli(
        bin_dir, ["\x1b[33m⚠ Warning: The provided API key is invalid.\x1b[0m", "Please check you have the right key."]
    )
    log = tmp_path / "p.log"
    result = _run(["--prompt=x", f"--log={log}"], _env(tmp_path, bin_dir), tmp_path)
    assert result.returncode == 1
    assert (
        "cursor-cli adapter: CLI exited with status 1: Please check you have the right key. "
        f"(2 lines; full message in {log})"
    ) in result.stderr
    assert "The provided API key is invalid." in log.read_text()


def test_shortened_reason_points_at_the_phase_log(tmp_path: Path) -> None:
    bin_dir = tmp_path / "bin"
    models = ", ".join(f"model-{n}" for n in range(60))
    _failing_cli(bin_dir, [f"Cannot use this model: nope. Available models: {models}"])
    log = tmp_path / "p.log"
    result = _run(["--prompt=x", f"--log={log}"], _env(tmp_path, bin_dir), tmp_path)
    assert result.returncode == 1
    assert "cursor-cli adapter: CLI exited with status 1: Cannot use this model: nope." in result.stderr
    assert f"... (full message in {log})" in result.stderr
    assert "model-59" not in result.stderr
    assert "model-59" in log.read_text()


def test_shortened_structured_error_points_at_the_phase_log(tmp_path: Path) -> None:
    bin_dir = tmp_path / "bin"
    failed = {"type": "result", "subtype": "error", "is_error": True, "result": "x" * 300, "session_id": "s"}
    _failing_cli(bin_dir, [], events=[failed])
    log = tmp_path / "p.log"
    result = _run(["--prompt=x", f"--log={log}"], _env(tmp_path, bin_dir), tmp_path)
    assert result.returncode == 1
    assert f"cursor-cli adapter: CLI exited with status 1: {'x' * 177}... (full message in {log})" in result.stderr


def test_output_before_the_last_json_event_is_not_the_reason(tmp_path: Path) -> None:
    bin_dir = tmp_path / "bin"
    assistant = {"type": "assistant", "session_id": "s", "message": {"content": [{"type": "text", "text": "hi"}]}}
    _fake_cli(
        bin_dir,
        "sys.stdin.read()\n"
        "print('Warning: slow network, retrying', file=sys.stderr, flush=True)\n"
        f"print(json.dumps({assistant!r}), flush=True)\n"
        "raise SystemExit(1)",
    )
    result = _run(["--prompt=x", f"--log={tmp_path / 'p.log'}"], _env(tmp_path, bin_dir), tmp_path)
    assert result.returncode == 1
    assert "slow network" not in result.stderr
    # The stream's own end is the reason instead.
    assert "CLI exited with status 1: stream ended without a Cursor result event\n" in result.stderr


def test_classified_and_successful_runs_add_no_failure_reason(tmp_path: Path) -> None:
    bin_dir = tmp_path / "bin"
    _failing_cli(bin_dir, ["Error: 429 Too Many Requests: rate limit exceeded"])
    result = _run(["--prompt=x", f"--log={tmp_path / 'p.log'}"], _env(tmp_path, bin_dir), tmp_path)
    assert result.returncode == RATE_LIMIT_RC
    assert "CLI exited with status" not in result.stderr
    _recording_cli(bin_dir, tmp_path / "capture.json")
    result = _run(["--prompt=x", f"--log={tmp_path / 'q.log'}"], _env(tmp_path, bin_dir), tmp_path)
    assert result.returncode == 0, result.stderr
    assert "CLI exited with status" not in result.stderr


def test_failed_result_text_is_classified(tmp_path: Path) -> None:
    bin_dir = tmp_path / "bin"
    failed = {
        "type": "result",
        "subtype": "error",
        "is_error": True,
        "result": "429 rate limit exceeded",
        "session_id": "s",
    }
    _failing_cli(bin_dir, [], exit_code=1, events=[failed])
    result = _run(["--prompt=x", f"--log={tmp_path / 'p.log'}"], _env(tmp_path, bin_dir), tmp_path)
    assert result.returncode == RATE_LIMIT_RC


def test_agent_text_quoting_provider_errors_is_not_classified(tmp_path: Path) -> None:
    bin_dir = tmp_path / "bin"
    quoted: dict[str, object] = {
        "type": "assistant",
        "session_id": "s",
        "message": {
            "content": [{"type": "text", "text": "The replica hit HTTP 503 service unavailable and 429 rate limit"}]
        },
    }
    # A crash after agent prose: the CLI's last line is the agent's JSON, not a diagnostic.
    _failing_cli(bin_dir, [], exit_code=1, events=[quoted])
    result = _run(["--prompt=x", f"--log={tmp_path / 'p.log'}"], _env(tmp_path, bin_dir), tmp_path)
    assert result.returncode == 1
    # Successful completion quoting the same text stays successful.
    _recording_cli(bin_dir, tmp_path / "capture.json", text="Fixed: HTTP 503 service unavailable, 429 rate limit")
    result = _run(["--prompt=x", f"--log={tmp_path / 'q.log'}"], _env(tmp_path, bin_dir), tmp_path)
    assert result.returncode == 0, result.stderr


def test_native_specular_status_codes_are_not_passed_through(tmp_path: Path) -> None:
    for native in (74, 72):
        bin_dir = tmp_path / f"bin{native}"
        _failing_cli(bin_dir, ["something unrelated broke"], exit_code=native)
        result = _run(["--prompt=x", f"--log={tmp_path / 'p.log'}"], _env(tmp_path, bin_dir), tmp_path)
        assert result.returncode == 1


# ── Per-run MCP servers ─────────────────────────────────────────────────────


def _tlc_tool_json() -> str:
    entry = {"command": "/opt/tlc/python", "args": ["/opt/specular/tools/tlc_tools/mcp_server.py"], "env": {"A": "1"}}
    return json.dumps({"mcpServers": {"specular_tlc": {**entry, "tools": ["*"], "timeout": 1000}}})


def _context_mcp_json() -> str:
    # Specular's context configuration also carries the TLC server; Cursor takes it from SPECULAR_TLC_TOOL_JSON.
    entry = {"command": "/ctx/python", "args": ["/specular/tools/context_control/mcp_server.py"], "env": {"B": "2"}}
    return json.dumps({"mcpServers": {"specular_context": entry, "specular_tlc": {"command": "ignored"}}})


_TLC_ENTRY = {
    "command": "/opt/tlc/python",
    "args": ["/opt/specular/tools/tlc_tools/mcp_server.py"],
    # The run's own server environment, plus a wait below Cursor's fixed 60 s tool-call limit.
    "env": {"A": "1", "SPECULAR_TLC_TOOL_WAIT_LIMIT": "45"},
    "tools": ["*"],
    "timeout": 1000,
}


def test_tlc_server_is_passed_as_a_temporary_plugin(tmp_path: Path) -> None:
    bin_dir, capture = tmp_path / "bin", tmp_path / "capture.json"
    _recording_cli(bin_dir, capture)
    workspace = tmp_path / "ws"
    workspace.mkdir()
    env = _env(tmp_path, bin_dir, SPECULAR_TLC_TOOL_JSON=_tlc_tool_json())
    result = _run(["--prompt=x", f"--log={tmp_path / 'p.log'}"], env, workspace)
    assert result.returncode == 0, result.stderr

    recorded = json.loads(capture.read_text())
    plugin = recorded["plugin"]
    # Cursor names the servers plugin-<directory name>-<server>: the name must not vary between launches.
    assert Path(plugin["dir"]).name == "specular"
    assert plugin["manifest"] == {"name": "specular"}
    assert plugin["mcp"] == {"mcpServers": {"specular_tlc": _TLC_ENTRY}}  # not a context-control phase
    assert plugin["mcp_mode"] == 0o600 and plugin["parent_mode"] == 0o700
    assert workspace.resolve() not in Path(plugin["dir"]).resolve().parents
    assert not Path(plugin["dir"]).exists()  # removed when the launch ends
    # Nothing is written or approved: no workspace file, no user configuration, no
    # `mcp` subcommand, no --approve-mcps (which would also approve the repository's own servers).
    assert list(workspace.iterdir()) == []
    assert not (tmp_path / "home/.cursor").exists()
    assert not (tmp_path / "cursor-config/mcp-subcommands.log").exists()
    assert "--approve-mcps" not in recorded["argv"]


@pytest.mark.parametrize(("phase", "expected"), [("main", True), ("incremental", True), ("spec_validation", False)])
def test_context_tools_are_passed_only_for_context_phases(tmp_path: Path, phase: str, expected: bool) -> None:
    bin_dir, capture = tmp_path / "bin", tmp_path / "capture.json"
    _recording_cli(bin_dir, capture)
    env = _env(
        tmp_path,
        bin_dir,
        SPECULAR_PHASE=phase,
        SPECULAR_CONTEXT_MCP_JSON=_context_mcp_json(),
        SPECULAR_TLC_TOOL_JSON=_tlc_tool_json(),
    )
    assert _run(["--prompt=x", f"--log={tmp_path / 'p.log'}"], env, tmp_path).returncode == 0
    servers = json.loads(capture.read_text())["plugin"]["mcp"]["mcpServers"]
    assert servers["specular_tlc"] == _TLC_ENTRY
    if expected:
        assert servers["specular_context"] == {
            "command": "/ctx/python",
            "args": ["/specular/tools/context_control/mcp_server.py"],
            "env": {"B": "2"},
        }
    else:
        assert "specular_context" not in servers


def test_resumed_chat_gets_the_plugin_again(tmp_path: Path) -> None:
    bin_dir, capture = tmp_path / "bin", tmp_path / "capture.json"
    _recording_cli(bin_dir, capture)
    env = _env(tmp_path, bin_dir, SPECULAR_TLC_TOOL_JSON=_tlc_tool_json())
    log, state = tmp_path / "phase.log", tmp_path / "resume.json"
    assert _run(["--prompt=x", f"--log={log}", f"--resume-state={state}"], env, tmp_path).returncode == 0
    first = json.loads(capture.read_text())
    result = _run(["--prompt=Continue", f"--log={log}", f"--resume-state={state}"], env, tmp_path)
    assert result.returncode == 0, result.stderr
    resumed = json.loads(capture.read_text())
    assert resumed["argv"][resumed["argv"].index("--resume") + 1] == SESSION
    assert resumed["plugin"]["mcp"] == first["plugin"]["mcp"]
    assert Path(resumed["plugin"]["dir"]).name == Path(first["plugin"]["dir"]).name == "specular"


def test_runs_without_specular_servers_get_no_plugin(tmp_path: Path) -> None:
    bin_dir, capture = tmp_path / "bin", tmp_path / "capture.json"
    _recording_cli(bin_dir, capture)
    cases: list[dict[str, str]] = [
        {},
        {"SPECULAR_TLC_TOOL_JSON": "{not json"},
        {"SPECULAR_TLC_TOOL_JSON": json.dumps({"mcpServers": {}})},
        # Context JSON outside a context phase.
        {"SPECULAR_PHASE": "spec_validation", "SPECULAR_CONTEXT_MCP_JSON": _context_mcp_json()},
    ]
    for extra in cases:
        result = _run(["--prompt=x", f"--log={tmp_path / 'p.log'}"], _env(tmp_path, bin_dir, **extra), tmp_path)
        assert result.returncode == 0, result.stderr
        recorded = json.loads(capture.read_text())
        assert recorded["plugin"] is None and "--plugin-dir" not in recorded["argv"], extra


def test_plugin_is_created_beside_the_run_tlc_configuration(tmp_path: Path) -> None:
    bin_dir, capture = tmp_path / "bin", tmp_path / "capture.json"
    _recording_cli(bin_dir, capture)
    tools = tmp_path / "work/.tlc-tasks"
    tools.mkdir(parents=True)
    config = tools / "connection-1.json"
    config.write_text(_tlc_tool_json())
    env = _env(tmp_path, bin_dir, SPECULAR_TLC_TOOL_JSON=_tlc_tool_json(), SPECULAR_TLC_TOOL_CONFIG=str(config))
    assert _run(["--prompt=x", f"--log={tmp_path / 'p.log'}"], env, tmp_path).returncode == 0
    plugin = Path(json.loads(capture.read_text())["plugin"]["dir"])
    assert plugin.name == "specular" and plugin.parent.parent == tools
    assert sorted(path.name for path in tools.iterdir()) == ["connection-1.json"]  # removed after the launch


def test_plugin_left_by_a_killed_adapter_stays_in_the_run_directory(tmp_path: Path) -> None:
    # Specular stops an interrupted agent's process group with SIGKILL after a short grace period.
    bin_dir = tmp_path / "bin"
    seen = tmp_path / "plugin-dir.txt"
    _fake_cli(
        bin_dir,
        f"open({str(seen)!r}, 'w').write(sys.argv[sys.argv.index('--plugin-dir') + 1])\n"
        "import signal; os.kill(os.getppid(), signal.SIGKILL); raise SystemExit(1)",
    )
    tools = tmp_path / "work/.tlc-tasks"
    tools.mkdir(parents=True)
    config = tools / "connection-1.json"
    config.write_text(_tlc_tool_json())
    env = _env(tmp_path, bin_dir, SPECULAR_TLC_TOOL_JSON=_tlc_tool_json(), SPECULAR_TLC_TOOL_CONFIG=str(config))
    result = _run(["--prompt=x", f"--log={tmp_path / 'p.log'}"], env, tmp_path)
    assert result.returncode != 0
    plugin = Path(seen.read_text())
    assert plugin.is_dir() and plugin.parent.parent == tools


def _recording_node(bin_dir: Path, calls: Path) -> None:
    """A fake `node` that records the sandbox backend's arguments and runs the wrapped command."""
    node = bin_dir / "node"
    node.write_text(
        f'#!/usr/bin/env bash\nprintf "%s\\n" "$@" > {str(calls)!r}\n'
        'while [[ "$1" != "--" ]]; do shift; done\nshift\nexec "$@"\n',
        encoding="utf-8",
    )
    node.chmod(0o755)


def test_sandbox_wraps_cursor_and_allows_only_its_state_dirs(tmp_path: Path) -> None:
    bin_dir, capture, calls = tmp_path / "bin", tmp_path / "capture.json", tmp_path / "sandbox-args.txt"
    _recording_cli(bin_dir, capture)
    _recording_node(bin_dir, calls)
    work_dir = tmp_path / "run"
    work_dir.mkdir()
    workspace = tmp_path / "repo" / "sub"
    workspace.mkdir(parents=True)
    (tmp_path / "repo" / ".git").mkdir()
    env = _env(
        tmp_path,
        bin_dir,
        SPECULAR_SANDBOX="on",
        SPECULAR_SANDBOX_BACKEND="/x/backend.mjs",
        SPECULAR_WORK_DIR=str(work_dir),
        SPECULAR_TLC_TOOL_JSON=_tlc_tool_json(),
        CURSOR_DATA_DIR=str(tmp_path / "cursor-data"),
    )
    result = _run(["--prompt=x", f"--log={tmp_path / 'p.log'}"], env, workspace)
    assert result.returncode == 0, result.stderr

    recorded = json.loads(capture.read_text())
    policies = recorded["env"]["CURSOR_SANDBOX_POLICY_DIR"]
    # Only this workspace's chats and project entries (named after the directory,
    # its Git root, the worker socket, and each --add-dir directory, which Cursor
    # trusts too); and the directory for the policy file of the check Cursor runs
    # on its own sandbox, private to this launch and removed after it.
    argv = recorded["argv"]
    add_dirs = [argv[i + 1] for i, arg in enumerate(argv) if arg == "--add-dir"]
    assert str(work_dir) in add_dirs
    projects = tmp_path / "cursor-data" / "projects"
    state = [
        tmp_path / "cursor-config" / "chats" / hashlib.md5(str(workspace).encode()).hexdigest(),
        projects / cursor_cli._cursor_slug(str(workspace)),
        projects / cursor_cli._cursor_slug(str(tmp_path / "repo")),
        cursor_cli._cursor_worker_dir(env, tmp_path / "cursor-data", tmp_path / "repo"),
        *(projects / cursor_cli._cursor_slug(directory) for directory in add_dirs),
    ]
    args = calls.read_text().splitlines()
    separator = args.index("--")
    assert args[:separator] == [
        "/x/backend.mjs",
        "--workspace",
        str(work_dir),
        *[item for path in [*map(str, state), policies] for item in ("--write", path)],
    ]
    assert all(path.is_dir() for path in state)  # srt ignores a write path that does not exist
    assert Path(policies).name.startswith("cursor-sandbox-policies-") and not Path(policies).exists()
    # The sandbox wraps the whole Cursor command, including the run's plugin.
    assert args[separator + 1 :] == ["cursor-agent", *recorded["argv"]]
    assert "--plugin-dir" in recorded["argv"]


def test_sandbox_off_launches_cursor_directly(tmp_path: Path) -> None:
    bin_dir, capture, calls = tmp_path / "bin", tmp_path / "capture.json", tmp_path / "sandbox-args.txt"
    _recording_cli(bin_dir, capture)
    _recording_node(bin_dir, calls)
    for extra in ({}, {"SPECULAR_SANDBOX": "off"}):
        result = _run(["--prompt=x", f"--log={tmp_path / 'p.log'}"], _env(tmp_path, bin_dir, **extra), tmp_path)
        assert result.returncode == 0, result.stderr
    assert not calls.exists()
    assert "CURSOR_SANDBOX_POLICY_DIR" not in json.loads(capture.read_text())["env"]
    assert not (tmp_path / "home" / ".cursor" / "projects").exists()


def test_sandbox_project_entries_follow_cursors_naming(tmp_path: Path) -> None:
    # The names Cursor CLI 2026.12.01 created with CURSOR_DATA_DIR=/tmp/cursor-golden-data
    # in this directory: one after the directory, and the worker socket directory,
    # cut at 83 characters and given a hash because the path exceeds 91.
    data = Path("/tmp/cursor-golden-data")
    root = Path("/tmp/cursor-golden/a-workspace-directory-with-a-rather-long-name-to-exceed-the-socket-limit")
    assert (
        cursor_cli._cursor_slug(str(root))
        == "tmp-cursor-golden-a-workspace-directory-with-a-rather-long-name-to-exceed-the-socket-limit"
    )
    assert cursor_cli._cursor_worker_dir({}, data, root) == (
        data / "projects" / "tmp-cursor-golden-a-workspace-directory-with-a-rat-a9a6fde"
    )
    home = Path("/home/u/.cursor")
    assert cursor_cli._cursor_worker_dir({}, home, Path("/w/short")) == home / "projects" / "w-short"
    # A long data directory moves the socket out of it, to TMPDIR.
    long_data = Path("/" + "d" * 90)
    assert cursor_cli._cursor_worker_dir({"TMPDIR": "/scratch/"}, long_data, Path("/w")) == Path("/scratch/.cursor/w")
    # The project root is the nearest directory up holding .git, else the directory itself.
    (tmp_path / "repo" / "a" / "b").mkdir(parents=True)
    (tmp_path / "repo" / ".git").write_text("gitdir: elsewhere")  # a worktree's .git file counts too
    assert cursor_cli._cursor_project_root(tmp_path / "repo" / "a" / "b") == tmp_path / "repo"
    # A path outside any repository (tmp_path itself may be inside one).
    plain = Path("/nonexistent-specular-test/plain")
    assert cursor_cli._cursor_project_root(plain) == plain


def test_plugin_is_removed_when_cursor_fails(tmp_path: Path) -> None:
    bin_dir = tmp_path / "bin"
    seen = tmp_path / "plugin-dir.txt"
    _fake_cli(
        bin_dir,
        f"open({str(seen)!r}, 'w').write(sys.argv[sys.argv.index('--plugin-dir') + 1])\n"
        "sys.stdin.read(); print('boom', file=sys.stderr); raise SystemExit(1)",
    )
    env = _env(tmp_path, bin_dir, SPECULAR_TLC_TOOL_JSON=_tlc_tool_json())
    result = _run(["--prompt=x", f"--log={tmp_path / 'p.log'}"], env, tmp_path)
    assert result.returncode != 0
    plugin = Path(seen.read_text())
    assert plugin.name == "specular" and not plugin.parent.exists()


def test_chat_with_messages_but_no_meta_is_resumable(tmp_path: Path) -> None:
    bin_dir, capture = tmp_path / "bin", tmp_path / "capture.json"
    _recording_cli(bin_dir, capture)
    env = _env(tmp_path, bin_dir)
    log, state = tmp_path / "phase.log", tmp_path / "resume.json"
    assert _run(["--prompt=x", f"--log={log}", f"--resume-state={state}"], env, tmp_path).returncode == 0
    for meta in (tmp_path / "cursor-config/chats").glob(f"*/{SESSION}/meta.json"):
        (meta.parent / "store.db").write_bytes(b"x")
        meta.unlink()
    result = _run(["--prompt=Continue", f"--log={log}", f"--resume-state={state}"], env, tmp_path)
    assert result.returncode == 0, result.stderr
    argv = json.loads(capture.read_text())["argv"]
    assert argv[argv.index("--resume") + 1] == SESSION


# ── Skills ──────────────────────────────────────────────────────────────────


def test_skill_refs_materialize_local_paths() -> None:
    for adapter in ("cursor-cli", str(ADAPTER_SH)):
        rendered = materialize_skill_refs(f"Use {prompt_skill_ids('code-analysis')}", adapter)
        assert "read the local Specular skill file at" in rendered
        assert rendered.endswith("SKILL.md`)")
