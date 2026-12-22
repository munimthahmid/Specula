"""Unit tests for the Kiro CLI (kiro-cli) adapter.

The stream fixtures under fixtures/kiro-cli/ are recorded Kiro CLI 3.7.1
`chat --v3 --no-interactive --output-format stream-json` output, with paths,
IDs and the user's context and steering listings removed. Invocation tests put
a fake `kiro-cli` first on PATH.
"""

from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
from pathlib import Path

import pytest

from specular import context_runner
from specular.adapters.utils.event_stream import parse_events, stream_events
from specular.adapters.utils.policy import POLICY_BLOCKED_RC
from specular.adapters.utils.transient import TRANSIENT_FAILURE_RC
from specular.adapters.utils.usage import UsageTotals
from specular.context_control import CONFIRMATION_YIELD_RC

REPO_ROOT = Path(__file__).resolve().parents[3]
ADAPTER_SH = REPO_ROOT / "scripts/launch/adapters/kiro-cli.sh"
FIXTURES = Path(__file__).parents[1] / "fixtures/kiro-cli"
RATE_LIMIT_RC = 75
SESSION = "sess_5b1c2a52-3f0e-4c0a-9d6e-0f3a8f1c7d21"


def _lines(name: str) -> list[bytes]:
    return [line.encode() + b"\n" for line in (FIXTURES / name).read_text(encoding="utf-8").splitlines()]


def _run_error(message: str, **fields: str) -> bytes:
    data: dict[str, object] = {"sessionId": SESSION, "stage": "prompt", "message": message, **fields}
    return json.dumps({"type": "runError", "data": data}).encode() + b"\n"


# ── Event stream ────────────────────────────────────────────────────────────


def test_recorded_tool_stream_renders_log_usage_and_session(tmp_path: Path) -> None:
    activity = tmp_path / "agent.activity.jsonl"
    log = tmp_path / "agent.log"
    status = stream_events("kiro-cli", activity, log, _lines("tools.jsonl"))

    assert status.successful_terminal is True
    assert status.terminal_error is None
    assert status.structured_error is None
    assert status.session_id == SESSION
    assert log.read_text(encoding="utf-8").splitlines() == [
        "reading a.txt",
        "running ls /nonexistent_dir",
        "adapter tool error: Run Command: Exit Code: 2",
        "editing b.txt",
        "FIN",
    ]
    # Kiro reports credits, not tokens or dollars.
    assert status.usage["session_id"] == SESSION
    assert status.usage["total_cost_usd"] is None
    assert status.usage["credits"] == pytest.approx(0.16059556351575455)
    assert status.usage["usage"] == {}
    assert UsageTotals.from_payload(status.usage).credits == status.usage["credits"]

    # Bookkeeping updates, tool progress and successful tool results (which replay
    # whole files and command output) stay out of the activity sidecar.
    records = [json.loads(line) for line in activity.read_text(encoding="utf-8").splitlines()]
    updates = [r["data"]["update"] for r in records if r["type"] == "sessionUpdate"]
    kinds = [u["sessionUpdate"] for u in updates]
    assert "config_option_update" not in kinds and "available_commands_update" not in kinds
    assert [u["status"] for u in updates if u["sessionUpdate"] == "tool_call_update"] == ["failed"]
    assert [u["sessionUpdate"] for u in updates if u["sessionUpdate"] == "tool_call"] == ["tool_call"] * 3
    assert not any("breakdown" in str(u) for u in updates)
    assert records[-1]["type"] == "runFinished"


def test_concise_progress_shows_tools_and_the_final_text() -> None:
    lines = [line.decode() for line in _lines("tools.jsonl")]
    assert parse_events("kiro-cli", lines) == [
        "reading a.txt",
        "running ls /nonexistent_dir",
        "adapter tool error: Run Command: Exit Code: 2",
        "editing b.txt",
        "FIN",
    ]


def test_message_chunks_join_into_one_line_between_tool_lines(tmp_path: Path) -> None:
    def chunk(text: str) -> bytes:
        update = {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": text}}
        return json.dumps({"type": "sessionUpdate", "data": {"sessionId": SESSION, "update": update}}).encode() + b"\n"

    tool: dict[str, object] = {"sessionUpdate": "tool_call", "toolCallId": "t", "title": "Run Command"}
    tool.update(kind="execute", rawInput={"command": "make"})
    lines = [
        chunk("Checking the "),
        chunk("build."),
        json.dumps({"type": "sessionUpdate", "data": {"sessionId": SESSION, "update": tool}}).encode() + b"\n",
        chunk("All good.\n"),
    ]
    log = tmp_path / "agent.log"
    stream_events("kiro-cli", tmp_path / "a.jsonl", log, lines)
    assert log.read_text(encoding="utf-8") == "Checking the build.\nrunning make\nAll good.\n"


def test_run_error_is_a_structured_failure(tmp_path: Path) -> None:
    log = tmp_path / "agent.log"
    status = stream_events("kiro-cli", tmp_path / "a.jsonl", log, _lines("run-error.jsonl"))
    assert status.successful_terminal is False
    assert status.structured_error is not None and "'nope-model' is not available" in status.structured_error
    assert status.terminal_error is not None and "stream ended" not in status.terminal_error
    assert status.rate_limit_error is None and status.transient_error is None and status.policy_block_error is None
    assert status.session_id == SESSION
    assert "adapter error: The model 'nope-model' is not available" in log.read_text(encoding="utf-8")


@pytest.mark.parametrize(
    ("fields", "message"),
    [
        ({"errorType": "ThrottlingException", "retryErrorType": "THROTTLING"}, "Request failed"),
        ({"retryErrorType": "THROTTLING"}, "Request failed"),
        ({}, "Too many requests, please slow down (429)"),
    ],
)
def test_throttling_is_a_rate_limit(tmp_path: Path, fields: dict[str, str], message: str) -> None:
    status = stream_events("kiro-cli", tmp_path / "a.jsonl", tmp_path / "a.log", [_run_error(message, **fields)])
    assert status.rate_limit_error is not None
    assert status.transient_error is None


@pytest.mark.parametrize(
    "fields",
    [
        {"errorType": "InternalServerException", "retryErrorType": "SERVER_ERROR"},
        {"retryErrorType": "SERVER_ERROR"},
    ],
)
def test_server_errors_are_transient(tmp_path: Path, fields: dict[str, str]) -> None:
    status = stream_events(
        "kiro-cli", tmp_path / "a.jsonl", tmp_path / "a.log", [_run_error("Request failed", **fields)]
    )
    assert status.transient_error is not None
    assert status.rate_limit_error is None


def test_client_errors_are_not_retried(tmp_path: Path) -> None:
    fields = {"errorType": "InvalidModelError", "retryErrorType": "CLIENT_ERROR"}
    status = stream_events(
        "kiro-cli", tmp_path / "a.jsonl", tmp_path / "a.log", [_run_error("No such model", **fields)]
    )
    assert status.rate_limit_error is None and status.transient_error is None and status.policy_block_error is None


def test_agent_text_is_never_classified_as_a_failure(tmp_path: Path) -> None:
    def chunk(text: str) -> bytes:
        update = {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": text}}
        return json.dumps({"type": "sessionUpdate", "data": {"sessionId": SESSION, "update": update}}).encode() + b"\n"

    finished = {"sessionId": SESSION, "status": "success", "stopReason": "end_turn", "finalText": "rate limit 429"}
    lines = [chunk("The test expects a 429 rate limit"), json.dumps({"type": "runFinished", "data": finished}).encode()]
    status = stream_events("kiro-cli", tmp_path / "a.jsonl", tmp_path / "a.log", lines)
    assert status.successful_terminal and status.rate_limit_error is None and status.transient_error is None


def test_unsuccessful_run_finished_is_a_failure(tmp_path: Path) -> None:
    finished = {"sessionId": SESSION, "status": "interrupted", "stopReason": "cancelled", "finalText": "partial"}
    log = tmp_path / "a.log"
    status = stream_events(
        "kiro-cli", tmp_path / "a.jsonl", log, [json.dumps({"type": "runFinished", "data": finished}).encode()]
    )
    assert status.successful_terminal is False
    assert status.structured_error == "run ended with status 'interrupted' (stopReason 'cancelled')"
    assert status.terminal_error is not None
    assert "partial" not in log.read_text(encoding="utf-8")  # the agent's own text is not an error message


def test_stream_without_a_terminal_record_is_an_error(tmp_path: Path) -> None:
    status = stream_events("kiro-cli", tmp_path / "a.jsonl", tmp_path / "a.log", _lines("tools.jsonl")[:-1])
    assert status.successful_terminal is False
    assert status.terminal_error == "stream ended without a Kiro runFinished event"


def test_resumed_stream_keeps_the_session_id(tmp_path: Path) -> None:
    status = stream_events("kiro-cli", tmp_path / "a.jsonl", tmp_path / "a.log", _lines("resume.jsonl"))
    assert status.successful_terminal and status.session_id == SESSION


def test_credits_add_up_across_turns() -> None:
    totals = UsageTotals()
    from specular.adapters.utils.usage import accumulate_usage

    for value in (0.25, 0.5):
        metering = [{"value": value, "unit": "credit", "unitPlural": "credits"}]
        record = {"type": "metadata", "data": {"sessionId": SESSION, "meteringUsage": metering}}
        accumulate_usage("kiro-cli", record, totals)
    accumulate_usage(
        "kiro-cli", {"type": "metadata", "data": {"meteringUsage": [{"value": True, "unit": "credit"}]}}, totals
    )
    assert totals.credits == 0.75 and totals.session_id == SESSION
    # Agents that report no credits keep their payload unchanged.
    assert "credits" not in UsageTotals().as_payload("codex")


# ── Adapter invocation (fake kiro-cli) ──────────────────────────────────────


def _fake_cli(bin_dir: Path, body: str, *, version: str = "kiro-cli 3.7.1") -> None:
    """Install a fake `kiro-cli`; it answers `--version` and otherwise runs ``body``."""
    bin_dir.mkdir(parents=True, exist_ok=True)
    fake = bin_dir / "kiro-cli"
    fake.write_text(
        f"#!{sys.executable}\n"
        "import json, os, sys\n"
        f"if sys.argv[1:] == ['--version']:\n    print({version!r}); raise SystemExit(0)\n"
        f"{body}\n",
        encoding="utf-8",
    )
    fake.chmod(fake.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)


def _recording_cli(bin_dir: Path, capture: Path, *, session: str = SESSION, text: str = "DONE_OK") -> None:
    """A fake that records argv/stdin/env and succeeds like Kiro."""
    _fake_cli(
        bin_dir,
        f"""
stdin = sys.stdin.read()
json.dump({{
    "argv": sys.argv[1:],
    "stdin": stdin,
    "cwd": os.getcwd(),
    "env": {{k: v for k, v in os.environ.items() if k.startswith("KIRO_")}},
}}, open({str(capture)!r}, "w"))
sid = {session!r}
print(json.dumps({{"type": "runStarted", "data": {{"payloadSchema": "acp", "engine": "v3"}}}}))
update = {{"sessionUpdate": "agent_message_chunk", "content": {{"type": "text", "text": {text!r}}}}}
print(json.dumps({{"type": "sessionUpdate", "data": {{"sessionId": sid, "update": update}}}}))
metering = [{{"value": 0.5, "unit": "credit", "unitPlural": "credits"}}]
print(json.dumps({{"type": "metadata", "data": {{"sessionId": sid, "meteringUsage": metering}}}}))
print(json.dumps({{"type": "runFinished", "data": {{"sessionId": sid, "status": "success", "stopReason": "end_turn",
    "finalText": {text!r}}}}}))
""",
    )


def _env(tmp_path: Path, bin_dir: Path, **extra: str) -> dict[str, str]:
    env = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith(
            ("KIRO_", "SPECULAR_TLC_TOOL_", "SPECULAR_CONTEXT_", "SPECULAR_PHASE", "SPECULAR_SANDBOX")
        )
    }
    env["PATH"] = f"{bin_dir}{os.pathsep}{env.get('PATH', '')}"
    env["HOME"] = str(tmp_path / "home")
    env.update(extra)
    return env


def _run(argv: list[str], env: dict[str, str], cwd: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run([str(ADAPTER_SH), *argv], env=env, cwd=cwd, capture_output=True, text=True, check=False)


def test_summary_shows_kiro_tokens_as_unknown(tmp_path: Path) -> None:
    from specular.context_runner import publish_usage
    from specular.resource_summary import (
        SUMMARY_FILENAME,
        ResourceInvocationRecorder,
        ResourceSummaryTracker,
        _parse_usage_file,
    )

    bin_dir, work = tmp_path / "bin", tmp_path / "demo"
    work.mkdir()
    _recording_cli(bin_dir, tmp_path / "capture.json")
    tracker = ResourceSummaryTracker(
        {"demo": work}, output_root=tmp_path, maximum_parallelism="1", tlc_memory_limit="8G", tlc_worker_limit="4"
    )
    tracker.initialize(resume=False)
    recorder = ResourceInvocationRecorder(tmp_path, "phase1", "a" * 32)
    recorder.start_target("demo", work)
    recorder.note_agent(work, work / "agent.usage.json")
    assert _run(["--prompt=x", f"--log={work / 'agent.log'}"], _env(tmp_path, bin_dir), work).returncode == 0
    recorder.finish_target("demo")
    tracker.capture_invocation("phase1", ["demo"], "a" * 32)

    usage = tracker.usage("demo")
    assert usage is not None
    phases = usage.to_object()["phases"]
    assert isinstance(phases, dict)
    phase = phases["phase1"]
    assert phase["total_tokens"] is None and phase["cached_input_tokens"] is None and phase["cost_usd"] is None
    assert phase["complete"] is False
    summary = (work / SUMMARY_FILENAME).read_text().splitlines()
    assert next(line for line in summary if line.startswith("| Phase 1 |")).endswith("| - | - |")

    record = _parse_usage_file(work, work / "agent.usage.json")
    rounds = tmp_path / "main.usage.json"
    publish_usage(rounds, "kiro-cli", SESSION, [record, record])
    assert json.loads(rounds.read_text())["usage"] == {"total_tokens": None, "cached_input_tokens": None}


def test_invocation_rules_resume_and_usage(tmp_path: Path) -> None:
    bin_dir, capture = tmp_path / "bin", tmp_path / "capture.json"
    _recording_cli(bin_dir, capture)
    rules = tmp_path / "rules.md"
    rules.write_text("NEVER SKIP CHECKS", encoding="utf-8")
    env = _env(tmp_path, bin_dir, KIRO_MODEL="claude-sonnet-5.5", KIRO_EFFORT="high")
    log, state = tmp_path / "phase.log", tmp_path / "resume.json"

    first = _run(
        ["--prompt=Check invariant", f"--system-prompt-file={rules}", f"--log={log}", f"--resume-state={state}"],
        env,
        tmp_path,
    )
    assert first.returncode == 0, first.stderr
    recorded = json.loads(capture.read_text())
    argv = recorded["argv"]
    assert argv[:2] == ["chat", "--v3"]
    for flag in ("--no-interactive", "--trust-all-tools"):
        assert flag in argv
    assert argv[argv.index("--output-format") + 1] == "stream-json"
    assert argv[argv.index("--model") + 1] == "claude-sonnet-5.5"
    assert argv[argv.index("--effort") + 1] == "high"
    assert not any(arg in {"--resume", "-r", "--resume-id"} for arg in argv)
    assert not any("Check invariant" in arg for arg in argv)  # the prompt travels on stdin only
    assert recorded["stdin"] == "NEVER SKIP CHECKS\n\n---\n\nCheck invariant"
    assert "KIRO_MODEL" not in recorded["env"] and "KIRO_EFFORT" not in recorded["env"]
    assert log.read_text().strip() == "DONE_OK"
    assert json.loads(state.read_text())["session_id"] == SESSION
    usage = json.loads(log.with_suffix(".usage.json").read_text())
    assert usage["agent"] == "kiro-cli" and usage["session_id"] == SESSION
    assert usage["total_cost_usd"] is None and usage["credits"] == 0.5
    assert usage["usage"] == {}

    # A resume continues the exact session and does not duplicate the rules.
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
    recorded = json.loads(capture.read_text())
    assert recorded["argv"][recorded["argv"].index("--resume-id") + 1] == SESSION
    assert "--resume" not in recorded["argv"]
    assert recorded["stdin"].count("NEVER SKIP CHECKS") == 1


def test_old_kiro_does_not_offer_compaction(tmp_path: Path) -> None:
    bin_dir, capture = tmp_path / "bin", tmp_path / "capture.json"
    _recording_cli(bin_dir, capture)  # Kiro CLI 3.7.1
    env = _env(
        tmp_path,
        bin_dir,
        SPECULAR_PHASE="main",
        SPECULAR_CONTEXT_REQUEST=str(tmp_path / "request.json"),
        SPECULAR_CONTEXT_PYTHON=sys.executable,
        SPECULAR_ROOT=str(REPO_ROOT),
    )
    result = _run(["--prompt=Start", f"--log={tmp_path / 'agent.log'}"], env, tmp_path)
    assert result.returncode == 0, result.stderr
    assert json.loads(capture.read_text())["stdin"] == "Start"


@pytest.mark.parametrize("phase", ["main", "incremental"])
def test_kiro_compaction_resumes_the_same_chat_and_keeps_credits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, phase: str
) -> None:
    _fake_cli(
        tmp_path / "bin",
        """
import subprocess
sid = "sess_original"
if sys.argv[1] == "acp":
    for line in sys.stdin:
        msg = json.loads(line)
        if msg["method"] == "initialize":
            features = {"strictSessionLoad": True, "extensionMethods": ["_kiro/session/compact"]}
            result = {"agentCapabilities": {"loadSession": True, "_meta": {"kiro": features}}}
        elif msg["method"] == "session/load":
            assert msg["params"]["sessionId"] == sid
            result = {"_meta": {"id": sid}}
        else:
            assert msg["method"] == "_kiro/session/compact" and msg["params"]["sessionId"] == sid
            update = {"sessionUpdate": "session_info_update", "_meta": {"kiro": {"kind": "summarization_completed"}}}
            print(json.dumps({"method": "session/update", "params": {"sessionId": sid, "update": update}}))
            result = {"success": True}
        print(json.dumps({"id": msg["id"], "result": result}), flush=True)
    sys.exit(0)
prompt = sys.stdin.read()
assert "request_context_compaction" not in prompt
if "--resume-id" in sys.argv:
    assert sys.argv[sys.argv.index("--resume-id") + 1] == sid
    assert "saved handoff.md" in prompt and "completed" in prompt
    text = "DONE"
else:
    # Run the exact command from the prompt, with no python3 on the agent's PATH.
    command, = (line for line in prompt.splitlines() if 'request.py" "<handoff-path>"' in line)
    command = command.replace("<handoff-path>", "saved handoff.md")
    response = subprocess.check_output(["/bin/sh", "-c", command], env={**os.environ, "PATH": ""})
    request = json.loads(response)
    assert request["status"] == "requested"
    text = request["instruction"].split("exactly: ")[-1]
update = {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": text}}
print(json.dumps({"type": "sessionUpdate", "data": {"sessionId": sid, "update": update}}))
print(json.dumps({"type": "metadata", "data": {"sessionId": sid, "meteringUsage": [{"unit": "credit", "value": 0.25}]}}))
print(json.dumps({"type": "runFinished", "data": {"sessionId": sid, "status": "success", "finalText": text}}))
""",
        version="kiro-cli 3.13.0",
    )
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("PATH", str(tmp_path / "bin") + os.pathsep + os.environ["PATH"])
    monkeypatch.setenv("SPECULAR_PHASE", phase)
    root = tmp_path / "Specular tools"
    root.symlink_to(REPO_ROOT, target_is_directory=True)
    monkeypatch.setenv("SPECULAR_ROOT", str(root))
    monkeypatch.setenv("SPECULAR_WORK_DIR", str(tmp_path))
    (tmp_path / "saved handoff.md").write_text("Next: validate the model.")
    args = ["--prompt=Start", f"--log={tmp_path / 'agent.log'}", f"--resume-state={tmp_path / 'resume.json'}"]
    expected = CONFIRMATION_YIELD_RC if phase == "main" else 0
    assert context_runner.run(ADAPTER_SH, args) == expected
    assert (tmp_path / "agent.log").read_text().strip() == "DONE"
    usage = json.loads((tmp_path / "agent.usage.json").read_text())
    assert usage["session_id"] == "sess_original"
    assert usage["credits"] == 0.5 and usage["usage_complete"] is False
    assert usage["usage"]["total_tokens"] is None and usage["total_cost_usd"] is None


def test_resume_into_a_different_session_fails(tmp_path: Path) -> None:
    bin_dir, capture = tmp_path / "bin", tmp_path / "capture.json"
    _recording_cli(bin_dir, capture, session="sess_other")
    state = tmp_path / "resume.json"
    state.write_text(
        json.dumps(
            {
                "version": 1,
                "adapter": "kiro-cli",
                "session_id": SESSION,
                "cwd": os.path.realpath(tmp_path),
                "model": "",
                "effort": "",
            }
        )
    )
    result = _run(
        ["--prompt=continue", f"--log={tmp_path / 'p.log'}", f"--resume-state={state}"],
        _env(tmp_path, bin_dir),
        tmp_path,
    )
    assert result.returncode == 79
    assert "changed session ID" in result.stderr
    assert json.loads(state.read_text())["session_id"] == SESSION


@pytest.mark.parametrize(
    ("field", "value"),
    [("adapter", "agy"), ("model", "claude-opus-5.5"), ("effort", "low"), ("cwd", "/elsewhere")],
)
def test_mismatched_resume_state_is_rejected_before_launch(tmp_path: Path, field: str, value: str) -> None:
    bin_dir, capture = tmp_path / "bin", tmp_path / "capture.json"
    _recording_cli(bin_dir, capture)
    state = tmp_path / "resume.json"
    payload = {
        "version": 1,
        "adapter": "kiro-cli",
        "session_id": SESSION,
        "cwd": os.path.realpath(tmp_path),
        "model": "claude-sonnet-5.5",
        "effort": "high",
    }
    payload[field] = value
    state.write_text(json.dumps(payload))
    env = _env(tmp_path, bin_dir, KIRO_MODEL="claude-sonnet-5.5", KIRO_EFFORT="high")
    result = _run(["--prompt=x", f"--log={tmp_path / 'p.log'}", f"--resume-state={state}"], env, tmp_path)
    assert result.returncode == 1
    assert result.stderr.startswith("kiro-cli adapter:")
    assert not capture.exists()  # Kiro was never started


def test_model_and_effort_options_override_the_environment(tmp_path: Path) -> None:
    bin_dir, capture = tmp_path / "bin", tmp_path / "capture.json"
    _recording_cli(bin_dir, capture)
    env = _env(tmp_path, bin_dir, KIRO_MODEL="env-model", KIRO_EFFORT="env-effort")
    log = tmp_path / "p.log"

    result = _run(["--prompt=x", "--model=cli-model", "--effort=low", f"--log={log}"], env, tmp_path)
    assert result.returncode == 0, result.stderr
    argv = json.loads(capture.read_text())["argv"]
    assert argv[argv.index("--model") + 1] == "cli-model" and argv[argv.index("--effort") + 1] == "low"

    # An explicit empty value clears the environment fallback.
    result = _run(["--prompt=x", "--model=", "--effort=", f"--log={log}"], env, tmp_path)
    assert result.returncode == 0, result.stderr
    argv = json.loads(capture.read_text())["argv"]
    assert "--model" not in argv and "--effort" not in argv


def test_prompt_file_is_read_from_its_path(tmp_path: Path) -> None:
    bin_dir, capture = tmp_path / "bin", tmp_path / "capture.json"
    _recording_cli(bin_dir, capture)
    prompt = tmp_path / "prompt.md"
    prompt.write_text("from a file\n", encoding="utf-8")
    result = _run([f"--prompt-file={prompt}", f"--log={tmp_path / 'p.log'}"], _env(tmp_path, bin_dir), tmp_path)
    assert result.returncode == 0, result.stderr
    assert json.loads(capture.read_text())["stdin"] == "from a file\n"


def test_options_help_and_errors(tmp_path: Path) -> None:
    env = _env(tmp_path, tmp_path / "bin")
    shown = _run(["--help"], env, tmp_path)
    assert (
        shown.returncode == 0 and "Adapter: kiro-cli" in shown.stdout and "kiro-cli chat --list-models" in shown.stdout
    )
    for argv, message in (
        (["--prompt=x"], "--log is required"),
        ([f"--log={tmp_path / 'l'}"], "one of --prompt or --prompt-file is required"),
        (["--prompt=x", "--prompt-file=y", f"--log={tmp_path / 'l'}"], "mutually exclusive"),
        (["--prompt=x", f"--log={tmp_path / 'l'}", "--bogus"], "unknown option: --bogus"),
        (["--prompt-file=/nonexistent", f"--log={tmp_path / 'l'}"], "prompt file not found"),
    ):
        result = _run(argv, env, tmp_path)
        assert result.returncode == 1 and result.stderr.startswith("kiro-cli adapter:"), (argv, result.stderr)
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
        [sys.executable, str(REPO_ROOT / "src/specular/adapters/kiro_cli.py"), "--prompt=x", f"--log={log}"],
        env=env,
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 127
    assert "failed to launch kiro-cli" in log.read_text()
    usage = json.loads(log.with_suffix(".usage.json").read_text())
    assert usage["agent"] == "kiro-cli" and usage["usage"] == {}


def test_older_cli_version_warns(tmp_path: Path) -> None:
    bin_dir = tmp_path / "bin"
    _fake_cli(
        bin_dir,
        'sys.stdin.read(); print(json.dumps({"type": "runFinished", "data": {"status": "success", "finalText": "ok"}}))',
        version="kiro-cli 3.5.0",
    )
    result = _run(["--prompt=x", f"--log={tmp_path / 'p.log'}"], _env(tmp_path, bin_dir), tmp_path)
    assert result.returncode == 0
    assert "older than the oldest tested version 3.7.1" in result.stderr


def test_api_key_is_never_written_to_logs(tmp_path: Path) -> None:
    bin_dir, capture = tmp_path / "bin", tmp_path / "capture.json"
    _recording_cli(bin_dir, capture)
    secret = "ksk_" + "s3cr3t" * 6
    log = tmp_path / "p.log"
    env = _env(tmp_path, bin_dir, KIRO_API_KEY=secret, SPECULAR_ACTIVITY_LOG=str(tmp_path / "p.activity.jsonl"))
    assert _run(["--prompt=x", f"--log={log}"], env, tmp_path).returncode == 0
    assert json.loads(capture.read_text())["env"]["KIRO_API_KEY"] == secret  # passed to Kiro via env only
    assert secret not in " ".join(json.loads(capture.read_text())["argv"])
    for path in (log, log.with_suffix(".usage.json"), tmp_path / "p.activity.jsonl"):
        assert secret not in path.read_text()


# ── Failure classification ──────────────────────────────────────────────────


def _failing_cli(bin_dir: Path, events: list[bytes], output: list[str], exit_code: int = 1) -> None:
    _fake_cli(
        bin_dir,
        "sys.stdin.read()\n"
        f"for event in {[event.decode() for event in events]!r}:\n    print(event, end='', flush=True)\n"
        f"for line in {output!r}:\n    print(line, file=sys.stderr, flush=True)\n"
        f"raise SystemExit({exit_code})",
    )


@pytest.mark.parametrize(
    ("events", "expected_rc"),
    [
        ([_run_error("Not logged in")], 1),
        ([_run_error("Slow down", errorType="ThrottlingException", retryErrorType="THROTTLING")], RATE_LIMIT_RC),
        (
            [_run_error("Try later", errorType="ServiceUnavailable", retryErrorType="SERVER_ERROR")],
            TRANSIENT_FAILURE_RC,
        ),
        ([_run_error("Blocked", errorType="ContentPolicyViolation")], 1),
    ],
)
def test_failed_runs_are_classified(tmp_path: Path, events: list[bytes], expected_rc: int) -> None:
    bin_dir = tmp_path / "bin"
    _failing_cli(bin_dir, events, [])
    log = tmp_path / "p.log"
    result = _run(["--prompt=x", f"--log={log}"], _env(tmp_path, bin_dir), tmp_path)
    assert result.returncode == expected_rc, result.stderr
    assert json.loads(log.with_suffix(".usage.json").read_text())["agent"] == "kiro-cli"


def test_policy_block_uses_the_policy_exit_code(tmp_path: Path) -> None:
    bin_dir = tmp_path / "bin"
    _failing_cli(bin_dir, [_run_error("Request blocked", errorType="content_policy_violation")], [])
    result = _run(["--prompt=x", f"--log={tmp_path / 'p.log'}"], _env(tmp_path, bin_dir), tmp_path)
    assert result.returncode == POLICY_BLOCKED_RC, result.stderr


def test_failure_reason_reaches_stderr(tmp_path: Path) -> None:
    bin_dir = tmp_path / "bin"
    _failing_cli(bin_dir, [_run_error("The model 'nope' is not available.")], [])
    result = _run(["--prompt=x", f"--log={tmp_path / 'p.log'}"], _env(tmp_path, bin_dir), tmp_path)
    assert result.returncode == 1
    assert "kiro-cli adapter: CLI exited with status 1: The model 'nope' is not available." in result.stderr


def test_success_exit_with_a_failed_run_record_still_fails(tmp_path: Path) -> None:
    bin_dir = tmp_path / "bin"
    _failing_cli(bin_dir, [_run_error("Something broke")], [], exit_code=0)
    result = _run(["--prompt=x", f"--log={tmp_path / 'p.log'}"], _env(tmp_path, bin_dir), tmp_path)
    assert result.returncode == 1
    assert "Something broke" in result.stderr
