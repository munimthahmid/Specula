"""Adapter: pi.

Options:
  --prompt=...          Task prompt (mutually exclusive with --prompt-file)
  --prompt-file=FILE    Read prompt from file (mutually exclusive with --prompt)
  --max-turns=N         Accepted for launcher compatibility; ignored
  --claude-alias=NAME   Accepted for launcher compatibility; ignored
  --effort=LEVEL        Pi thinking level (default: PI_EFFORT)
  --model=NAME          Provider/model (default: PI_MODEL)
  --log=FILE            Log file path (required)
  --resume-state=PATH   Persist/resume the exact native Pi session
  --system-prompt-file=FILE
                        Append FILE to Pi's system prompt (--append-system-prompt)
  --background          Accepted; caller handles backgrounding
  --help                Show this help
"""

from __future__ import annotations

import hashlib
import os
import secrets
import shutil
import sys
from collections.abc import Callable
from functools import partial
from pathlib import Path

if __package__:
    from .utils.json_cli import AdapterArgumentError, parse_options, run_json_cli
    from .utils.resume import ResumeStateError, read_session_id
    from .utils.sandbox import wrap as wrap_in_sandbox
    from .utils.switches import on as switch_on
else:
    from utils.json_cli import (  # type: ignore[import-not-found, no-redef]
        AdapterArgumentError,
        parse_options,
        run_json_cli,
    )
    from utils.resume import ResumeStateError, read_session_id  # type: ignore[import-not-found, no-redef]
    from utils.sandbox import wrap as wrap_in_sandbox  # type: ignore[import-not-found, no-redef]
    from utils.switches import on as switch_on  # type: ignore[import-not-found, no-redef]

HELP = __doc__
SANDBOX_AGENT_DIR = "specular-sandbox"
SHARED_DIR = "shared"
# Files Pi locks before reading them. Hard links to them are in one directory all
# sandboxed runs share, so a login or token refresh reaches the user's file. Pi
# 1.5.1 and later lock the real path, so parallel runs take the same lock.
SHARED_FILES = frozenset({"auth.json", "models-store.json", "mcp-auth.json"})
SANDBOX_STATE = frozenset({"sessions", "crashes.json", "mcp.log", "mcp.log.1", "pi-debug.log", "tmp"})


def _agent_dir(env: dict[str, str]) -> Path:
    """Pi's agent directory, located the way Pi does."""
    value = env.get("PI_CODING_AGENT_DIR")
    if value:
        if value == "~" or value.startswith("~/"):
            value = os.path.join(env.get("HOME") or Path.home(), value[2:])
        return Path(os.path.abspath(value))
    return Path(env.get("HOME") or Path.home()) / ".pi" / "agent"


def _replace(path: Path, make: Callable[[Path], object]) -> None:
    """Atomically put what ``make`` creates at ``path``, replacing whatever is there."""
    temporary = path.with_name(f".{path.name}.{os.getpid()}.{secrets.token_hex(4)}")
    try:
        make(temporary)
        if path.is_dir() and not path.is_symlink():
            shutil.rmtree(path, ignore_errors=True)
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def _prepare_sandbox(env: dict[str, str], cwd: str) -> tuple[Path, Path]:
    """Build the agent directory sandboxed Pi uses in ``cwd``.

    Return it and the directory of the files all sandboxed runs share.

    Pi keeps its configuration and its state in one agent directory and takes a
    lock beside its credentials before reading them, so it cannot run with that
    directory read-only. Sandboxed runs use ``<agent
    directory>-specular-sandbox-<hash of the real agent directory and cwd>`` instead,
    so a run cannot change the sessions or files of runs in other directories, and
    an agent directory that is a symbolic link can be switched without keeping the
    old configuration. It is beside the agent directory because Pi resolves the
    relative paths in its settings from there. Every configuration entry there is a
    symbolic link to the user's, so Pi reads the same settings, models, extensions
    and skills but cannot change them; links are restored on each launch. The files
    Pi locks through their real path are links to hard links in
    ``specular-sandbox/shared`` inside the agent directory, the only other place a
    run may write: with a hard link per directory, parallel runs would take different
    locks and could spend the same single-use refresh token. Pi's sessions and logs
    stay in the sandbox directory.
    """
    named = _agent_dir(env)
    named.mkdir(parents=True, exist_ok=True)
    try:
        agent = named.resolve(strict=True)
    except RuntimeError as exc:  # A symbolic link loop before Python 3.13.
        raise OSError(str(exc)) from exc
    digest = hashlib.sha256(f"{agent}\0{os.path.realpath(cwd)}".encode()).hexdigest()[:12]
    sandbox = named.with_name(f"{named.name}-{SANDBOX_AGENT_DIR}-{digest}")
    shared = agent / SANDBOX_AGENT_DIR / SHARED_DIR
    for directory in (sandbox, shared):
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        if directory.is_symlink():  # Restoring links there would change another directory.
            raise OSError(f"{directory} is a symbolic link")
    for entry in agent.iterdir():
        name = entry.name
        skipped = name == SANDBOX_AGENT_DIR or name in SANDBOX_STATE or name in SHARED_FILES
        if not skipped and not name.endswith(".lock") and not _links_to(sandbox / name, entry):
            _replace(sandbox / name, partial(os.symlink, entry))
    for item in sandbox.iterdir():
        entry = agent / item.name
        if item.name not in SHARED_FILES and not os.path.lexists(entry) and _links_to(item, entry):
            item.unlink(missing_ok=True)
    for name in SHARED_FILES:
        try:
            source = (agent / name).resolve(strict=True)
        except FileNotFoundError:
            for path in (sandbox / name, shared / name):
                if path.is_dir() and not path.is_symlink():
                    shutil.rmtree(path, ignore_errors=True)
                path.unlink(missing_ok=True)
            continue
        except RuntimeError as exc:  # A symbolic link loop before Python 3.13.
            raise OSError(str(exc)) from exc
        if not _same_file(shared / name, source):
            _replace(shared / name, partial(os.link, source))
        if not _links_to(sandbox / name, shared / name):
            _replace(sandbox / name, partial(os.symlink, shared / name))
    return sandbox, shared


def _same_file(path: Path, other: Path) -> bool:
    try:
        return not path.is_symlink() and path.is_file() and os.path.samefile(path, other)
    except FileNotFoundError:
        return False


def _links_to(path: Path, target: Path) -> bool:
    try:
        return os.readlink(path) == str(target)
    except OSError:
        return False


def main(argv: list[str]) -> int:
    if len(argv) == 1 and argv[0] in {"--help", "-h"}:
        print(HELP)
        return 0
    try:
        options = parse_options(
            argv,
            adapter_name="pi",
            model_env="PI_MODEL",
            effort_env="PI_EFFORT",
        )
    except AdapterArgumentError as exc:
        print(exc, file=sys.stderr)
        return 1

    try:
        session_id = read_session_id(
            options.resume_state,
            adapter="pi",
            cwd=os.getcwd(),
            model=options.model,
            effort=options.effort,
        )
    except ResumeStateError as exc:
        options.cleanup()
        print(f"pi adapter: {exc}", file=sys.stderr)
        return 1

    command = ["pi", "--print", "--mode", "json"]
    if os.environ.get("SPECULAR_TLC_TOOL_EXTENSION"):
        command += ["--extension", os.environ["SPECULAR_TLC_TOOL_EXTENSION"]]
    # Context-control phases (specular.context_control.CONTEXT_CONTROL_PHASES) get the context tools.
    if os.environ.get("SPECULAR_PHASE") in {"incremental", "main"} and os.environ.get("SPECULAR_CONTEXT_REQUEST"):
        command += ["--extension", str(Path(__file__).resolve().parents[3] / "tools/context_control/pi-extension.js")]
    if options.resume_state is None:
        # Preserve the standalone adapter's historical ephemeral behavior.
        command.append("--no-session")
    elif session_id is not None:
        # Pi accepts either a session path or ID. The full ID captured from
        # this logical turn avoids its unsafe --continue/latest selection.
        command += ["--session", session_id]
    command.append("--approve")
    if options.model:
        command += ["--model", options.model]
    if options.effort:
        command += ["--thinking", options.effort]
    if options.system_prompt_file is not None:
        # Pi's documented `--append-system-prompt <text|path>` appends an existing
        # file's contents. Pi rebuilds its system prompt on every launch, including
        # `--session` resumes, so passing it each time keeps the rules after compaction.
        command += ["--append-system-prompt", str(options.system_prompt_file)]
    child_env = os.environ.copy()
    if switch_on("SPECULAR_SANDBOX", child_env):
        try:
            agent_dir, shared_dir = _prepare_sandbox(child_env, os.getcwd())
        except OSError as exc:
            options.cleanup()
            print(f"pi adapter: cannot prepare Pi's agent directory for the sandbox: {exc}", file=sys.stderr)
            return 1
        child_env["PI_CODING_AGENT_DIR"] = str(agent_dir)
        # Otherwise Pi takes sessionDir from the work dir's .pi/settings.json.
        child_env["PI_CODING_AGENT_SESSION_DIR"] = str(agent_dir / "sessions")
        work_dir = child_env.get("SPECULAR_WORK_DIR") or os.getcwd()
        # srt does not follow a symbolic link to a writable path.
        command = wrap_in_sandbox(command, work_dir, write=[os.path.realpath(agent_dir), str(shared_dir)])
    return run_json_cli("pi", command, options, child_env=child_env)


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
