"""Every adapter saves the agent's final answer apart from its activity log.

The log lists each tool call and the notes between them. Reports publish the
agent's answer, so an adapter must save the text written after the last tool
call to ``<log stem>.last-message.txt`` whenever a turn succeeds.
"""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path
from typing import Any

import pytest

from specular.adapters.utils.event_stream import stream_events
from specular.adapters.utils.final_answer import last_message_path, read_answer, save_answer

from .harness import REPO_ROOT

ADAPTERS = REPO_ROOT / "scripts/launch/adapters"
FIXTURES = Path(__file__).parents[1] / "fixtures"
REPORT = "### Impact\nA lease is granted twice.\n\nVERDICT: MASKED"
STREAMING = ["claude-code", "copilot-json", "cursor-cli", "kiro-cli", "opencode", "pi", "agy"]


def _run(tmp_path: Path, adapter: str, records: list[Any]) -> tuple[str, str | None]:
    """Stream the records; return the log and the saved answer. A ``str`` is a non-JSON line."""
    log = tmp_path / "turn.log"
    lines = [(r if isinstance(r, str) else json.dumps(r)).encode() + b"\n" for r in records]
    status = stream_events(adapter, tmp_path / "turn.activity.jsonl", log, lines)
    assert status.log_ok
    saved = last_message_path(log)
    return log.read_text(encoding="utf-8"), saved.read_text(encoding="utf-8") if saved.exists() else None


def _claude(kind: str, text: str = "") -> list[dict[str, Any]]:
    if kind == "end":
        return [{"type": "result", "subtype": "success", "is_error": False, "result": text}]
    block = {"type": "text", "text": text} if kind == "text" else {"type": "tool_use", "name": "Bash", "input": _LS}
    return [{"type": "assistant", "message": {"content": [block]}}]


def _copilot(kind: str, text: str = "") -> list[dict[str, Any]]:
    if kind == "end":
        return [{"type": "result", "sessionId": "s", "exitCode": 0}]
    if kind == "text":
        return [{"type": "assistant.message", "data": {"content": text}}]
    return [{"type": "tool.execution_start", "data": {"toolName": "bash", "arguments": _LS}}]


def _cursor(kind: str, text: str = "") -> list[dict[str, Any]]:
    if kind == "end":
        return [{"type": "result", "subtype": "success", "is_error": False, "result": text}]
    if kind == "text":
        half = len(text) // 2
        message = [{"message": {"content": [{"type": "text", "text": part}]}} for part in (text[:half], text[half:])]
        whole = {"type": "assistant", "message": {"content": [{"type": "text", "text": text}]}}
        return [*({"type": "assistant", "timestamp_ms": 1, **delta} for delta in message), whole]
    return [{"type": "tool_call", "subtype": "started", "tool_call": {"shellToolCall": {"args": _LS}}}]


def _kiro(kind: str, text: str = "") -> list[dict[str, Any]]:
    def update(body: dict[str, Any]) -> dict[str, Any]:
        return {"type": "sessionUpdate", "data": {"sessionId": "s", "update": body}}

    if kind == "end":
        return [{"type": "runFinished", "data": {"sessionId": "s", "status": "success", "finalText": text}}]
    if kind == "text":
        half = len(text) // 2
        return [
            update({"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": part}})
            for part in (text[:half], text[half:])
        ]
    return [update({"sessionUpdate": "tool_call", "kind": "execute", "title": "Run", "rawInput": _LS})]


def _opencode(kind: str, text: str = "") -> list[dict[str, Any]]:
    if kind == "end":
        return [{"type": "step_finish", "part": {"type": "step-finish", "reason": "stop"}}]
    if kind == "text":
        return [{"type": "text", "part": {"type": "text", "text": text}}]
    state = {"status": "completed", "input": _LS}
    return [{"type": "tool_use", "part": {"type": "tool", "tool": "bash", "state": state}}]


def _pi(kind: str, text: str = "") -> list[dict[str, Any]]:
    if kind == "end":
        return [{"type": "agent_end"}]
    if kind == "text":
        half = len(text) // 2
        message = {"role": "assistant", "content": [{"type": "text", "text": text}], "stopReason": "stop"}
        return [
            *(
                {"type": "message_update", "assistantMessageEvent": {"type": "text_delta", "delta": part}}
                for part in (text[:half], text[half:])
            ),
            {"type": "message_end", "message": message},
        ]
    return [{"type": "tool_execution_start", "toolName": "bash", "args": _LS}]


def _agy(kind: str, text: str = "") -> list[dict[str, Any]]:
    def step(**body: Any) -> dict[str, Any]:
        return {"event": "step_update", "step_update": {"conversation_id": "c", **body}}

    if kind == "end":
        return [{"event": "result", "result": {"conversation_id": "c", "status": "SUCCESS", "response": text}}]
    if kind == "text":
        half = len(text) // 2
        return [
            step(step_type="agent_response", state="ACTIVE", text_delta=text[:half]),
            step(step_type="agent_response", state="DONE", text_delta=text[half:]),
        ]
    return [step(step_type="tool", state="ACTIVE", tool_name="run_command", tool_info={"parameters": {}})]


_LS = {"command": "ls"}
_BUILD = {
    "claude-code": _claude,
    "copilot-json": _copilot,
    "cursor-cli": _cursor,
    "kiro-cli": _kiro,
    "opencode": _opencode,
    "pi": _pi,
    "agy": _agy,
}


@pytest.mark.parametrize("adapter", STREAMING)
def test_answer_leaves_out_tool_calls_and_earlier_notes(tmp_path: Path, adapter: str) -> None:
    make = _BUILD[adapter]
    records = [*make("text", "Let me look."), *make("tool"), *make("text", REPORT), *make("end", REPORT)]
    log, answer = _run(tmp_path, adapter, records)
    assert answer == REPORT + "\n"
    # The log keeps everything, for debugging.
    tool_line = "using run_command" if adapter == "agy" else "running ls"
    assert log.rstrip("\n") == f"Let me look.\n{tool_line}\n{REPORT}"


@pytest.mark.parametrize("adapter", STREAMING)
def test_turn_that_ends_on_a_tool_call_saves_no_answer(tmp_path: Path, adapter: str) -> None:
    make = _BUILD[adapter]
    end = make("end")
    if adapter == "pi":  # Pi succeeds only on a final message, here an empty one.
        end = [{"type": "message_end", "message": {"role": "assistant", "content": [], "stopReason": "stop"}}, *end]
    log, answer = _run(tmp_path, adapter, [*make("text", REPORT), *make("tool"), *end])
    assert answer is None
    assert "VERDICT: MASKED" in log


@pytest.mark.parametrize("adapter", STREAMING)
def test_unfinished_stream_removes_the_previous_answer(tmp_path: Path, adapter: str) -> None:
    last_message_path(tmp_path / "turn.log").write_text("old answer\n")
    make = _BUILD[adapter]
    # A complete Pi message can itself end the run, so cut Pi's before its last record.
    records = make("text", REPORT)[: -1 if adapter == "pi" else None]
    assert _run(tmp_path, adapter, records)[1] is None


@pytest.mark.parametrize("adapter", STREAMING)
def test_cli_output_after_the_answer_is_not_part_of_it(tmp_path: Path, adapter: str) -> None:
    make = _BUILD[adapter]
    warning = "error: could not check for updates"
    log, answer = _run(tmp_path, adapter, [*make("text", REPORT), warning, *make("end", REPORT), warning])
    assert answer == REPORT + "\n"
    assert warning in log


def test_codex_answer_belongs_to_the_codex_cli(tmp_path: Path) -> None:
    last_message_path(tmp_path / "turn.log").write_text("written by codex exec\n")
    message = {"type": "item.completed", "item": {"type": "agent_message", "text": "streamed"}}
    _, answer = _run(tmp_path, "codex", [message, {"type": "turn.completed"}])
    assert answer == "written by codex exec\n"


def test_answer_replaces_a_link_made_by_the_agent(tmp_path: Path) -> None:
    target = tmp_path / "elsewhere.txt"
    target.write_text("untouched\n")
    saved = last_message_path(tmp_path / "turn.log")

    def lines() -> Any:
        for record in _claude("text", REPORT):
            yield json.dumps(record).encode() + b"\n"
        saved.symlink_to(target)
        for record in _claude("end", REPORT):
            yield json.dumps(record).encode() + b"\n"

    stream_events("claude-code", tmp_path / "a.jsonl", tmp_path / "turn.log", lines())
    assert target.read_text() == "untouched\n"
    assert not saved.is_symlink()
    assert saved.read_text() == REPORT + "\n"


def test_unwritable_answer_fails_the_turn(tmp_path: Path) -> None:
    last_message_path(tmp_path / "turn.log").mkdir()
    lines = [json.dumps(r).encode() + b"\n" for r in _claude("end", REPORT)]
    status = stream_events("claude-code", tmp_path / "a.jsonl", tmp_path / "turn.log", lines)
    assert not status.log_ok


# ── Every adapter script ────────────────────────────────────────────────────

# How each adapter starts its CLI: the command it runs, and what a fake one prints.
_CLI = {
    "agy": ("agy", "agy"),
    "claude-code": ("claude", "claude-code"),
    "codex": ("codex", None),
    "copilot-cli": ("copilot", "copilot-json"),
    "cursor-cli": ("cursor-agent", "cursor-cli"),
    "kiro-cli": ("kiro-cli", "kiro-cli"),
    "opencode": ("opencode", "opencode"),
    "pi": ("pi", "pi"),
}

_FAKE_CLI = """#!/bin/sh
case "$*" in
  --help) echo "$FAKE_HELP"; exit 0 ;;
  --version) echo 1.14.48; exit 0 ;;
  "features list") echo "code_mode under development false"; exit 0 ;;
esac
previous=
for arg do
  [ "$previous" = --output-last-message ] && cp "$FAKE_DIR/answer" "$arg"
  previous=$arg
done
cat "$FAKE_DIR/output"
"""


@pytest.mark.parametrize("activity", [True, False], ids=["live-progress", "no-progress"])
@pytest.mark.parametrize("adapter", sorted(path.stem for path in ADAPTERS.glob("*.sh")))
def test_adapter_saves_the_final_answer(tmp_path: Path, adapter: str, activity: bool) -> None:
    assert adapter in _CLI, f"describe {adapter} here, so that this test proves it saves its final answer"
    command, stream = _CLI[adapter]
    if stream is None:
        output = "transcript\n"
    elif activity or stream not in ("claude-code", "copilot-json"):
        make = _BUILD[stream]
        records = [*make("text", "Let me look."), *make("tool"), *make("text", REPORT), *make("end", REPORT)]
        output = "".join(json.dumps(record) + "\n" for record in records)
    else:  # Without live progress these two print only the answer.
        output = json.dumps(_claude("end", REPORT)[0]) if stream == "claude-code" else REPORT + "\n"
    (tmp_path / "output").write_text(output)
    (tmp_path / "answer").write_text(REPORT + "\n")
    (tmp_path / "bin").mkdir()
    fake = tmp_path / "bin" / command
    fake.write_text(_FAKE_CLI)
    fake.chmod(0o755)
    (tmp_path / "prompt.md").write_text("the prompt\n")
    env = {
        "HOME": str(tmp_path),
        "PATH": f"{fake.parent}{os.pathsep}/usr/bin{os.pathsep}/bin",
        "FAKE_DIR": str(tmp_path),
        "FAKE_HELP": "--autopilot --output-format --stream",
    }
    if activity:
        env["SPECULAR_ACTIVITY_LOG"] = str(tmp_path / "turn.activity.jsonl")
    log = tmp_path / "turn.log"
    result = subprocess.run(
        [str(ADAPTERS / f"{adapter}.sh"), f"--prompt-file={tmp_path / 'prompt.md'}", f"--log={log}", "--max-turns=5"],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr
    assert read_answer(log) == REPORT + "\n"


def test_plain_copilot_answer_is_all_of_its_output(tmp_path: Path) -> None:
    log = tmp_path / "turn.log"
    status = stream_events("copilot", tmp_path / "a.jsonl", log, [b"running ls\n", b"VERDICT: MASKED\n"])
    # Nothing in this output marks the answer; the adapter script copies the log.
    assert status.log_ok
    assert read_answer(log) == ""


def test_no_saved_answer_reads_as_empty_and_never_as_the_log(tmp_path: Path) -> None:
    log = tmp_path / "turn.log"
    log.write_text("running ls\nVERDICT: MASKED\n")
    assert read_answer(log) == ""
    save_answer(log, "answer")
    assert read_answer(log) == "answer\n"
    save_answer(log, " \n")
    assert not last_message_path(log).exists()
    assert last_message_path(tmp_path / "turn.output") == tmp_path / "turn.output.last-message.txt"


# ── Agent-specific endings ──────────────────────────────────────────────────


def _recorded(tmp_path: Path, name: str) -> tuple[str, str | None]:
    adapter = name.split("/")[0]
    return _run(tmp_path, adapter, (FIXTURES / name).read_text(encoding="utf-8").splitlines())


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("cursor-cli/tools-success.jsonl", "DONE\n"),
        ("cursor-cli/resume.jsonl", "b.txt\n"),
        (
            "cursor-cli/shell-rejected.jsonl",
            "**Result:**\n- `echo noforce-ok`: rejected twice, not run.\n- `c.txt`: wrote `CEE`.\n",
        ),
        ("cursor-cli/builtin-tools.jsonl", "All ten steps succeeded.\n"),
        ("kiro-cli/tools.jsonl", "FIN\n"),
        ("kiro-cli/resume.jsonl", "DONE\n"),
        ("kiro-cli/run-error.jsonl", None),
    ],
)
def test_recorded_answers(tmp_path: Path, name: str, expected: str | None) -> None:
    assert _recorded(tmp_path, name)[1] == expected


def test_cursor_keeps_the_verdict_written_before_a_background_command_ended(tmp_path: Path) -> None:
    _, answer = _recorded(tmp_path, "cursor-cli/background-task-partial.jsonl")
    assert answer == (
        "The command is running in the background.\nVERDICT: OK\n\n"
        "The background command finished successfully and wrote `bg-done` to `bg.txt`.\n"
    )


def test_claude_keeps_every_finished_turn_and_no_subagent_text(tmp_path: Path) -> None:
    subagent = {**_claude("text", "sub-agent chatter")[0], "parent_tool_use_id": "t"}
    records = [
        *_claude("tool"),
        subagent,
        *_claude("text", REPORT),
        *_claude("end", REPORT),
        *_claude("tool"),
        *_claude("text", "The background test also passed."),
        *_claude("end", "The background test also passed."),
    ]
    log, answer = _run(tmp_path, "claude-code", records)
    assert answer == f"{REPORT}\n\nThe background test also passed.\n"
    assert "sub-agent chatter" in log


def test_copilot_subagent_events_neither_enter_nor_reset_the_answer(tmp_path: Path) -> None:
    def subagent(record: dict[str, Any]) -> dict[str, Any]:
        return {**record, "agentId": "helper"}

    records = [
        *_copilot("tool"),
        *map(subagent, _copilot("text", "Same words.")),
        *_copilot("text", "Same words."),
        *map(subagent, _copilot("tool")),
        *map(subagent, _copilot("text", "sub-agent chatter")),
        *_copilot("text", REPORT),
        *_copilot("end"),
    ]
    log, answer = _run(tmp_path, "copilot-json", records)
    assert answer == f"Same words.\n\n{REPORT}\n"
    assert "sub-agent chatter" in log


def test_copilot_task_complete_does_not_hide_the_report(tmp_path: Path) -> None:
    records = [
        *_copilot("tool"),
        *_copilot("text", REPORT),
        {"type": "tool.execution_start", "data": {"toolName": "task_complete", "arguments": {"summary": "Done"}}},
        {"type": "session.task_complete", "data": {"success": True, "summary": "Done"}},
        *_copilot("end"),
    ]
    assert _run(tmp_path, "copilot-json", records)[1] == f"{REPORT}\n\nDone\n"


def _failed_tool(adapter: str) -> tuple[dict[str, Any], dict[str, Any]]:
    """The records an adapter's CLI prints when a tool call starts and when it fails."""
    if adapter == "agy":
        step = {"conversation_id": "c", "step_index": 2, "step_type": "tool", "tool_name": "run_command"}
        error = {"error": {"type": "ToolError", "message": "permission denied"}}
        return (
            {"event": "step_update", "step_update": {**step, "state": "ACTIVE"}},
            {"event": "step_update", "step_update": {**step, "state": "DONE", "tool_info": error}},
        )
    if adapter == "cursor-cli":
        call = {"type": "tool_call", "call_id": "2"}
        result = {"args": _LS, "result": {"error": {"message": "permission denied"}}}
        return (
            {**call, "subtype": "started", "tool_call": {"shellToolCall": {"args": _LS}}},
            {**call, "subtype": "completed", "tool_call": {"shellToolCall": result}},
        )
    call = {"toolCallId": "2", "title": "Run"}
    content = [{"type": "content", "content": {"type": "text", "text": "permission denied"}}]
    start = {**call, "sessionUpdate": "tool_call", "rawInput": _LS}
    end = {**call, "sessionUpdate": "tool_call_update", "status": "failed", "content": content}
    return (
        {"type": "sessionUpdate", "data": {"sessionId": "s", "update": start}},
        {"type": "sessionUpdate", "data": {"sessionId": "s", "update": end}},
    )


@pytest.mark.parametrize("adapter", ["agy", "cursor-cli", "kiro-cli"])
def test_a_tool_call_reported_only_when_it_failed_still_ends_a_note(tmp_path: Path, adapter: str) -> None:
    make = _BUILD[adapter]
    _, failed = _failed_tool(adapter)
    records = [*make("text", "Checking /home/me/iceberg."), failed, *make("text", REPORT), *make("end", REPORT)]
    log, answer = _run(tmp_path, adapter, records)
    assert answer == REPORT + "\n"
    assert "Checking /home/me/iceberg." in log
    assert "permission denied" in log


@pytest.mark.parametrize("adapter", ["agy", "cursor-cli", "kiro-cli"])
def test_a_background_call_that_ends_after_the_answer_does_not_remove_it(tmp_path: Path, adapter: str) -> None:
    make = _BUILD[adapter]
    started, failed = _failed_tool(adapter)
    assert _run(tmp_path, adapter, [started, *make("text", REPORT), failed, *make("end", REPORT)])[1] == REPORT + "\n"


def test_agy_tool_call_reported_only_when_it_finished_still_ends_a_note(tmp_path: Path) -> None:
    update = {"conversation_id": "c", "step_index": 2, "step_type": "tool", "tool_name": "run_command", "state": "DONE"}
    done = {"event": "step_update", "step_update": {**update, "tool_info": {"output": "hi"}}}
    records = [*_agy("text", "Checking /home/me/iceberg."), done, *_agy("text", REPORT), *_agy("end", REPORT)]
    assert _run(tmp_path, "agy", records)[1] == REPORT + "\n"


def _failed_attempt(adapter: str, how: str) -> list[dict[str, Any]]:
    """What the CLI printed in a real run when the provider broke off mid-answer and it retried."""
    if adapter == "opencode":
        text = {"type": "text", "part": {"type": "text", "text": "VERDICT: CONFIRMED"}}
        notice = {"retry": {"type": "retry", "attempt": 2, "error": {"message": "overloaded"}}}
        notice["error"] = {"type": "error", "error": {"name": "APIError", "data": {"message": "overloaded"}}}
        start = [] if how == "error" else [{"type": "step_start", "part": {"type": "step-start"}}]
        return [text, *([notice[how]] if how in notice else []), *start]
    message = {"role": "assistant", "content": [{"type": "text", "text": "VERDICT: CONFIRMED"}], "stopReason": how}
    delta = {"type": "text_delta", "delta": "VERDICT: CONFIRMED"}
    return [
        {"type": "message_update", "assistantMessageEvent": delta},
        {"type": "message_end", "message": {**message, "errorMessage": "overloaded"}},
        {"type": "agent_end", "willRetry": True},
        {"type": "auto_retry_start", "attempt": 1, "errorMessage": "overloaded"},
    ]


@pytest.mark.parametrize(
    ("adapter", "how"),
    [
        ("opencode", "retry"),
        ("opencode", "no notice"),
        ("opencode", "error"),
        ("pi", "error"),
        ("pi", "aborted"),
        ("pi", "length"),
    ],
)
def test_a_failed_attempt_is_not_part_of_the_answer(tmp_path: Path, adapter: str, how: str) -> None:
    make = _BUILD[adapter]
    records = [*make("tool"), *_failed_attempt(adapter, how), *make("text", "It is masked."), *make("end")]
    log, answer = _run(tmp_path, adapter, records)
    assert answer == "It is masked.\n"
    assert "VERDICT: CONFIRMED" in log


@pytest.mark.parametrize("adapter", ["opencode", "pi"])
def test_a_failed_attempt_leaves_the_message_before_it(tmp_path: Path, adapter: str) -> None:
    make = _BUILD[adapter]
    how = "retry" if adapter == "opencode" else "error"
    records = [
        *make("text", REPORT),
        *make("end"),
        *_failed_attempt(adapter, how),
        *make("text", "The background test also passed."),
        *make("end"),
    ]
    assert _run(tmp_path, adapter, records)[1] == f"{REPORT}\n\nThe background test also passed.\n"


def test_pi_empty_fragment_does_not_hide_the_answer(tmp_path: Path) -> None:
    empty = {"type": "message_update", "assistantMessageEvent": {"type": "text_delta", "delta": ""}}
    log, answer = _run(tmp_path, "pi", [empty, _pi("text", REPORT)[-1], *_pi("end")])
    assert answer == REPORT + "\n"
    assert log == REPORT + "\n"
