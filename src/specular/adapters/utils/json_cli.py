"""Shared runtime for stdin-driven agent CLIs that emit JSONL."""

from __future__ import annotations

import contextlib
import json
import os
import queue
import shutil
import signal
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass
from pathlib import Path
from types import FrameType
from typing import IO, Any

from .event_stream import StreamStatus, stream_events
from .policy import POLICY_BLOCKED_RC
from .resume import SESSION_CHANGED_RC, SessionChangedError, capture_session_id
from .run_lock import inherited_run_lock_fds
from .text import failure_reason, summary
from .transient import AUTH_REFRESH_FAILURE_RC, STALL_TIMEOUT_RC, TRANSIENT_FAILURE_RC
from .usage import UsageTotals, augment_opencode_usage, augment_pi_usage, opencode_subagent_steps

RATE_LIMIT_RC = 75  # EX_TEMPFAIL; this is the scheduler contract in specular.quota.


def workspace_roots(env: Mapping[str, str], bundle: Path) -> list[str]:
    """Include the actual prompt skills when writable tools live outside the bundle."""
    runtime = env.get("SPECULAR_ROOT") or str(bundle)
    roots = [runtime, env.get("SPECULAR_TARGET_REPO_DIR", ""), env.get("SPECULAR_WORK_DIR", "")]
    skills = bundle / "skills"
    if skills.is_dir() and not skills.is_relative_to(Path(runtime)):
        roots.append(str(skills))
    return roots


class AdapterArgumentError(ValueError):
    """Invalid launcher-facing adapter arguments."""

    def __init__(self, adapter_name: str, message: str) -> None:
        super().__init__(f"{adapter_name} adapter: {message}")


@dataclass
class AdapterOptions:
    prompt_path: Path
    temporary_prompt: bool
    log_path: Path
    model: str
    effort: str
    resume_state: Path | None
    # Absolute path from --system-prompt-file; each adapter maps it to its
    # CLI's own system-prompt mechanism.
    system_prompt_file: Path | None = None
    agy_project: str = ""

    def cleanup(self) -> None:
        if self.temporary_prompt:
            with contextlib.suppress(OSError):
                self.prompt_path.unlink()


def parse_options(
    argv: list[str],
    *,
    adapter_name: str,
    model_env: str,
    effort_env: str,
    agy_project_env: str | None = None,
) -> AdapterOptions:
    """Parse the common Specular adapter options without reading prompt files."""
    prompt: str | None = None
    prompt_file: str | None = None
    log_file: str | None = None
    model: str | None = None
    effort: str | None = None
    agy_project: str | None = None
    resume_state: str | None = None
    system_prompt_file: str | None = None

    for arg in argv:
        if arg.startswith("--prompt="):
            prompt = arg.removeprefix("--prompt=")
        elif arg.startswith("--prompt-file="):
            prompt_file = arg.removeprefix("--prompt-file=")
        elif arg.startswith("--log="):
            log_file = arg.removeprefix("--log=")
        elif arg.startswith("--model="):
            model = arg.removeprefix("--model=")
        elif arg.startswith("--effort="):
            effort = arg.removeprefix("--effort=")
        elif arg.startswith("--agy-project="):
            agy_project = arg.removeprefix("--agy-project=")
        elif arg.startswith("--resume-state="):
            resume_state = arg.removeprefix("--resume-state=")
        elif arg.startswith("--system-prompt-file="):
            system_prompt_file = arg.removeprefix("--system-prompt-file=")
        elif arg.startswith("--max-turns=") or arg.startswith("--claude-alias=") or arg == "--background":
            pass
        else:
            raise AdapterArgumentError(adapter_name, f"unknown option: {arg}")

    resolved_model = os.environ.get(model_env, "") if model is None else model
    resolved_effort = os.environ.get(effort_env, "") if effort is None else effort
    if resolved_effort == "default":  # an explicit reset: pass no effort, as in the Claude Code adapter
        resolved_effort = ""
    os.environ.pop(model_env, None)
    os.environ.pop(effort_env, None)
    if agy_project_env is not None:
        resolved_agy_project = os.environ.get(agy_project_env, "") if agy_project is None else agy_project
        os.environ.pop(agy_project_env, None)
    else:
        resolved_agy_project = ""

    if prompt and prompt_file:
        raise AdapterArgumentError(adapter_name, "--prompt and --prompt-file are mutually exclusive")
    if not prompt and not prompt_file:
        raise AdapterArgumentError(adapter_name, "one of --prompt or --prompt-file is required")
    if not log_file:
        raise AdapterArgumentError(adapter_name, "--log is required")
    if resume_state == "":
        raise AdapterArgumentError(adapter_name, "--resume-state requires a path")
    if system_prompt_file == "":
        raise AdapterArgumentError(adapter_name, "--system-prompt-file requires a path")
    system_prompt_path: Path | None = None
    if system_prompt_file is not None:
        system_prompt_path = Path(system_prompt_file).resolve()
        if not system_prompt_path.is_file():
            raise AdapterArgumentError(adapter_name, f"system prompt file not found: {system_prompt_file}")

    if prompt_file:
        prompt_path = Path(prompt_file).resolve()
        if not prompt_path.is_file():
            raise AdapterArgumentError(adapter_name, f"prompt file not found: {prompt_file}")
        temporary_prompt = False
    else:
        fd, raw_path = tempfile.mkstemp(prefix=f"specular-{adapter_name}-prompt-", suffix=".txt", text=True)
        prompt_path = Path(raw_path)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as prompt_stream:
                prompt_stream.write(prompt or "")
        except BaseException:
            with contextlib.suppress(OSError):
                os.close(fd)
            with contextlib.suppress(OSError):
                prompt_path.unlink()
            raise
        temporary_prompt = True

    return AdapterOptions(
        prompt_path=prompt_path,
        temporary_prompt=temporary_prompt,
        log_path=Path(log_file),
        model=resolved_model,
        effort=resolved_effort,
        # Do not resolve this path: resume.py deliberately uses lstat so a
        # symlink state file is rejected rather than silently following it.
        resume_state=Path(resume_state) if resume_state is not None else None,
        system_prompt_file=system_prompt_path,
        agy_project=resolved_agy_project,
    )


def _empty_usage(adapter_name: str) -> dict[str, object]:
    return UsageTotals().as_payload(adapter_name)


def _write_usage(path: Path, payload: dict[str, object]) -> bool:
    temporary_path: Path | None = None
    try:
        fd, raw_path = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
        temporary_path = Path(raw_path)
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(payload, stream, indent=2, sort_keys=True)
            stream.write("\n")
        os.replace(temporary_path, path)
        temporary_path = None
        return True
    except OSError as exc:
        print(f"adapter usage write failed: {summary(str(exc), None)}", file=sys.stderr)
        return False
    finally:
        if temporary_path is not None:
            with contextlib.suppress(OSError):
                temporary_path.unlink()


def _write_spawn_failure(adapter_name: str, command: list[str], options: AdapterOptions, exc: OSError) -> None:
    executable = command[0] if command else "command"
    diagnostic = summary(f"{adapter_name} adapter: failed to launch {executable}: {exc}", None)
    try:
        options.log_path.write_text(diagnostic + "\n", encoding="utf-8", errors="replace")
    except OSError as log_exc:
        print(f"{adapter_name} adapter: readable log write failed: {summary(str(log_exc), None)}", file=sys.stderr)
    _write_usage(options.log_path.with_suffix(".usage.json"), _empty_usage(adapter_name))
    print(diagnostic, file=sys.stderr)


def _failure_reason(status: StreamStatus | None, log_path: Path) -> str:
    """One line on why a failed CLI stopped, or "" when it gave no reason.

    The reason is the CLI's structured error, else the last line of the
    non-JSON output it printed after its final JSON event, else Specular's
    note about its terminal record. When that output has more lines, or the
    reason is shortened, the line names the phase log that keeps it in full.
    """
    if status is None:
        return ""
    lines = 1
    if status.structured_error:
        reason = status.structured_error
    elif status.final_plain_diagnostic.strip():
        reason = status.final_plain_diagnostic
        lines = status.final_plain_line_count
    elif status.terminal_error:
        reason = status.terminal_error
    else:
        return ""
    return failure_reason(reason, lines, log_path)


def _opencode_database_path(env: Mapping[str, str]) -> Path | None:
    data_home = env.get("XDG_DATA_HOME")
    if data_home:
        return Path(data_home) / "opencode" / "opencode.db"
    home = env.get("HOME")
    if home:
        return Path(home) / ".local" / "share" / "opencode" / "opencode.db"
    return None


@dataclass(frozen=True)
class WatchdogConfig:
    """Optional stream/process-group watchdog for CLIs that can hang in headless mode."""

    # Seconds after a terminal result event before killing a lingering process group.
    post_result_grace_s: float = 20.0
    # Seconds after stdout EOF (or leader exit with leaked pipe) before killing stragglers.
    eof_exit_grace_s: float = 5.0
    # Seconds of zero progress (stream + activity_probe) before killing as hung_idle (0 disables).
    idle_timeout_s: float = 0.0
    # Seconds a single tool call may stay ACTIVE with no recent progress before hung_tool (0 disables).
    tool_timeout_s: float = 0.0
    # Hard wall-clock ceiling in seconds regardless of chatter (0 disables).
    wall_timeout_s: float = 0.0
    # Watchdog poll interval while stdout is quiet.
    poll_interval_s: float = 0.5
    # Grace period between SIGTERM and SIGKILL when terminating a process group.
    kill_grace_s: float = 2.0
    # Minimum interval between external activity_probe calls while stdout is quiet.
    probe_interval_s: float = 5.0
    # Optional progress probe: given current session_id, returns (token, pause_timers).
    # A changing token resets the progress clock; pause_timers=True suspends stall clocks
    # while an external managed task (e.g. TLC) is actively running.
    activity_probe: Callable[[str | None], tuple[object, bool]] | None = None
    # Optional parsed-record hooks invoked on the main thread from stream_events.
    is_terminal: Callable[[object], bool] | None = None
    tool_event: Callable[[object], tuple[object, str, bool] | None] | None = None
    session_id_of: Callable[[object], str | None] | None = None


_UNSET = object()
_POLL_TIMEOUT = object()


def _process_group_id(process: subprocess.Popen[bytes]) -> int | None:
    if os.name != "posix":
        return None
    try:
        return os.getpgid(process.pid)
    except OSError:
        return process.pid


def _kill_process_group(
    process: subprocess.Popen[bytes],
    pgid: int | None,
    *,
    sig: int = signal.SIGTERM,
    grace_s: float = 2.0,
) -> None:
    """Stop the child and every descendant in its POSIX process group.

    Sends ``sig`` to the group, waits up to ``grace_s`` for the leader to exit,
    then unconditionally sends ``SIGKILL`` to the group so orphaned grandchildren
    (e.g. language servers or PTY-backed daemons holding stdout/stderr pipes)
    cannot survive even when the leader already exited.
    """
    if os.name == "posix" and pgid is not None:
        with contextlib.suppress(ProcessLookupError, PermissionError, OSError):
            os.killpg(pgid, sig)
    elif process.poll() is None:
        with contextlib.suppress(OSError, ProcessLookupError):
            process.send_signal(sig)

    if grace_s > 0 and process.poll() is None:
        with contextlib.suppress(subprocess.TimeoutExpired):
            process.wait(timeout=grace_s)

    if os.name == "posix" and pgid is not None:
        with contextlib.suppress(ProcessLookupError, PermissionError, OSError):
            os.killpg(pgid, signal.SIGKILL)
    elif process.poll() is None:
        with contextlib.suppress(OSError, ProcessLookupError):
            process.kill()

    with contextlib.suppress(subprocess.TimeoutExpired):
        process.wait(timeout=2.0)


class _MonitoredStdout:
    """Non-blocking daemon-thread pipe reader with multi-signal hang detection."""

    def __init__(
        self,
        pipe: IO[bytes],
        process: subprocess.Popen[bytes],
        watchdog: WatchdogConfig,
    ) -> None:
        self._pipe = pipe
        self._process = process
        self._watchdog = watchdog
        self._queue: queue.Queue[bytes | None] = queue.Queue()
        self._started_at = time.monotonic()
        self._last_event_at = self._started_at
        self._last_fs_at = self._started_at
        self._last_probe_at = self._started_at
        self._last_probe_token: object = _UNSET
        self._terminal_seen_at: float | None = None
        self._child_exited_at: float | None = None
        self._active_tools: dict[object, tuple[str, float]] = {}
        self.session_id: str | None = None
        self.eof_seen = False
        self.post_result_killed = False
        self.pipe_leaked_after_exit = False
        self.hang_reason: str | None = None
        self.hang_detail = ""
        self._thread = threading.Thread(target=self._reader_loop, name="specular-json-cli-reader", daemon=True)
        self._thread.start()

    def _reader_loop(self) -> None:
        fd: int | None
        try:
            fd = self._pipe.fileno()
        except (AttributeError, OSError, ValueError):
            fd = None
        read_fallback: Callable[[int], bytes] | None = None
        if fd is None:
            candidate = getattr(self._pipe, "read1", None)
            read_fallback = candidate if callable(candidate) else self._pipe.read
        try:
            while True:
                chunk = os.read(fd, 1 << 16) if fd is not None else read_fallback(1 << 16)  # type: ignore[misc]
                if not chunk:
                    break
                self._queue.put(chunk)
        except (OSError, ValueError):
            pass
        finally:
            self._queue.put(None)

    def observe_record(self, record: object) -> None:
        now = time.monotonic()
        if self._watchdog.session_id_of is not None:
            sid = self._watchdog.session_id_of(record)
            if sid:
                self.session_id = sid
        if self._watchdog.is_terminal is not None and self._watchdog.is_terminal(record):
            if self._terminal_seen_at is None:
                self._terminal_seen_at = now
            self._active_tools.clear()
        if self._watchdog.tool_event is not None:
            event = self._watchdog.tool_event(record)
            if event is not None:
                key, name, active = event
                if active:
                    # A new active tool after a terminal event (e.g. a Stop hook
                    # continuing the turn) means the invocation is still working.
                    self._terminal_seen_at = None
                    self._active_tools.setdefault(key, (name, now))
                else:
                    self._active_tools.pop(key, None)

    def join_reader(self, timeout: float = 1.0) -> None:
        self._thread.join(timeout=timeout)

    def _poll_activity_probe(self, now: float) -> None:
        probe = self._watchdog.activity_probe
        if probe is None:
            return
        if self._last_probe_token is not _UNSET and now - self._last_probe_at < self._watchdog.probe_interval_s:
            return
        self._last_probe_at = now
        try:
            token, pause_timers = probe(self.session_id)
        except Exception:
            return
        if self._last_probe_token is _UNSET:
            self._last_probe_token = token
        elif token != self._last_probe_token:
            self._last_probe_token = token
            self._last_fs_at = now
        if pause_timers:
            self._last_fs_at = now

    def read1(self, _size: int = 1 << 16) -> bytes:
        poll = max(0.05, self._watchdog.poll_interval_s)
        while True:
            try:
                item: bytes | None | object = self._queue.get(timeout=poll)
            except queue.Empty:
                item = _POLL_TIMEOUT
            now = time.monotonic()
            if item is None:
                self.eof_seen = True
                return b""
            if isinstance(item, bytes):
                self._last_event_at = now
                return item

            # 1. Post-result teardown grace: once the terminal result event has
            # arrived, bound how long a hanging shutdown or leaked grandchild
            # pipe can delay exit.
            if self._terminal_seen_at is not None and self._watchdog.post_result_grace_s > 0:
                if now - self._terminal_seen_at >= self._watchdog.post_result_grace_s:
                    self.post_result_killed = True
                    return b""
                if self._process.poll() is not None:
                    if self._child_exited_at is None:
                        self._child_exited_at = now
                    if now - self._child_exited_at >= min(2.0, self._watchdog.post_result_grace_s):
                        self.post_result_killed = True
                        return b""
                continue

            # 2. Child already exited without closing stdout (orphaned grandchild
            # inherited the pipe write end).
            if self._watchdog.eof_exit_grace_s > 0 and self._process.poll() is not None:
                if self._child_exited_at is None:
                    self._child_exited_at = now
                if now - self._child_exited_at >= self._watchdog.eof_exit_grace_s:
                    self.pipe_leaked_after_exit = True
                    return b""
                continue

            # 3. Multi-signal progress check (stream + workspace/transcript/TLC probe).
            self._poll_activity_probe(now)
            last_progress = max(self._last_event_at, self._last_fs_at)

            # 4. Hard wall-clock ceiling (optional).
            if self._watchdog.wall_timeout_s > 0 and now - self._started_at >= self._watchdog.wall_timeout_s:
                self.hang_reason = "hung_wall"
                self.hang_detail = f"exceeded wall timeout of {self._watchdog.wall_timeout_s:g}s"
                return b""

            # 5. Hung active tool call: a tool stayed ACTIVE past tool_timeout_s
            # with no stream/filesystem progress for idle_timeout_s.
            if self._active_tools and self._watchdog.tool_timeout_s > 0:
                oldest_name, oldest_start = min(self._active_tools.values(), key=lambda entry: entry[1])
                idle_bar = (
                    self._watchdog.idle_timeout_s
                    if self._watchdog.idle_timeout_s > 0
                    else self._watchdog.tool_timeout_s
                )
                if now - oldest_start >= self._watchdog.tool_timeout_s and now - last_progress >= idle_bar:
                    self.hang_reason = "hung_tool"
                    self.hang_detail = (
                        f"tool '{oldest_name}' stayed ACTIVE for {now - oldest_start:.0f}s "
                        f"with no progress for {now - last_progress:.0f}s"
                    )
                    return b""
                continue

            # 6. Mid-turn silent stream stall (no active tool, or tool_timeout_s disabled).
            if self._watchdog.idle_timeout_s > 0 and now - last_progress >= self._watchdog.idle_timeout_s:
                self.hang_reason = "hung_idle"
                detail = f"no stream or workspace progress for {now - last_progress:.0f}s"
                if self._active_tools:
                    oldest_name, oldest_start = min(self._active_tools.values(), key=lambda entry: entry[1])
                    detail += f" (active tool '{oldest_name}' for {now - oldest_start:.0f}s)"
                self.hang_detail = detail
                return b""


@contextlib.contextmanager
def _cleanup_on_signal(
    process_ref: Callable[[], tuple[subprocess.Popen[bytes] | None, int | None]],
) -> Iterator[None]:
    """Turn termination signals into an unwinding exit and stop the native CLI tree."""

    def _cancel(signum: int, _frame: FrameType | None) -> None:
        process, pgid = process_ref()
        if process is not None:
            _kill_process_group(process, pgid, sig=signum, grace_s=1.0)
        raise SystemExit(128 + signum)

    installed: list[tuple[int, Callable[[int, FrameType | None], Any] | int | None]] = []
    for name in ("SIGTERM", "SIGHUP"):
        signum = getattr(signal, name, None)
        if signum is None:  # pragma: no cover - non-POSIX
            continue
        with contextlib.suppress(ValueError, OSError):
            installed.append((signum, signal.signal(signum, _cancel)))
    try:
        yield
    finally:
        for signum, previous in installed:
            with contextlib.suppress(ValueError, OSError):
                handler = signal.Handlers(previous) if isinstance(previous, int) else previous
                signal.signal(signum, handler)


def run_json_cli(
    adapter_name: str,
    command: list[str],
    options: AdapterOptions,
    child_env: dict[str, str] | None = None,
    resumed_session_id: str | None = None,
    *,
    watchdog: WatchdogConfig | None = None,
) -> int:
    """Run a JSONL CLI and persist its raw, readable, and usage sidecars."""
    inherited_env = dict(child_env if child_env is not None else os.environ)
    for key in ("SPECULAR_RESUME_STATE", "SPECULAR_RESUME_MODEL", "SPECULAR_RESUME_EFFORT"):
        inherited_env.pop(key, None)
    effective_env = inherited_env
    pi_session_root: Path | None = None
    activity_path: Path | None = None
    temporary_activity = False
    process: subprocess.Popen[bytes] | None = None
    pgid: int | None = None
    with _cleanup_on_signal(lambda: (process, pgid)):
        try:
            if adapter_name == "pi":
                try:
                    raw_root = tempfile.mkdtemp(
                        prefix="specular-pi-sessions-",
                        dir=inherited_env.get("TMPDIR") or None,
                    )
                    pi_session_root = Path(raw_root)
                    effective_env = dict(inherited_env)
                    effective_env["TMPDIR"] = raw_root
                except OSError as exc:
                    print(
                        f"adapter usage warning: isolated Pi session directory: {summary(str(exc), None)}",
                        file=sys.stderr,
                    )

            activity_value = inherited_env.get("SPECULAR_ACTIVITY_LOG", "")
            if activity_value:
                activity_path = Path(activity_value)
            else:
                try:
                    fd, raw_path = tempfile.mkstemp(prefix=f"specular-{adapter_name}-activity-", suffix=".jsonl")
                    os.close(fd)
                    activity_path = Path(raw_path)
                    temporary_activity = True
                except OSError as exc:
                    print(
                        f"adapter event stream warning: temporary activity log: {summary(str(exc), None)}",
                        file=sys.stderr,
                    )
                    activity_path = Path(os.devnull)

            counted_steps: frozenset[str] | None = frozenset()
            counted_warning: str | None = None
            if adapter_name == "opencode" and resumed_session_id is not None:
                try:
                    counted_steps = opencode_subagent_steps(_opencode_database_path(inherited_env), resumed_session_id)
                # Before Python 3.13, Path.resolve reports a symlink loop as RuntimeError.
                except (OSError, RuntimeError, sqlite3.Error) as exc:
                    counted_steps = None
                    counted_warning = f"OpenCode session database before the launch: {summary(str(exc), None)}"
                    print(f"adapter usage warning: {counted_warning}", file=sys.stderr)

            try:
                prompt_stream = options.prompt_path.open("rb")
                isolate_group = os.name == "posix" and watchdog is not None
                try:
                    process = subprocess.Popen(
                        command,
                        stdin=prompt_stream,
                        stdout=subprocess.PIPE,
                        stderr=subprocess.STDOUT,
                        bufsize=0,
                        env=effective_env,
                        start_new_session=isolate_group,
                        pass_fds=inherited_run_lock_fds(effective_env),
                    )
                    pgid = _process_group_id(process) if isolate_group else None
                finally:
                    prompt_stream.close()
            except OSError as exc:
                _write_spawn_failure(adapter_name, command, options, exc)
                return 127

            status: StreamStatus | None = None
            stream_failed = False
            monitor: _MonitoredStdout | None = None
            post_result_killed = False
            eof_exit_killed = False
            hang_reason: str | None = None
            hang_detail = ""
            try:
                if process.stdout is None:
                    raise OSError("child stdout pipe unavailable")
                session_capture: Callable[[str], None] | None = None
                if options.resume_state is not None:

                    def explicit_capture(session_id: str) -> None:
                        try:
                            capture_session_id(
                                options.resume_state,
                                adapter=adapter_name,
                                session_id=session_id,
                                cwd=os.getcwd(),
                                model=options.model,
                                effort=options.effort,
                            )
                        except SessionChangedError:
                            # Work in the other session can never be accepted for
                            # this turn: stop the CLI now and keep draining it.
                            if os.name == "posix" and pgid is not None:
                                with contextlib.suppress(ProcessLookupError, PermissionError, OSError):
                                    os.killpg(pgid, signal.SIGTERM)
                            else:
                                process.terminate()
                            raise

                    session_capture = explicit_capture
                source: Any = process.stdout
                record_observer: Callable[[object], None] | None = None
                if watchdog is not None:
                    monitor = _MonitoredStdout(process.stdout, process, watchdog)
                    source = monitor
                    record_observer = monitor.observe_record
                status = stream_events(
                    adapter_name,
                    activity_path,
                    options.log_path,
                    source,
                    session_capture=session_capture,
                    record_observer=record_observer,
                )
            except OSError as exc:
                stream_failed = True
                print(f"{adapter_name} adapter: event stream failed: {summary(str(exc), None)}", file=sys.stderr)
            except BaseException:
                _kill_process_group(process, pgid, grace_s=1.0)
                if monitor is not None:
                    monitor.join_reader(timeout=1.0)
                if process.stdout is not None:
                    with contextlib.suppress(OSError):
                        process.stdout.close()
                raise
            finally:
                if monitor is not None:
                    hang_reason = monitor.hang_reason
                    hang_detail = monitor.hang_detail
                    post_result_killed = monitor.post_result_killed
                    if hang_reason is not None or post_result_killed or monitor.pipe_leaked_after_exit:
                        assert watchdog is not None
                        grace = 0.5 if monitor.pipe_leaked_after_exit and hang_reason is None else watchdog.kill_grace_s
                        _kill_process_group(process, pgid, grace_s=grace)
                    elif process.poll() is None and watchdog is not None and watchdog.eof_exit_grace_s > 0:
                        try:
                            process.wait(timeout=watchdog.eof_exit_grace_s)
                        except subprocess.TimeoutExpired:
                            eof_exit_killed = True
                            _kill_process_group(process, pgid, grace_s=watchdog.kill_grace_s)
                    monitor.join_reader(timeout=1.0)
                if process.stdout is not None:
                    with contextlib.suppress(OSError):
                        process.stdout.close()
                if process.poll() is None:
                    native_status = process.wait()
                else:
                    native_status = process.returncode if process.returncode is not None else 0

            usage = status.usage if status is not None else _empty_usage(adapter_name)
            if status is not None:
                if adapter_name == "pi":
                    usage = augment_pi_usage(usage, status.subagent_results, pi_session_root)
                elif adapter_name == "opencode":
                    usage = augment_opencode_usage(
                        usage, _opencode_database_path(inherited_env), counted_steps, counted_warning
                    )
            usage_ok = _write_usage(options.log_path.with_suffix(".usage.json"), usage)
            if status is not None and status.session_changed:
                return SESSION_CHANGED_RC
            if status is not None and not status.resume_ok:
                return 1
            if hang_reason is not None:
                session_note = f" [session {status.session_id}]" if status is not None and status.session_id else ""
                print(
                    f"{adapter_name} adapter: {hang_reason}: {hang_detail}{session_note}; terminated process group",
                    file=sys.stderr,
                )
                return STALL_TIMEOUT_RC
            if (post_result_killed or eof_exit_killed) and status is not None and status.successful_terminal:
                # Teardown hung after a successful terminal result event; preserve the
                # completed turn rather than failing it on our cleanup signal.
                native_status = 0
            if native_status == RATE_LIMIT_RC:
                return RATE_LIMIT_RC
            if status is not None and status.rate_limit_error is not None:
                print(
                    f"{adapter_name} adapter: rate limit hit: {summary(status.rate_limit_error, None)}", file=sys.stderr
                )
                return RATE_LIMIT_RC
            if native_status == POLICY_BLOCKED_RC:
                return POLICY_BLOCKED_RC
            if status is not None and status.policy_block_error is not None:
                print(
                    f"{adapter_name} adapter: policy block: {summary(status.policy_block_error, None)}",
                    file=sys.stderr,
                )
                return POLICY_BLOCKED_RC
            if native_status != 0 and status is not None and status.plain_policy_block_error is not None:
                print(
                    f"{adapter_name} adapter: plain policy diagnostic: "
                    f"{summary(status.plain_policy_block_error, None)}",
                    file=sys.stderr,
                )
                return POLICY_BLOCKED_RC
            if status is not None and status.transient_error is not None:
                print(
                    f"{adapter_name} adapter: transient failure: {summary(status.transient_error, None)}",
                    file=sys.stderr,
                )
                return TRANSIENT_FAILURE_RC
            if native_status != 0 and status is not None and status.plain_transient_error is not None:
                print(
                    f"{adapter_name} adapter: plain transient diagnostic: "
                    f"{summary(status.plain_transient_error, None)}",
                    file=sys.stderr,
                )
                return TRANSIENT_FAILURE_RC
            if native_status != 0:
                # Not logged in, an unknown model, and similar CLI failures
                # otherwise reach only the phase log; show the reason where the
                # phase failure is reported.
                reason = _failure_reason(status, options.log_path)
                if reason:
                    print(f"{adapter_name} adapter: CLI exited with status {native_status}: {reason}", file=sys.stderr)
                # 74/72/81 are Specular's normalized retry contracts, never native
                # CLI passthroughs.
                return (
                    1
                    if native_status in (TRANSIENT_FAILURE_RC, AUTH_REFRESH_FAILURE_RC, STALL_TIMEOUT_RC)
                    else native_status
                )
            if stream_failed or status is None or not status.log_ok or not usage_ok:
                return 1
            failure = status.structured_error or status.terminal_error
            if failure:
                print(f"{adapter_name} adapter: {summary(failure, None)}", file=sys.stderr)
                return 1
            return 0
        finally:
            if temporary_activity and activity_path is not None:
                with contextlib.suppress(OSError):
                    activity_path.unlink()
            if pi_session_root is not None:
                with contextlib.suppress(OSError):
                    shutil.rmtree(pi_session_root)
            options.cleanup()
