"""Adapter: claude-code (Python port of claude-code.sh).

Unified interface for invoking the Claude Code CLI. The command-construction
contract (argv assembly, config-dir from the alias, exit codes incl. the
rate-limit 75, the num_turns session fixup) is pinned by
tests/unit/adapters/test_claude_code.py.

Options:
  --prompt=...          Task prompt (mutually exclusive with --prompt-file)
  --prompt-file=FILE    Read prompt from file (mutually exclusive with --prompt)
  --max-turns=N         (DEPRECATED, ignored — use --max-budget)
  --max-budget=N        Max dollar budget for API calls (optional)
  --claude-alias=NAME   Claude CLI alias/profile (default: claude). Selects
                        CLAUDE_CONFIG_DIR=$HOME/.<NAME>. Also via CLAUDE_ALIAS env.
  --effort=LEVEL        low|medium|high|xhigh|max (default: max; via CLAUDE_EFFORT)
  --model=NAME          Model alias/name (default: profile default; via CLAUDE_MODEL)
  --resume-state=FILE   Persist or resume the exact Claude session for this logical turn
  --system-prompt-file=FILE
                        Append FILE to Claude's system prompt (--append-system-prompt-file)
  --log=FILE            Log file path (required)
  --background          Run in background (accepted; caller handles backgrounding)
  --help                Show this help
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import shlex
import subprocess
import sys
import tempfile
from collections.abc import Callable
from pathlib import Path
from typing import IO, Any

if __package__:
    from .utils.claude_command import claude_command, runs_claude_code
    from .utils.claude_usage import invocation_usage, restored_totals, session_transcript
    from .utils.event_stream import stream_events
    from .utils.final_answer import save_answer
    from .utils.policy import (
        POLICY_BLOCKED_RC,
        final_diagnostic_has_policy_block,
        looks_claude_safeguard_block,
        looks_policy_blocked,
        refusal_policy_block,
    )
    from .utils.resume import (
        SESSION_CHANGED_RC,
        ResumeStateError,
        SessionChangedError,
        capture_session_id,
        read_session_id,
    )
    from .utils.run_lock import inherited_run_lock_fds
    from .utils.sandbox import wrap as _maybe_wrap_sandbox
    from .utils.switches import on as switch_on
    from .utils.text import failure_reason
    from .utils.transient import (
        AUTH_REFRESH_FAILURE_RC,
        STALL_TIMEOUT_RC,
        TRANSIENT_FAILURE_RC,
        final_diagnostic_has_auth_refresh_failure,
        final_diagnostic_has_transient_failure,
        looks_auth_refresh_failure,
        looks_transient,
    )
else:
    from utils.claude_command import claude_command, runs_claude_code  # type: ignore[import-not-found, no-redef]
    from utils.claude_usage import (  # type: ignore[import-not-found, no-redef]
        invocation_usage,
        restored_totals,
        session_transcript,
    )
    from utils.event_stream import stream_events  # type: ignore[import-not-found, no-redef]
    from utils.final_answer import save_answer  # type: ignore[import-not-found, no-redef]
    from utils.policy import (  # type: ignore[import-not-found, no-redef]
        POLICY_BLOCKED_RC,
        final_diagnostic_has_policy_block,
        looks_claude_safeguard_block,
        looks_policy_blocked,
        refusal_policy_block,
    )
    from utils.resume import (  # type: ignore[import-not-found, no-redef]
        SESSION_CHANGED_RC,
        ResumeStateError,
        SessionChangedError,
        capture_session_id,
        read_session_id,
    )
    from utils.run_lock import inherited_run_lock_fds  # type: ignore[import-not-found, no-redef]
    from utils.sandbox import wrap as _maybe_wrap_sandbox  # type: ignore[import-not-found, no-redef]
    from utils.switches import on as switch_on  # type: ignore[import-not-found, no-redef]
    from utils.text import failure_reason  # type: ignore[import-not-found, no-redef]
    from utils.transient import (  # type: ignore[import-not-found, no-redef]
        AUTH_REFRESH_FAILURE_RC,
        STALL_TIMEOUT_RC,
        TRANSIENT_FAILURE_RC,
        final_diagnostic_has_auth_refresh_failure,
        final_diagnostic_has_transient_failure,
        looks_auth_refresh_failure,
        looks_transient,
    )

HELP = __doc__

# Nested-session markers stripped before spawning claude, so the child CLI does
# not believe it is running inside another Claude Code session.
SESSION_ENV_VARS = ("CLAUDECODE", "CLAUDE_CODE_SSE_PORT", "CLAUDE_CODE_ENTRYPOINT")

_RATE_LIMIT_MARKERS = ("hit your limit", "hit your session limit")


def _derived_path(log_file: str, suffix: str) -> str:
    """Mirror bash `${LOG_FILE%.log}<suffix>`."""
    stem = log_file[:-4] if log_file.endswith(".log") else log_file
    return stem + suffix


def _parse_result(raw_text: str) -> dict[str, Any] | None:
    """Find the Claude result in single-result JSON or a stream-json capture."""
    try:
        d = json.loads(raw_text)
    except Exception:
        d = None
    if isinstance(d, dict):
        return d
    for line in reversed(raw_text.splitlines()):
        try:
            candidate = json.loads(line)
        except Exception:
            continue
        if isinstance(candidate, dict) and (candidate.get("type") == "result" or "result" in candidate):
            return candidate
    return None


def _result_records(raw_text: str, final: dict[str, Any]) -> list[dict[str, Any]]:
    """Every result record of the invocation, ending with *final*.

    A stream-json run writes one result per turn; usage stated per result must
    be summed over all of them. Anything else has only its final result."""
    records: list[dict[str, Any]] = []
    for line in raw_text.splitlines():
        if '"result"' not in line:
            continue
        try:
            candidate = json.loads(line)
        except Exception:
            continue
        if isinstance(candidate, dict) and candidate.get("type") == "result":
            records.append(candidate)
    return records if records and records[-1] == final else [final]


def _rate_limited(raw_text: str, streaming: bool) -> bool:
    """Did *claude* say it is rate limited?

    It announces that either as a plain-text banner (no JSON at all) or inside
    its final result record. A stream-json capture additionally holds every
    assistant message and CLI diagnostic, so scanning it whole would turn a log
    the agent merely *read* into a spurious EX_TEMPFAIL — and callers treat 75 as
    "stop everything and wait for the quota to reset". Keep the scan on claude's
    own verdict."""

    def error_result(record: object) -> bool:
        if not isinstance(record, dict):
            return False
        # Recent Claude CLI versions return a structurally successful `result`
        # envelope for API failures.  The payload is still unambiguous: HTTP
        # 429 plus terminal_reason=api_error.  Prefer that machine-readable
        # signal over wording, which changes between CLI releases.
        api_status = record.get("api_error_status")
        if api_status == 429 or api_status == "429":
            return True
        verdict = record.get("is_error")
        subtype = record.get("subtype")
        terminal_reason = record.get("terminal_reason")
        subtype_is_error = isinstance(subtype, str) and subtype.startswith("error")
        if verdict is not True and not subtype_is_error and terminal_reason != "api_error":
            return False
        result = record.get("result")
        return isinstance(result, str) and any(marker in result.casefold() for marker in _RATE_LIMIT_MARKERS)

    # Non-streaming output is one JSON result. A successful result can quote an
    # old rate-limit message in its report, so the phrase alone is not a verdict.
    try:
        record = json.loads(raw_text)
    except Exception:
        record = None
    if isinstance(record, dict):
        return error_result(record)
    if not streaming:
        # A CLI diagnostic may precede the otherwise valid final JSON record.
        # Prefer that structured verdict to scanning the entire capture: the
        # successful assistant response may legitimately quote an old limit.
        record = _parse_result(raw_text)
        if record is not None:
            return error_result(record)
        folded = raw_text.casefold()
        return any(marker in folded for marker in _RATE_LIMIT_MARKERS)

    for line in raw_text.splitlines():
        try:
            record = json.loads(line)
        except Exception:
            folded = line.casefold()
            # Claude's plain-text banner (as opposed to an assistant event).
            if any(marker in folded for marker in _RATE_LIMIT_MARKERS):
                return True
            continue
        if isinstance(record, dict) and record.get("type") == "result" and error_result(record):
            return True
    return False


def _failed_result(record: object) -> bool:
    """Whether a terminal result envelope declares that the invocation failed."""
    if not isinstance(record, dict):
        return False
    subtype = record.get("subtype")
    return (
        record.get("is_error") is True
        or (isinstance(subtype, str) and subtype.startswith("error"))
        or record.get("terminal_reason") == "api_error"
        or record.get("api_error_status") not in (None, "", 0, "0")
    )


def _result_policy_blocked(record: object) -> bool:
    """Whether Claude's terminal result is an unresolved provider policy block.

    Inspect the result only after the terminal envelope declares an error.
    Successful agents may legitimately quote a policy-block diagnostic while
    explaining or repairing an earlier run. A failed result that stopped on a
    safety refusal is a block regardless of its (release-specific) wording.
    """
    if not isinstance(record, dict) or not _failed_result(record):
        return False
    result = record.get("result")
    return (
        refusal_policy_block(record)
        or looks_policy_blocked(record)
        or looks_policy_blocked(result)
        or looks_claude_safeguard_block(result)
    )


def _result_transient_failure(record: object) -> bool:
    """Whether Claude's terminal result is a retryable provider failure.

    The failed-envelope gate is essential: a successful report may quote the
    same capacity or transport diagnostic while describing earlier work.
    """
    if not isinstance(record, dict) or not _failed_result(record):
        return False
    if record.get("api_error_status") in (500, 502, 503, 504, 529, "500", "502", "503", "504", "529"):
        return True
    # Claude Code's label for a request that never reached the API: DNS,
    # refused, unreachable, dropped or timed-out connections.
    if record.get("api_error") == "connection_failed":
        return True
    return looks_transient(record) or looks_transient(record.get("result"))


def _result_auth_refresh_failure(record: object) -> bool:
    """Whether the terminal result is a failed OAuth credential refresh.

    Only a failed envelope whose result text *is* the CLI's refresh diagnostic
    qualifies; a report that mentions such a failure never does.
    """
    return isinstance(record, dict) and _failed_result(record) and looks_auth_refresh_failure(record.get("result"))


def _failure_reason(
    result: dict[str, Any] | None, plain_tail: str, plain_lines: int, log_file: str, raw_json: str
) -> str:
    """One line on why a failed claude stopped, or "" when it gave no reason.

    The reason is the message of a failed result record, else the last line
    of the plain output claude printed after its final JSON (or instead of it).
    The phase log keeps a result's `result` text but not its `errors`, so a
    shortened `errors` message names the raw result file instead.
    """
    if result is not None and _failed_result(result):
        if str(result.get("result") or "").strip():
            return failure_reason(str(result["result"]), 1, Path(log_file))
        errors = result.get("errors")
        message = "; ".join(map(str, errors)) if isinstance(errors, list) else ""
        if message.strip():
            return failure_reason(message, 1, Path(raw_json))
    return failure_reason(plain_tail, plain_lines, Path(log_file)) if plain_tail.strip() else ""


def _drain(stream: IO[bytes]) -> None:
    """Read a pipe to EOF and discard it, so the child never blocks writing."""
    with contextlib.suppress(OSError):
        while stream.read(1 << 16):
            pass


def _read_capture(path: str) -> str:
    """The captured claude output, or "" when it could not be written/read.

    errors="replace" is a deliberate deviation from the bash, which died on
    non-UTF-8 claude output (UnicodeDecodeError under set -e: non-zero exit,
    empty .log, no .usage.json — and a rate-limit hit lost its exit-75 retry
    signal). Degrade to U+FFFD + parse_failed on the normal exit-code path
    instead (adapters/test_claude_code.py::test_nonutf8_output_degrades_gracefully)."""
    with contextlib.suppress(OSError), open(path, errors="replace") as fh:
        return fh.read()
    return ""


def _extract_log(d: dict[str, Any] | None, raw_text: str, log_file: str) -> None:
    """Result text -> .log; on JSON-parse failure, fall back to the raw output."""
    with open(log_file, "w") as fh:
        if d is not None:
            print(d.get("result", ""), file=fh)
        else:
            print(raw_text, file=fh)


def _extract_usage(
    d: dict[str, Any] | None,
    usage_path: str,
    fallback_session_id: str = "",
    *,
    results: list[dict[str, Any]] | None = None,
    resumed: bool = False,
    restored: dict[str, object] | None = None,
) -> None:
    """Usage stats -> .usage.json, fixing num_turns from the session JSONL when a
    session_id is present. Any failure reports ``parse_failed`` and retains a
    known session ID so a resumable failed turn stays attributable.

    Cost and token fields describe this invocation only: a resumed session's
    running totals are reduced by what the CLI restored (see claude_usage)."""
    session_id = fallback_session_id
    if isinstance(d, dict):
        result_session_id = d.get("session_id")
        if isinstance(result_session_id, str) and result_session_id:
            session_id = result_session_id
    try:
        if d is None:
            raise ValueError("result JSON unparseable")
        invocation = invocation_usage(results or [d], resumed=resumed, restored=restored)
        usage = {
            "session_id": session_id,
            "total_cost_usd": invocation.pop("total_cost_usd"),
            "num_turns": d.get("num_turns", 0),
            "duration_ms": d.get("duration_ms", 0),
            "stop_reason": d.get("stop_reason", ""),
            "usage": invocation.pop("usage"),
            "model_usage": invocation.pop("model_usage"),
            **invocation,
        }
        if session_id:
            # Look up by session ID: sandboxed sessions are not under the cwd's entry.
            config_dir = os.environ.get("CLAUDE_CONFIG_DIR") or os.path.expanduser("~/.claude")
            jsonl_path = session_transcript(config_dir, session_id)
            if jsonl_path is not None:
                assistant_count = 0
                tool_count = 0
                with open(jsonl_path) as f:
                    for line in f:
                        # Session transcripts are dominated by huge tool-result
                        # lines; skip the full JSON parse for anything that can't
                        # be an assistant turn (cheap superset substring test).
                        if '"assistant"' not in line:
                            continue
                        try:
                            msg = json.loads(line)
                            if msg.get("type") == "assistant":
                                assistant_count += 1
                                content = msg.get("message", {}).get("content", [])
                                if isinstance(content, list):
                                    tool_count += sum(
                                        1 for c in content if isinstance(c, dict) and c.get("type") == "tool_use"
                                    )
                        except Exception:
                            pass
                usage["num_turns_reported"] = usage["num_turns"]
                usage["num_turns"] = assistant_count
                usage["num_tool_uses"] = tool_count
        with open(usage_path, "w") as uf:
            json.dump(usage, uf, indent=2)
            uf.write("\n")
    except Exception:
        with open(usage_path, "w") as uf:
            failure: dict[str, Any] = {"error": "parse_failed"}
            if session_id:
                failure["session_id"] = session_id
            json.dump(failure, uf)
            uf.write("\n")


def _die(msg: str) -> int:
    print(msg, file=sys.stderr)
    return 1


# Claude Code added CLAUDE_CODE_PROJECT_DIR_NAME in 2.1.234; older versions ignore it.
_PROJECT_DIR_NAME_VERSION = (2, 1, 234)


def _warn_if_project_dir_name_unsupported() -> None:
    if not runs_claude_code():
        return
    try:
        out = subprocess.run(["claude", "--version"], capture_output=True, text=True, timeout=15, check=False).stdout
    except (OSError, subprocess.TimeoutExpired):
        return  # a missing or hung CLI is reported by the real launch
    match = re.match(r"(\d+)\.(\d+)\.(\d+)", out.strip())
    if match and tuple(map(int, match.groups())) < _PROJECT_DIR_NAME_VERSION:
        print(
            f"claude-code adapter: Claude Code {match.group(0)} cannot save its session in the sandbox "
            "(needs 2.1.234 or later), so a resumed turn will fail; continuing",
            file=sys.stderr,
        )


def _sandbox_project_dir(config_dir: str, work_dir: str) -> tuple[str, str]:
    """The ``projects/`` entry a sandboxed session is saved in, one per work dir.

    Without it Claude cannot save the session and ``--resume`` fails. The
    launch dir's own entry stays read-only. Created first: srt skips missing paths.
    """
    base = os.path.realpath(work_dir or os.getcwd())
    # A pipeline's work dir is <target>/.specular-output, so keep the target in the name.
    # Claude ignores a name over 64 characters: 17 + 34 + 1 + 12.
    label = re.sub(r"[^A-Za-z0-9]+", "-", "/".join(Path(base).parts[-2:])).strip("-")[-34:]
    name = f"specular-sandbox-{label}-{hashlib.sha256(base.encode()).hexdigest()[:12]}"
    path = os.path.join(config_dir, "projects", name)
    os.makedirs(path, mode=0o700, exist_ok=True)
    return name, os.path.realpath(path)  # srt matches physical paths (~/.claude may be a symlink)


def _launch_memory_dir(config_dir: str, cwd: str) -> str:
    """The auto memory dir Claude uses in *cwd* without ``CLAUDE_CODE_PROJECT_DIR_NAME``.

    Claude names it after the git repository root (a linked worktree's main
    checkout) or, outside a repository, after *cwd*.
    """
    root = os.path.realpath(cwd)
    with contextlib.suppress(OSError, subprocess.TimeoutExpired):
        git = subprocess.run(
            ["git", "rev-parse", "--path-format=absolute", "--git-common-dir"],
            cwd=root,
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        common = git.stdout.strip()
        if git.returncode == 0 and os.path.basename(common) == ".git":
            root = os.path.dirname(common)
    return os.path.join(config_dir, "projects", re.sub(r"[^A-Za-z0-9]", "-", root), "memory")


def main(argv: list[str]) -> int:
    prompt = ""
    prompt_file = ""
    max_budget = ""
    resume_state = ""
    resume_state_set = False
    system_prompt_file = ""
    system_prompt_file_set = False
    log_file = ""
    _background = False  # accepted; caller does the backgrounding, as in bash
    # `or`: bash ${VAR:-default} treats an exported-but-empty var as unset — an
    # empty CLAUDE_EFFORT must still mean "max", not "skip the --effort flag".
    claude_alias = os.environ.get("CLAUDE_ALIAS") or "claude"
    effort = os.environ.get("CLAUDE_EFFORT") or "max"
    model = os.environ.get("CLAUDE_MODEL", "")

    for arg in argv:
        if arg.startswith("--prompt="):
            prompt = arg[len("--prompt=") :]
        elif arg.startswith("--prompt-file="):
            prompt_file = arg[len("--prompt-file=") :]
        elif arg.startswith("--max-turns="):
            pass  # deprecated, ignored
        elif arg.startswith("--max-budget="):
            max_budget = arg[len("--max-budget=") :]
        elif arg.startswith("--claude-alias="):
            claude_alias = arg[len("--claude-alias=") :]
        elif arg.startswith("--effort="):
            effort = arg[len("--effort=") :]
        elif arg.startswith("--model="):
            model = arg[len("--model=") :]
        elif arg.startswith("--resume-state="):
            resume_state = arg[len("--resume-state=") :]
            resume_state_set = True
        elif arg.startswith("--system-prompt-file="):
            system_prompt_file = arg[len("--system-prompt-file=") :]
            system_prompt_file_set = True
        elif arg.startswith("--log="):
            log_file = arg[len("--log=") :]
        elif arg == "--background":
            _background = True
        elif arg in ("--help", "-h"):
            print(HELP)
            return 0
        else:
            return _die(f"claude-code adapter: unknown option: {arg}")

    # Environment variables are wrapper fallbacks, not a second input channel
    # for the child process.  The resolved values are expressed through argv;
    # removing them here makes an explicit empty flag a real reset.
    os.environ.pop("CLAUDE_MODEL", None)
    os.environ.pop("CLAUDE_EFFORT", None)
    for name in ("SPECULAR_RESUME_STATE", "SPECULAR_RESUME_MODEL", "SPECULAR_RESUME_EFFORT"):
        os.environ.pop(name, None)

    # ── Validate arguments ──
    if prompt and prompt_file:
        return _die("claude-code adapter: --prompt and --prompt-file are mutually exclusive")
    if not prompt and not prompt_file:
        return _die("claude-code adapter: one of --prompt or --prompt-file is required")
    if not log_file:
        return _die("claude-code adapter: --log is required")
    if resume_state_set and not resume_state:
        return _die("claude-code adapter: --resume-state requires a path")
    if system_prompt_file_set and not system_prompt_file:
        return _die("claude-code adapter: --system-prompt-file requires a path")
    if system_prompt_file:
        if not os.path.isfile(system_prompt_file):
            return _die(f"claude-code adapter: system prompt file not found: {system_prompt_file}")
        system_prompt_file = os.path.abspath(system_prompt_file)

    # A resume state belongs to one exact logical turn.  Refuse mismatched or
    # malformed state rather than silently starting a fresh session and
    # repeating work that Claude may already have completed.
    resume_session_id = ""
    if resume_state:
        resume_state = os.path.abspath(resume_state)
        try:
            resume_session_id = (
                read_session_id(
                    resume_state,
                    adapter="claude-code",
                    cwd=os.getcwd(),
                    model=model,
                    effort=effort,
                )
                or ""
            )
        except (OSError, ResumeStateError) as e:
            return _die(f"claude-code adapter: invalid resume state: {e}")

    # ── Resolve prompt ──
    # Feed prompt via stdin (not -p) to keep the process cmdline clean, so
    # `pkill -f` can't collateral-kill on strings like "tlc2.TLC".
    tmp_prompt = None
    hidden_activity_log: str | None = None
    if prompt_file:
        if not os.path.isfile(prompt_file):
            return _die(f"claude-code adapter: prompt file not found: {prompt_file}")
        prompt_input = prompt_file
    else:
        fd, tmp_prompt = tempfile.mkstemp()
        with os.fdopen(fd, "w") as f:
            f.write(prompt + "\n")
        prompt_input = tmp_prompt

    try:
        # ── Environment setup ──
        for var in SESSION_ENV_VARS:
            os.environ.pop(var, None)
        # Alias determines the config dir authoritatively (do NOT inherit an
        # ambient CLAUDE_CONFIG_DIR, which would redirect quota-sensitive runs).
        os.environ["CLAUDE_CONFIG_DIR"] = os.environ.get("HOME", "") + "/." + (claude_alias or "claude")
        # Headless `claude -p` kills subagents that are still running in the
        # background when the main turn ends, so an agent that backgrounds its
        # subagents and ends its turn loses their work. Keep subagents and shell
        # commands in the foreground; parallel foreground subagents still run
        # concurrently. An explicit caller setting wins.
        os.environ.setdefault("CLAUDE_CODE_DISABLE_BACKGROUND_TASKS", "1")
        claude_settings: dict[str, Any] = {}
        if switch_on("SPECULAR_SANDBOX"):
            # The sandbox's own project dir (below) would also move auto memory;
            # keep reading the memory Claude uses without the sandbox (read-only).
            claude_settings["autoMemoryDirectory"] = _launch_memory_dir(os.environ["CLAUDE_CONFIG_DIR"], os.getcwd())
        # ── Stop gate (execution layer) ──
        # Generic gate interface: the phase launcher exports SPECULAR_PHASE +
        # SPECULAR_WORK_DIR (see src/specular/stop_gate.py). Parallel workers may
        # additionally narrow gate state/PID scanning with
        # SPECULAR_STOP_GATE_WORK_DIR while retaining the target workspace for the
        # outer sandbox. When the required context is present, register a Stop
        # hook so the agent cannot end its turn while background jobs it started
        # run unobserved, or without the phase deliverable.
        # Without them (interactive use, tests, other callers) nothing is
        # injected and the claude argv is unchanged.
        settings_args: list[str] = []
        work_dir = os.environ.get("SPECULAR_WORK_DIR", "")
        gate_work_dir = os.environ.get("SPECULAR_STOP_GATE_WORK_DIR", "") or work_dir
        if (
            work_dir
            and gate_work_dir
            and os.environ.get("SPECULAR_PHASE")
            and switch_on("SPECULAR_STOP_GATE")
            and os.path.isdir(work_dir)
            and os.path.isdir(gate_work_dir)
        ):
            try:
                gate = os.path.normpath(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "stop_gate.py"))
                state_dir = os.path.join(gate_work_dir, ".stop-gate")
                os.makedirs(state_dir, exist_ok=True)
                # Fresh fuse per agent run — via the gate's own CLI (like
                # codex.sh) so the state-file list has exactly one owner.
                subprocess.run([sys.executable, gate, "reset", gate_work_dir], check=False)
                command = shlex.join([sys.executable, "-I", gate, "claude"])
                hook = {"type": "command", "command": command, "timeout": 60}
                settings_path = os.path.join(state_dir, "claude-settings.json")
                with open(settings_path, "w") as sf:
                    json.dump({**claude_settings, "hooks": {"Stop": [{"hooks": [hook]}]}}, sf, indent=2)
                    sf.write("\n")
                settings_args = ["--settings", settings_path]
            except OSError as e:  # fail-open: a broken gate must never wedge the run
                settings_args = []
                print(
                    f"claude-code adapter: stop-gate setup failed ({e}); continuing without the gate", file=sys.stderr
                )
        if claude_settings and not settings_args:
            settings_args = ["--settings", json.dumps(claude_settings)]

        # ── Build command ──
        activity_log = os.environ.get("SPECULAR_ACTIVITY_LOG", "")
        stream_activity_log = activity_log
        if resume_state and not stream_activity_log:
            # Exact resume state requires Claude's early system/init event even
            # when progress display is disabled. Keep the structured stream in
            # a private sidecar and remove it after post-processing.
            try:
                fd, hidden_activity_log = tempfile.mkstemp(prefix="specular-claude-activity-", suffix=".jsonl")
            except OSError as exc:
                return _die(f"claude-code adapter: unable to create session-capture stream: {exc}")
            os.close(fd)
            stream_activity_log = hidden_activity_log
        streaming = bool(stream_activity_log)
        output_format = "stream-json" if streaming else "json"
        # A resumed session reports running totals that include its earlier
        # invocations; keep what the CLI will restore to subtract it afterwards.
        restored: dict[str, object] | None = None
        if resume_session_id:
            with contextlib.suppress(Exception):  # accounting must never block the turn
                restored = restored_totals(os.environ["CLAUDE_CONFIG_DIR"], resume_session_id)
        cmd = [claude_command(), "--print", "--dangerously-skip-permissions", "--output-format", output_format]
        # Context-control phases (specular.context_control.CONTEXT_CONTROL_PHASES) get the context tools.
        if os.environ.get("SPECULAR_PHASE") in {"incremental", "main"} and os.environ.get(
            "SPECULAR_CONTEXT_MCP_CONFIG"
        ):
            cmd += ["--mcp-config", os.environ["SPECULAR_CONTEXT_MCP_CONFIG"]]
        elif os.environ.get("SPECULAR_TLC_TOOL_CONFIG"):
            cmd += ["--mcp-config", os.environ["SPECULAR_TLC_TOOL_CONFIG"]]
        if resume_session_id:
            cmd += ["--resume", resume_session_id]
        if streaming:
            cmd += ["--verbose"]
        if effort and effort != "default":
            cmd += ["--effort", effort]
        if max_budget and max_budget != "0":
            cmd += ["--max-budget-usd", max_budget]
        if model:
            cmd += ["--model", model]
        if system_prompt_file:
            # Print-mode option (hidden from `claude --help`, present in the CLI's
            # option table): appended to the default system prompt, so the pinned
            # rules survive compaction. Passed on --resume invocations too: Claude
            # re-renders its system prompt after a compaction from the current
            # launch's flags. A path, not the text, keeps the cmdline clean.
            cmd += ["--append-system-prompt-file", system_prompt_file]
        cmd += settings_args
        sandbox_write: list[str] = []
        if switch_on("SPECULAR_SANDBOX"):
            try:
                project_name, project_dir = _sandbox_project_dir(os.environ["CLAUDE_CONFIG_DIR"], work_dir)
            except OSError as exc:
                return _die(f"claude-code adapter: cannot prepare Claude's session directory for the sandbox: {exc}")
            os.environ["CLAUDE_CODE_PROJECT_DIR_NAME"] = project_name
            _warn_if_project_dir_name_unsupported()
            sandbox_write = [project_dir]
        cmd = _maybe_wrap_sandbox(cmd, work_dir, write=sandbox_write)

        # ── Run ──
        raw_json = _derived_path(log_file, ".raw.json")
        capture_path = stream_activity_log or raw_json
        cli_rc = 127
        proc: subprocess.Popen[bytes] | None = None
        activity_failed = False
        stream_failed = False
        stream_resume_failed = False
        session_changed = False
        stream_terminal_record: object | None = None
        stream_policy_block_error: str | None = None
        stream_plain_policy_block_error: str | None = None
        stream_transient_error: str | None = None
        stream_plain_transient_error: str | None = None
        stream_plain_diagnostics: tuple[str, ...] = ()
        plain_tail = ""
        plain_tail_lines = 0
        spawn_failed = False
        # This `try` covers the spawn ONLY. An OSError here means no agent work
        # has happened (claude missing / not executable / unreadable prompt), so
        # a conventional command-not-found status is the honest answer.
        try:
            if streaming:
                with open(prompt_input) as pin:
                    proc = subprocess.Popen(
                        cmd,
                        stdin=pin,
                        stdout=subprocess.PIPE,
                        stderr=subprocess.STDOUT,
                        pass_fds=inherited_run_lock_fds(),
                    )
            else:
                with open(prompt_input) as pin, open(capture_path, "w") as out:
                    cli_rc = subprocess.run(
                        cmd,
                        stdin=pin,
                        stdout=out,
                        stderr=subprocess.STDOUT,
                        pass_fds=inherited_run_lock_fds(),
                    ).returncode
        except OSError as e:
            spawn_failed = True
            error = f"claude-code adapter: failed to run {claude_command()}: {e}\n"
            for path in (capture_path, log_file) if streaming else (capture_path,):
                with contextlib.suppress(OSError), open(path, "w") as out:
                    out.write(error)
            print(error, end="", file=sys.stderr)

        if proc is not None:
            if proc.stdout is not None:  # always, given stdout=PIPE
                try:
                    session_capture: Callable[[str], None] | None = None
                    if resume_state:
                        cli = proc

                        def explicit_capture(session_id: str) -> None:
                            nonlocal session_changed
                            try:
                                capture_session_id(
                                    resume_state,
                                    adapter="claude-code",
                                    session_id=session_id,
                                    cwd=os.getcwd(),
                                    model=model,
                                    effort=effort,
                                )
                            except SessionChangedError:
                                # Work in the other session can never be accepted for
                                # this turn: stop the CLI now and keep draining it.
                                session_changed = True
                                cli.terminate()
                                raise

                        session_capture = explicit_capture
                    stream_status = stream_events(
                        "claude-code",
                        Path(stream_activity_log),
                        Path(log_file),
                        proc.stdout,
                        session_capture=session_capture,
                    )
                    activity_failed = not stream_status.activity_ok
                    stream_failed = not stream_status.log_ok
                    stream_resume_failed = not stream_status.resume_ok
                    stream_terminal_record = stream_status.terminal_record
                    stream_policy_block_error = stream_status.policy_block_error
                    stream_plain_policy_block_error = stream_status.plain_policy_block_error
                    stream_transient_error = stream_status.transient_error
                    stream_plain_transient_error = stream_status.plain_transient_error
                    stream_plain_diagnostics = stream_status.plain_diagnostics
                    plain_tail = stream_status.final_plain_diagnostic
                    plain_tail_lines = stream_status.final_plain_line_count
                except OSError as e:
                    # Sink failures are returned after a full drain. An exception
                    # here means the source pipe itself failed and neither output
                    # can be trusted as a complete capture.
                    activity_failed = True
                    stream_failed = True
                    print(f"claude-code adapter: event stream failed: {e}", file=sys.stderr)
                    _drain(proc.stdout)
            cli_rc = proc.wait()

        # A failed activity sink may still point at stale data (or a
        # non-terminating device such as /dev/full). Reconstruct the terminal
        # result/CLI diagnostics retained by stream_events instead of reopening
        # it; activity telemetry is never the only source of result semantics.
        if activity_failed:
            raw_text = (
                json.dumps(stream_terminal_record)
                if stream_terminal_record is not None
                else "".join(stream_plain_diagnostics)
            )
        else:
            raw_text = _read_capture(capture_path)

        # ── Detect rate limit → exit 75 (EX_TEMPFAIL) so callers can wait/retry ──
        rate_limited = cli_rc == 75 or _rate_limited(raw_text, streaming)
        if rate_limited:
            print("claude-code adapter: rate limit hit", file=sys.stderr)

        postprocess_failed = False
        resume_postprocess_failed = False
        result = _parse_result(raw_text)
        usage_session_id = resume_session_id
        if resume_state and result is not None:
            result_session_id = result.get("session_id")
            if isinstance(result_session_id, str) and result_session_id:
                usage_session_id = result_session_id
                try:
                    capture_session_id(
                        resume_state,
                        adapter="claude-code",
                        session_id=result_session_id,
                        cwd=os.getcwd(),
                        model=model,
                        effort=effort,
                    )
                except (OSError, ResumeStateError) as e:
                    postprocess_failed = True
                    resume_postprocess_failed = True
                    print(f"claude-code adapter: resume state write failed: {e}", file=sys.stderr)
        if resume_state and not usage_session_id:
            # In stream-json mode Claude exposes the session in `system/init`
            # before the terminal result. event_stream persists it immediately;
            # read it back so usage remains tied to the same exact session even
            # when a CLI version omits session_id from its result envelope.
            try:
                usage_session_id = (
                    read_session_id(
                        resume_state,
                        adapter="claude-code",
                        cwd=os.getcwd(),
                        model=model,
                        effort=effort,
                    )
                    or ""
                )
            except (OSError, ResumeStateError) as e:
                postprocess_failed = True
                resume_postprocess_failed = True
                print(f"claude-code adapter: resume state read failed: {e}", file=sys.stderr)
        policy_blocked = stream_policy_block_error is not None or _result_policy_blocked(result)
        if streaming and cli_rc != 0 and stream_plain_policy_block_error is not None:
            policy_blocked = True
        if not streaming and cli_rc != 0 and result is None:
            # A failed pre-stream CLI may emit only a plain provider diagnostic.
            # Never apply this scan to a successful run or to arbitrary streamed
            # assistant history, where quoting an old block is normal task text.
            policy_blocked = final_diagnostic_has_policy_block(raw_text, claude=True)
        transient_failure = stream_transient_error is not None or _result_transient_failure(result)
        if streaming and cli_rc != 0 and stream_plain_transient_error is not None:
            transient_failure = True
        if not streaming and cli_rc != 0 and result is None:
            # As with policy diagnostics, the plain fallback is restricted to a
            # failed CLI with no structured terminal result. Agent-authored text
            # and successful reports are never retry signals.
            transient_failure = final_diagnostic_has_transient_failure(raw_text)
        auth_refresh_failure = _result_auth_refresh_failure(result)
        if cli_rc != 0 and result is None and not activity_failed:
            # The same failed-CLI-only plain fallback. A stream capture keeps
            # the CLI's own non-JSON lines in order, so its final line is the
            # final diagnostic; a reconstructed capture is not, so skip it.
            auth_refresh_failure = final_diagnostic_has_auth_refresh_failure(raw_text)
        if streaming:
            try:
                with open(raw_json, "w") as out:
                    if result is not None:
                        json.dump(result, out)
                        out.write("\n")
                    else:
                        out.write(raw_text)
            except OSError as e:
                postprocess_failed = True
                print(f"claude-code adapter: raw result write failed: {e}", file=sys.stderr)
        if not streaming:
            try:
                _extract_log(result, raw_text, log_file)
                save_answer(Path(log_file), str(result.get("result") or "") if result is not None else "")
            except OSError as e:
                postprocess_failed = True
                print(f"claude-code adapter: readable log or final answer write failed: {e}", file=sys.stderr)
        try:
            _extract_usage(
                result,
                _derived_path(log_file, ".usage.json"),
                usage_session_id,
                results=_result_records(raw_text, result) if result is not None else None,
                resumed=bool(resume_session_id),
                restored=restored,
            )
        except OSError as e:
            postprocess_failed = True
            print(f"claude-code adapter: usage write failed: {e}", file=sys.stderr)

        if session_changed:
            return SESSION_CHANGED_RC
        if stream_resume_failed or resume_postprocess_failed:
            return 1
        if rate_limited:
            return 75
        if policy_blocked or cli_rc == POLICY_BLOCKED_RC:
            print("claude-code adapter: provider policy block", file=sys.stderr)
            return POLICY_BLOCKED_RC
        if transient_failure:
            print("claude-code adapter: transient provider failure", file=sys.stderr)
            return TRANSIENT_FAILURE_RC
        if auth_refresh_failure:
            print("claude-code adapter: credential refresh failure", file=sys.stderr)
            return AUTH_REFRESH_FAILURE_RC
        if cli_rc != 0:
            # Not logged in, an unknown model, and similar CLI failures
            # otherwise reach only the phase log; show the reason where the
            # phase failure is reported. A claude that never started has
            # already printed why.
            if not streaming and result is None:
                plain_output = [line for line in raw_text.splitlines() if line.strip()]
                plain_tail = plain_output[-1] if plain_output else ""
                plain_tail_lines = len(plain_output)
            reason = "" if spawn_failed else _failure_reason(result, plain_tail, plain_tail_lines, log_file, raw_json)
            if reason:
                print(f"claude-code adapter: CLI exited with status {cli_rc}: {reason}", file=sys.stderr)
            # Retry contracts are normalized by adapters, never native CLI passthroughs.
            return 1 if cli_rc in (TRANSIENT_FAILURE_RC, AUTH_REFRESH_FAILURE_RC, STALL_TIMEOUT_RC) else cli_rc
        return 1 if stream_failed or postprocess_failed else 0
    finally:
        if hidden_activity_log is not None:
            with contextlib.suppress(OSError):
                os.remove(hidden_activity_log)
        if tmp_prompt is not None:
            with contextlib.suppress(OSError):
                os.remove(tmp_prompt)


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
