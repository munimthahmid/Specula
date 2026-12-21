"""Adapter: agy (Google Antigravity CLI).

Options:
  --prompt=...          Task prompt (mutually exclusive with --prompt-file)
  --prompt-file=FILE    Read prompt from file (mutually exclusive with --prompt)
  --max-turns=N         Accepted for launcher compatibility; ignored
  --claude-alias=NAME   Accepted for launcher compatibility; ignored
  --effort=LEVEL        Antigravity reasoning effort (default: AGY_EFFORT)
  --model=NAME          Antigravity model slug (default: AGY_MODEL)
  --agy-project=NAME    Antigravity project name or ID (default: AGY_PROJECT)
  --log=FILE            Log file path (required)
  --resume-state=PATH   Persist/resume the exact native Antigravity conversation
  --system-prompt-file=FILE
                        Prepend FILE to the initial prompt if not already included
  --background          Accepted; caller handles backgrounding
  --help                Show this help
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
from collections.abc import Mapping
from dataclasses import replace
from pathlib import Path

if __package__:
    from .utils.json_cli import AdapterArgumentError, AdapterOptions, WatchdogConfig, parse_options, run_json_cli
    from .utils.resume import ResumeStateError, read_session_id
    from .utils.sandbox import wrap as wrap_in_sandbox
    from .utils.switches import on as switch_on
else:
    from utils.json_cli import (  # type: ignore[import-not-found, no-redef]
        AdapterArgumentError,
        AdapterOptions,
        WatchdogConfig,
        parse_options,
        run_json_cli,
    )
    from utils.resume import ResumeStateError, read_session_id  # type: ignore[import-not-found, no-redef]
    from utils.sandbox import wrap as wrap_in_sandbox  # type: ignore[import-not-found, no-redef]
    from utils.switches import on as switch_on  # type: ignore[import-not-found, no-redef]

HELP = __doc__
SPECULAR_ROOT = Path(__file__).resolve().parents[3]

# Headless agy watchdog defaults (all overridable via SPECULAR_AGY_* env vars; 0 disables).
DEFAULT_POST_RESULT_GRACE_S = 20.0
DEFAULT_EOF_EXIT_GRACE_S = 5.0
DEFAULT_IDLE_TIMEOUT_S = 600.0
DEFAULT_TOOL_TIMEOUT_S = 900.0
DEFAULT_WALL_TIMEOUT_S = 0.0
DEFAULT_KILL_GRACE_S = 2.0
DEFAULT_POLL_INTERVAL_S = 0.5
DEFAULT_PROBE_INTERVAL_S = 5.0

_UUID_RE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", re.IGNORECASE)
_MAX_TRACKED_SUBAGENTS = 64
_MAX_TRANSCRIPT_SCAN_BYTES = 2 * 1024 * 1024


def _extra_workspace_dirs(env: dict[str, str], cwd: Path) -> list[str]:
    """Return existing Specular/target directories outside cwd for --add-dir."""
    candidates = [
        env.get("SPECULAR_ROOT") or str(SPECULAR_ROOT),
        env.get("SPECULAR_TARGET_REPO_DIR", ""),
        env.get("SPECULAR_WORK_DIR", ""),
    ]
    resolved_cwd = cwd.resolve()
    dirs: list[str] = []
    seen: set[Path] = {resolved_cwd}
    for candidate in candidates:
        if not candidate:
            continue
        try:
            path = Path(candidate).expanduser().resolve()
        except OSError:
            continue
        if path.is_dir() and path not in seen:
            dirs.append(str(path))
            seen.add(path)
    return dirs


def _state_dir_path(env: Mapping[str, str]) -> Path:
    """Path to agy's state directory (~/.gemini/antigravity-cli) without creating it."""
    return Path(env.get("HOME") or Path.home()) / ".gemini" / "antigravity-cli"


def _sandbox_state_dir(env: dict[str, str]) -> Path:
    """agy's own state, which a launch writes under SPECULAR_SANDBOX=on.

    agy keeps its conversations (the ones --conversation resumes), transcripts,
    caches and logs in ~/.gemini/antigravity-cli and exits on a conversation it
    cannot save there. The rest of ~/.gemini, including agy's settings, skills,
    hooks and MCP configuration in config/, stays read-only. The directory is
    created first because srt ignores a write path that does not exist.
    """
    path = _state_dir_path(env)
    path.mkdir(parents=True, exist_ok=True)
    return path


def _env_float(env: Mapping[str, str], name: str, default: float) -> float:
    raw = env.get(name, "").strip()
    if not raw:
        return default
    try:
        value = float(raw)
    except ValueError:
        return default
    return value if value >= 0 else default


def _agy_is_terminal(record: object) -> bool:
    return isinstance(record, dict) and record.get("event") == "result" and isinstance(record.get("result"), dict)


def _agy_session_id(record: object) -> str | None:
    if not isinstance(record, dict):
        return None
    value: object | None = record.get("conversation_id")
    if not value:
        for key in ("result", "step_update"):
            nested = record.get(key)
            if isinstance(nested, dict) and nested.get("conversation_id"):
                value = nested.get("conversation_id")
                break
    return value if isinstance(value, str) and value else None


def _agy_tool_event(record: object) -> tuple[object, str, bool] | None:
    if not isinstance(record, dict) or record.get("event") != "step_update":
        return None
    update = record.get("step_update")
    if not isinstance(update, dict) or update.get("step_type") != "tool":
        return None
    state = update.get("state")
    if state not in {"ACTIVE", "DONE", "ERROR", "CANCELLED", "CANCELED"}:
        return None
    tool_name = update.get("tool_name")
    if not isinstance(tool_name, str) or not tool_name:
        tool_info = update.get("tool_info")
        if isinstance(tool_info, dict) and isinstance(tool_info.get("name"), str) and tool_info["name"]:
            tool_name = tool_info["name"]
        else:
            tool_name = "tool"
    step_index = update.get("step_index")
    key: object = step_index if step_index is not None else tool_name
    return (key, tool_name, state == "ACTIVE")


def _file_stamp(path: Path) -> tuple[int, int] | None:
    try:
        st = path.stat()
    except OSError:
        return None
    if not stat.S_ISREG(st.st_mode):
        return None
    return (st.st_mtime_ns, st.st_size)


def _live_owned_tlc_tasks(work_dir: Path | None, log_path: Path) -> bool:
    if work_dir is None:
        return False
    jobs_dir = work_dir / ".tlc-tasks" / "jobs"
    if not jobs_dir.is_dir():
        return False
    try:
        if __package__:
            from .. import tlc_tasks
        else:
            src_root = str(SPECULAR_ROOT / "src")
            if src_root not in sys.path:
                sys.path.insert(0, src_root)
            from specular import tlc_tasks
        return bool(tlc_tasks.live_owned_tasks(work_dir, log_path))
    except Exception:
        return False


class _AgyActivityProbe:
    """Multi-signal progress probe scoped to one agy invocation.

    Tracks:
    - this conversation's transcript.jsonl and tasks/*.log (plus any subagent
      conversations it spawned via invoke_subagent), which keep advancing even
      when agy's stream-json stdout is head-of-line blocked by a running task;
    - regular files in this turn's scoped workspace directory (the per-finding
      directory in Phase 4, or the phase output dirs in single-agent phases);
    - live managed TLC tasks owned by this invocation.
    """

    def __init__(self, env: Mapping[str, str], log_path: Path, initial_session_id: str | None = None) -> None:
        self._state_dir = _state_dir_path(env)
        self._log_path = log_path.resolve()
        self._initial_session_id = initial_session_id
        raw_work = env.get("SPECULAR_WORK_DIR", "").strip()
        raw_gate = env.get("SPECULAR_STOP_GATE_WORK_DIR", "").strip()
        self._work_dir = Path(raw_work).expanduser().resolve() if raw_work else None
        self._gate_dir = Path(raw_gate).expanduser().resolve() if raw_gate else self._work_dir
        self._ignored_names = {
            log_path.name,
            log_path.with_suffix(".activity.jsonl").name,
            log_path.with_suffix(".usage.json").name,
            log_path.with_suffix(".resume.json").name,
            log_path.with_suffix(".raw.json").name,
        }
        self._watched_dirs = self._build_watched_dirs()
        self._transcript_offset = 0
        self._subagent_ids: list[str] = []
        self._subagent_set: set[str] = set()

    def _build_watched_dirs(self) -> tuple[Path, ...]:
        dirs: list[Path] = []
        if self._gate_dir is not None:
            dirs.append(self._gate_dir)
        # In single-agent phases gate_dir == work_dir; watch TLC/trace outputs too.
        # In parallel Phase 4 turns gate_dir is per-finding, so skip shared work_dir
        # subtrees to avoid sibling workers masking a hung finding.
        if self._work_dir is not None and self._gate_dir == self._work_dir:
            dirs.append(self._work_dir / "spec" / "output")
            dirs.append(self._work_dir / "traces")
        return tuple(dict.fromkeys(dirs))

    def _discover_subagents(self, brain_root: Path, transcript: Path, root_session: str) -> None:
        if len(self._subagent_ids) >= _MAX_TRACKED_SUBAGENTS:
            return
        try:
            size = transcript.stat().st_size
            if size <= self._transcript_offset:
                return
            read_from = max(self._transcript_offset, size - _MAX_TRANSCRIPT_SCAN_BYTES)
            with transcript.open("rb") as fh:
                fh.seek(read_from)
                chunk = fh.read(_MAX_TRANSCRIPT_SCAN_BYTES)
            self._transcript_offset = read_from + len(chunk)
        except OSError:
            return
        text = chunk.decode("utf-8", errors="ignore")
        if "invoke_subagent" not in text and "conversationId" not in text:
            return
        for candidate in _UUID_RE.findall(text):
            if candidate == root_session or candidate in self._subagent_set:
                continue
            if (brain_root / candidate).is_dir():
                self._subagent_set.add(candidate)
                self._subagent_ids.append(candidate)
                if len(self._subagent_ids) >= _MAX_TRACKED_SUBAGENTS:
                    break

    def _conversation_stamps(self, brain_root: Path, conv_id: str) -> list[tuple[str, int, int]]:
        stamps: list[tuple[str, int, int]] = []
        sys_gen = brain_root / conv_id / ".system_generated"
        transcript = sys_gen / "logs" / "transcript.jsonl"
        stamp = _file_stamp(transcript)
        if stamp is not None:
            stamps.append((f"{conv_id}/transcript", stamp[0], stamp[1]))
        tasks_dir = sys_gen / "tasks"
        try:
            if tasks_dir.is_dir():
                for entry in sorted(tasks_dir.iterdir(), key=lambda p: p.name):
                    if not entry.name.endswith(".log"):
                        continue
                    task_stamp = _file_stamp(entry)
                    if task_stamp is not None:
                        stamps.append((f"{conv_id}/task/{entry.name}", task_stamp[0], task_stamp[1]))
        except OSError:
            pass
        return stamps

    def __call__(self, session_id: str | None) -> tuple[object, bool]:
        if _live_owned_tlc_tasks(self._work_dir, self._log_path):
            return ("tlc-live", True)
        stamps: list[tuple[str, int, int]] = []
        active_session = session_id or self._initial_session_id
        if active_session:
            brain_root = self._state_dir / "brain"
            if brain_root.is_dir():
                transcript = brain_root / active_session / ".system_generated" / "logs" / "transcript.jsonl"
                self._discover_subagents(brain_root, transcript, active_session)
                stamps.extend(self._conversation_stamps(brain_root, active_session))
                for sub_id in self._subagent_ids:
                    stamps.extend(self._conversation_stamps(brain_root, sub_id))
        for directory in self._watched_dirs:
            try:
                if not directory.is_dir():
                    continue
                for entry in sorted(directory.iterdir(), key=lambda p: p.name):
                    name = entry.name
                    if name.startswith(".") or name in self._ignored_names:
                        continue
                    file_stamp = _file_stamp(entry)
                    if file_stamp is not None:
                        stamps.append((f"{directory}/{name}", file_stamp[0], file_stamp[1]))
            except OSError:
                continue
        return (tuple(stamps), False)


def _build_watchdog(env: Mapping[str, str], log_path: Path, initial_session_id: str | None = None) -> WatchdogConfig:
    return WatchdogConfig(
        post_result_grace_s=_env_float(env, "SPECULAR_AGY_POST_RESULT_GRACE", DEFAULT_POST_RESULT_GRACE_S),
        eof_exit_grace_s=_env_float(env, "SPECULAR_AGY_EOF_EXIT_GRACE", DEFAULT_EOF_EXIT_GRACE_S),
        idle_timeout_s=_env_float(env, "SPECULAR_AGY_IDLE_TIMEOUT", DEFAULT_IDLE_TIMEOUT_S),
        tool_timeout_s=_env_float(env, "SPECULAR_AGY_TOOL_TIMEOUT", DEFAULT_TOOL_TIMEOUT_S),
        wall_timeout_s=_env_float(env, "SPECULAR_AGY_WALL_TIMEOUT", DEFAULT_WALL_TIMEOUT_S),
        poll_interval_s=_env_float(env, "SPECULAR_AGY_POLL_INTERVAL", DEFAULT_POLL_INTERVAL_S),
        kill_grace_s=_env_float(env, "SPECULAR_AGY_KILL_GRACE", DEFAULT_KILL_GRACE_S),
        probe_interval_s=_env_float(env, "SPECULAR_AGY_PROBE_INTERVAL", DEFAULT_PROBE_INTERVAL_S),
        activity_probe=_AgyActivityProbe(env, log_path, initial_session_id=initial_session_id),
        is_terminal=_agy_is_terminal,
        tool_event=_agy_tool_event,
        session_id_of=_agy_session_id,
    )


# The TLC task tools and context tools exist only for one run. agy has no flag that passes MCP
# servers to one invocation, and --settings rejects mcpServers, but every
# directory added with --add-dir is a customization root: agy loads the plugins
# in its .agents/plugins/ for that invocation only. Each invocation, including
# a resume, therefore gets a temporary plugin holding the run's servers, and
# concurrent runs do not interact. agy names a plugin's servers
# <plugin>_<server>, so the plugin name is fixed: a resumed conversation then
# finds the tools under the names it used before. Like the stop-gate plugin,
# it goes inside the working directory (_plugin_parent); the run's own TLC tool
# directory is preferred: Specular stops an interrupted agent with SIGKILL after
# a short grace period, before the adapter can remove the plugin, and a plugin
# left behind then stays inside the run directory.
PLUGIN_NAME = "specular"
# server name -> Specular's per-run MCP JSON variable
_MCP_SOURCES = {"specular_tlc": "SPECULAR_TLC_TOOL_JSON", "specular_context": "SPECULAR_CONTEXT_MCP_JSON"}
# Context-control phases (specular.context_control.CONTEXT_CONTROL_PHASES) get the context tools.
_CONTEXT_PHASES = {"incremental", "main"}


def _run_servers(env: dict[str, str]) -> dict[str, dict[str, object]]:
    """The Specular MCP server entries this run gets, from Specular's per-run JSON."""
    servers: dict[str, dict[str, object]] = {}
    for server, source in _MCP_SOURCES.items():
        if server == "specular_context" and env.get("SPECULAR_PHASE") not in _CONTEXT_PHASES:
            continue
        try:
            source_entry = json.loads(env.get(source) or "null")["mcpServers"][server]
            # Only the stdio fields: agy skips a server whose entry has fields of
            # other clients, such as Copilot CLI's "tools" list.
            entry = {key: source_entry[key] for key in ("command", "args", "env") if key in source_entry}
        except (ValueError, KeyError, TypeError):
            continue
        timeout = source_entry.get("timeout")
        if server == "specular_tlc" and isinstance(timeout, int):
            # agy ends an MCP tool call after 3 minutes unless the server sets
            # timeoutSeconds; give wait_tlc the client timeout Specular asks for.
            entry["timeoutSeconds"] = -(-timeout // 1000)
        servers[server] = entry
    return servers


def _plugin_location(env: dict[str, str]) -> Path:
    """The run's TLC tool directory when it exists, else the working directory."""
    config = env.get("SPECULAR_TLC_TOOL_CONFIG", "")
    if config and Path(config).parent.is_dir():
        return Path(config).parent.resolve()
    return Path.cwd()


def _write_plugin(root: Path, servers: dict[str, dict[str, object]]) -> None:
    """Write an agy plugin that provides ``servers`` into the customization root ``root``."""
    plugin = root / ".agents" / "plugins" / PLUGIN_NAME
    plugin.mkdir(parents=True)
    (plugin / "plugin.json").write_text(json.dumps({"name": PLUGIN_NAME}), encoding="utf-8")
    # The context server's entry carries the run's request token.
    fd = os.open(plugin / "mcp_config.json", os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as stream:
        json.dump({"mcpServers": servers}, stream, indent=2)


# The stop gate (src/specular/stop_gate.py) as an agy Stop hook. agy has no
# flag that passes hooks to one invocation, and --settings rejects "hooks", but
# it loads the plugins in .agents/plugins/ of every directory added with
# --add-dir, for that invocation only. Each launch therefore gets a temporary
# plugin holding the hook, and agy agents sharing a workspace do not share it.
STOP_GATE = Path(__file__).resolve().parents[1] / "stop_gate.py"
STOP_GATE_PLUGIN = "specular-stop-gate"


def _agy_cwd(env: dict[str, str]) -> str:
    """The working directory as agy names it: $PWD when it names the current
    directory, as Go's os.Getwd does, so a symlink in it stays unresolved."""
    pwd = env.get("PWD", "")
    if os.path.isabs(pwd):
        with contextlib.suppress(OSError):
            if os.path.samefile(pwd, "."):
                return os.path.normpath(pwd)
    return os.getcwd()


def _plugin_parent(env: dict[str, str], preferred: Path) -> Path:
    """Where a temporary plugin directory goes: inside the working directory.

    agy sorts its workspaces by path and runs shell commands in the first, so
    the directory goes inside the working directory, named the way agy names
    it, where it sorts after it: in ``preferred`` (a resolved path) when that is
    inside the working directory, else in the working directory itself.
    """
    cwd = Path.cwd()
    parent = Path(_agy_cwd(env))
    if preferred.is_relative_to(cwd):
        parent = parent / preferred.relative_to(cwd)
        parent.mkdir(parents=True, exist_ok=True)
    return parent


def _arm_stop_gate(env: dict[str, str]) -> Path | None:
    """Write the stop-gate plugin and return the directory to pass with --add-dir.

    The directory goes inside the working directory (_plugin_parent), in the
    gate's state directory when that is inside it. Returns None, and the launch
    runs without the gate, when the phase context is missing, SPECULAR_STOP_GATE
    is off, or the setup fails.
    """
    work_dir = env.get("SPECULAR_WORK_DIR", "")
    gate_work_dir = env.get("SPECULAR_STOP_GATE_WORK_DIR", "") or work_dir
    if not (
        work_dir
        and env.get("SPECULAR_PHASE")
        and switch_on("SPECULAR_STOP_GATE", env)
        and os.path.isdir(work_dir)
        and os.path.isdir(gate_work_dir)
    ):
        return None
    root: Path | None = None
    try:
        # Fresh fuse per agent run.
        subprocess.run([sys.executable, str(STOP_GATE), "reset", gate_work_dir], check=False)
        parent = _plugin_parent(env, Path(gate_work_dir).resolve() / ".stop-gate")
        root = Path(tempfile.mkdtemp(prefix=".agy-stop-gate-", dir=parent))
        plugin = root / ".agents" / "plugins" / STOP_GATE_PLUGIN
        plugin.mkdir(parents=True)
        (plugin / "plugin.json").write_text(json.dumps({"name": STOP_GATE_PLUGIN}) + "\n", encoding="utf-8")
        command = f"{shlex.quote(sys.executable)} {shlex.quote(str(STOP_GATE))} agy"
        hooks = {STOP_GATE_PLUGIN: {"Stop": [{"type": "command", "command": command, "timeout": 60}]}}
        (plugin / "hooks.json").write_text(json.dumps(hooks, indent=2) + "\n", encoding="utf-8")
        return root
    except OSError as exc:  # fail-open: a broken gate must never wedge the run
        if root is not None:
            shutil.rmtree(root, ignore_errors=True)
        print(f"agy adapter: stop-gate setup failed ({exc}); continuing without the gate", file=sys.stderr)
        return None


def _write_stream_json_prompt(options: AdapterOptions) -> Path:
    """Wrap the task prompt as a single NDJSON user event for agy stdin."""
    prompt_text = options.prompt_path.read_text(encoding="utf-8", errors="replace")
    if options.system_prompt_file is not None:
        system_text = options.system_prompt_file.read_text(encoding="utf-8", errors="replace").strip()
        if system_text and system_text not in prompt_text:
            prompt_text = f"{system_text}\n\n---\n\n{prompt_text}"

    payload = {"event": "user", "message": {"content": prompt_text}}
    fd, raw_path = tempfile.mkstemp(prefix="specular-agy-stdin-", suffix=".jsonl", text=True)
    stdin_path = Path(raw_path)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write(json.dumps(payload, ensure_ascii=False))
            stream.write("\n")
    except BaseException:
        with contextlib.suppress(OSError):
            os.close(fd)
        with contextlib.suppress(OSError):
            stdin_path.unlink()
        raise
    return stdin_path


def main(argv: list[str]) -> int:
    if len(argv) == 1 and argv[0] in {"--help", "-h"}:
        print(HELP)
        return 0
    try:
        options = parse_options(
            argv,
            adapter_name="agy",
            model_env="AGY_MODEL",
            effort_env="AGY_EFFORT",
            agy_project_env="AGY_PROJECT",
        )
    except AdapterArgumentError as exc:
        print(exc, file=sys.stderr)
        return 1

    try:
        session_id = read_session_id(
            options.resume_state,
            adapter="agy",
            cwd=os.getcwd(),
            model=options.model,
            effort=options.effort,
        )
    except ResumeStateError as exc:
        options.cleanup()
        print(f"agy adapter: {exc}", file=sys.stderr)
        return 1

    child_env = os.environ.copy()
    command = [
        "agy",
        "--input-format",
        "stream-json",
        "--output-format",
        "stream-json",
        "--dangerously-skip-permissions",
        "--disable-slash-commands",
        "--settings",
        json.dumps({"allowNonWorkspaceAccess": True}, separators=(",", ":")),
    ]
    if session_id is not None:
        command += ["--conversation", session_id]
    elif options.agy_project:
        command += ["--project", options.agy_project]
    if options.model:
        command += ["--model", options.model]
    if options.effort:
        command += ["--effort", options.effort]
    for directory in _extra_workspace_dirs(child_env, Path.cwd()):
        command += ["--add-dir", directory]
    gate_root = _arm_stop_gate(child_env)
    servers = _run_servers(child_env)
    plugin_root: Path | None = None
    try:
        if gate_root is not None:
            command += ["--add-dir", str(gate_root)]
        if servers:
            parent = _plugin_parent(child_env, _plugin_location(child_env))
            plugin_root = Path(tempfile.mkdtemp(prefix=".agy-plugin-", dir=parent))
            _write_plugin(plugin_root, servers)
            command += ["--add-dir", str(plugin_root)]
        if switch_on("SPECULAR_SANDBOX", child_env):
            try:
                state_dir = _sandbox_state_dir(child_env)
            except OSError as exc:
                options.cleanup()
                print(f"agy adapter: cannot prepare agy's state directory for the sandbox: {exc}", file=sys.stderr)
                return 1
            # agy runs its shell commands in a pseudo-terminal, which the macOS sandbox
            # otherwise denies ("failed to create PTY: operation not permitted").
            command = wrap_in_sandbox(
                command, child_env.get("SPECULAR_WORK_DIR") or os.getcwd(), write=[str(state_dir)], allow_pty=True
            )

        try:
            stdin_path = _write_stream_json_prompt(options)
        except OSError as exc:
            options.cleanup()
            print(f"agy adapter: failed to stage prompt: {exc}", file=sys.stderr)
            return 1

        stream_options = replace(options, prompt_path=stdin_path, temporary_prompt=True)
        watchdog = _build_watchdog(child_env, options.log_path, initial_session_id=session_id)
        try:
            return run_json_cli("agy", command, stream_options, child_env=child_env, watchdog=watchdog)
        finally:
            options.cleanup()
    finally:
        if gate_root is not None:
            shutil.rmtree(gate_root, ignore_errors=True)
        if plugin_root is not None:
            shutil.rmtree(plugin_root, ignore_errors=True)


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
