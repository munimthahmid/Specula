"""Adapter: opencode.

Options:
  --prompt=...          Task prompt (mutually exclusive with --prompt-file)
  --prompt-file=FILE    Read prompt from file (mutually exclusive with --prompt)
  --max-turns=N         Accepted for launcher compatibility; ignored
  --claude-alias=NAME   Accepted for launcher compatibility; ignored
  --effort=LEVEL        OpenCode variant (default: OPENCODE_EFFORT)
  --model=NAME          Provider/model (default: OPENCODE_MODEL)
  --log=FILE            Log file path (required)
  --resume-state=PATH   Persist/resume the exact native OpenCode session
  --system-prompt-file=FILE
                        Add FILE to OpenCode's system prompt (config `instructions`)
  --background          Accepted; caller handles backgrounding
  --help                Show this help
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

if __package__:
    from .utils.json_cli import AdapterArgumentError, parse_options, run_json_cli, workspace_roots
    from .utils.resume import ResumeStateError, read_session_id
    from .utils.sandbox import wrap as wrap_in_sandbox
    from .utils.switches import on as switch_on
else:
    from utils.json_cli import (  # type: ignore[import-not-found, no-redef]
        AdapterArgumentError,
        parse_options,
        run_json_cli,
        workspace_roots,
    )
    from utils.resume import ResumeStateError, read_session_id  # type: ignore[import-not-found, no-redef]
    from utils.sandbox import wrap as wrap_in_sandbox  # type: ignore[import-not-found, no-redef]
    from utils.switches import on as switch_on  # type: ignore[import-not-found, no-redef]

HELP = __doc__
SPECULAR_ROOT = Path(__file__).resolve().parents[3]
# What OpenCode 1 writes to a configuration directory without a .gitignore.
CONFIG_GITIGNORE = "\n".join(["node_modules", "package.json", "package-lock.json", "bun.lock", ".gitignore"])


def _opencode_dir(env: dict[str, str], xdg_variable: str, *default: str) -> Path:
    """OpenCode's directory under an XDG base directory, located the way OpenCode does."""
    base = env.get(xdg_variable) or os.path.join(env.get("HOME") or Path.home(), *default)
    return Path(os.path.abspath(os.path.join(base, "opencode")))


def _config_dirs(env: dict[str, str], cwd: Path) -> list[Path]:
    """The configuration directories in which OpenCode 1 writes a missing .gitignore.

    They are its global configuration directory, every ``.opencode`` directory
    from ``cwd`` up to the enclosing Git work tree (or ``/``) unless
    OPENCODE_DISABLE_PROJECT_CONFIG is set, ``~/.opencode`` and OPENCODE_CONFIG_DIR.
    """
    dirs = [_opencode_dir(env, "XDG_CONFIG_HOME", ".config")]
    if env.get("OPENCODE_DISABLE_PROJECT_CONFIG", "").lower() not in {"true", "1"}:
        stop = next((path for path in (cwd, *cwd.parents) if (path / ".git").exists()), None)
        for path in (cwd, *cwd.parents):
            dirs.append(path / ".opencode")
            if path == stop:
                break
    dirs.append(Path(env.get("HOME") or Path.home()) / ".opencode")
    if env.get("OPENCODE_CONFIG_DIR"):
        dirs.append(Path(os.path.abspath(env["OPENCODE_CONFIG_DIR"])))
    return list(dict.fromkeys(dirs))


def _prepare_sandbox(env: dict[str, str]) -> list[str]:
    """Prepare OpenCode's own state for SPECULAR_SANDBOX=on and return the paths it may write.

    OpenCode exits unless it can write its data directory (the session database
    that --session resumes, logs), its state directory (locks) and its cache
    directory (downloaded tools). An OPENCODE_DB outside the data directory is
    refused rather than opening its whole directory to writes. The configuration
    directories stay read-only but are created here, as OpenCode creates them
    at startup. The paths are created because srt ignores a write path that does
    not exist, and resolved because srt does not follow a symbolic link to a
    writable path.
    """
    data = _opencode_dir(env, "XDG_DATA_HOME", ".local", "share")
    writable = [
        data,
        _opencode_dir(env, "XDG_STATE_HOME", ".local", "state"),
        _opencode_dir(env, "XDG_CACHE_HOME", ".cache"),
    ]
    config = [_opencode_dir(env, "XDG_CONFIG_HOME", ".config")]
    if env.get("OPENCODE_CONFIG_DIR"):
        config.append(Path(os.path.abspath(env["OPENCODE_CONFIG_DIR"])))
    for path in [*writable, *config]:
        path.mkdir(parents=True, exist_ok=True)
    try:
        resolved = [path.resolve(strict=True) for path in writable]
        database = Path(os.path.join(data, env.get("OPENCODE_DB", ""))).resolve()
    except RuntimeError as exc:  # A symbolic link loop before Python 3.13.
        raise OSError(str(exc)) from exc
    if not database.is_relative_to(resolved[0]):
        raise OSError(f"OPENCODE_DB is outside {data}, the only place the sandbox lets OpenCode keep its database")
    return [str(path) for path in dict.fromkeys(resolved)]


def _opencode_major_version(work_dir: str, write: list[str]) -> int | None:
    try:
        result = subprocess.run(
            wrap_in_sandbox(["opencode", "--version"], work_dir, write=write),
            capture_output=True,
            text=True,
            timeout=10,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    match = re.search(r"(\d+)\.\d+\.\d+", result.stdout)
    return int(match.group(1)) if result.returncode == 0 and match else None


def _write_config_gitignores(env: dict[str, str], cwd: Path) -> None:
    """Write the .gitignore OpenCode 1 adds to its configuration directories.

    OpenCode 1 exits when it cannot write that file, and the sandbox keeps these
    directories read-only. OpenCode itself ignores a permission error here.
    """
    for directory in _config_dirs(env, cwd):
        gitignore = directory / ".gitignore"
        if directory.is_dir() and not gitignore.exists():
            with contextlib.suppress(OSError):
                gitignore.write_text(CONFIG_GITIGNORE, encoding="utf-8")


def _allow_external_directories(env: dict[str, str]) -> None:
    candidates = workspace_roots(env, SPECULAR_ROOT)
    directories: list[Path] = []
    seen: set[Path] = set()
    for candidate in candidates:
        if not candidate:
            continue
        try:
            path = Path(candidate).expanduser().resolve()
        except OSError:
            continue
        if path not in seen:
            directories.append(path)
            seen.add(path)
    if not directories:
        return

    raw_permission = env.get("OPENCODE_PERMISSION", "")
    if raw_permission:
        try:
            loaded = json.loads(raw_permission)
        except json.JSONDecodeError:
            # Preserve invalid native configuration so OpenCode reports it
            # instead of silently running with different permissions.
            return
        if isinstance(loaded, str) and loaded == "allow":
            return
        if isinstance(loaded, str) and loaded in {"ask", "deny"}:
            permission: dict[str, object] = {"*": loaded}
        elif isinstance(loaded, dict):
            permission = dict(loaded)
        else:
            return
    else:
        permission = {}

    external = permission.get("external_directory")
    if external == "allow":
        return
    native_rules = (
        dict(external)
        if isinstance(external, dict)
        else {"*": external}
        if isinstance(external, str) and external in {"ask", "deny"}
        else {}
    )
    generated_rules: dict[str, str] = {}
    for directory in directories:
        raw = str(directory)
        if raw not in native_rules:
            generated_rules[raw] = "allow"
        if f"{raw}/**" not in native_rules:
            generated_rules[f"{raw}/**"] = "allow"

    # OpenCode applies the last matching pattern.  Keep every native rule in
    # its original relative position, inserting Specular's paths after the
    # native catch-all (or before all native rules when there is no catch-all).
    # That lets the generated paths override only a default, while later native
    # path-specific denies/asks still win.
    rules: dict[str, object] = {}
    if "*" not in native_rules:
        rules.update(generated_rules)
    for pattern, action in native_rules.items():
        rules[pattern] = action
        if pattern == "*":
            rules.update(generated_rules)
    permission["external_directory"] = rules
    env["OPENCODE_PERMISSION"] = json.dumps(permission, separators=(",", ":"))


def _stage_system_prompt(env: dict[str, str], system_prompt_file: Path | None) -> Path | None:
    """Expose ``system_prompt_file`` through OpenCode's ``instructions`` config.

    OpenCode has no system-prompt flag. Its config ``instructions`` list (paths or
    globs) is read into the system prompt of every request, so the rules survive
    compaction and ``--session`` resumes; config layers concatenate the list, so
    user instruction files are kept. OpenCode globs each path's basename, so the
    file is copied under a fixed, metacharacter-free name into a private
    directory, which the caller removes after the CLI exits. Invalid native
    ``OPENCODE_CONFIG_CONTENT`` is left untouched for OpenCode to report.
    """
    if system_prompt_file is None:
        return None
    try:
        config = json.loads(env.get("OPENCODE_CONFIG_CONTENT") or "{}")
    except json.JSONDecodeError:
        return None
    instructions = config.get("instructions", []) if isinstance(config, dict) else None
    if not isinstance(config, dict) or not isinstance(instructions, list):
        return None
    directory = Path(tempfile.mkdtemp(prefix="specular-opencode-rules-"))
    try:
        copy = directory / "specular-rules.md"
        shutil.copyfile(system_prompt_file, copy)
    except BaseException:
        shutil.rmtree(directory, ignore_errors=True)
        raise
    config["instructions"] = [*instructions, str(copy)]
    env["OPENCODE_CONFIG_CONTENT"] = json.dumps(config)
    return directory


def main(argv: list[str]) -> int:
    if len(argv) == 1 and argv[0] in {"--help", "-h"}:
        print(HELP)
        return 0
    try:
        options = parse_options(
            argv,
            adapter_name="opencode",
            model_env="OPENCODE_MODEL",
            effort_env="OPENCODE_EFFORT",
        )
    except AdapterArgumentError as exc:
        print(exc, file=sys.stderr)
        return 1

    try:
        session_id = read_session_id(
            options.resume_state,
            adapter="opencode",
            cwd=os.getcwd(),
            model=options.model,
            effort=options.effort,
        )
    except ResumeStateError as exc:
        options.cleanup()
        print(f"opencode adapter: {exc}", file=sys.stderr)
        return 1

    # OpenCode auto-rejects permission prompts in non-interactive runs unless
    # this auto-approval flag is present.
    command = ["opencode", "run", "--format=json", "--thinking", "--dangerously-skip-permissions"]
    if session_id is not None:
        # A full stream-emitted ID is exact. Never use OpenCode's --continue,
        # whose "last session" resolution is unsafe under parallel runs.
        command += ["--session", session_id]
    if options.model:
        command += ["--model", options.model]
    if options.effort:
        command += ["--variant", options.effort]
    child_env = os.environ.copy()
    work_dir = child_env.get("SPECULAR_WORK_DIR") or os.getcwd()
    sandboxed = switch_on("SPECULAR_SANDBOX", child_env)
    sandbox_write: list[str] = []
    if sandboxed:
        try:
            sandbox_write = _prepare_sandbox(child_env)
        except OSError as exc:
            options.cleanup()
            print(
                f"opencode adapter: cannot prepare OpenCode's state directories for the sandbox: {exc}",
                file=sys.stderr,
            )
            return 1
        major_version = _opencode_major_version(work_dir, sandbox_write)
        if major_version is None:
            options.cleanup()
            print(
                "opencode adapter: cannot read the OpenCode version (opencode --version) in the sandbox",
                file=sys.stderr,
            )
            return 1
        if major_version < 2:
            _write_config_gitignores(child_env, Path.cwd())
        else:
            # Otherwise OpenCode 2 hands the run to its background service if one is running, outside the sandbox.
            command.insert(2, "--standalone")
    context_config = child_env.get("SPECULAR_CONTEXT_MCP_JSON")
    # Context-control phases (specular.context_control.CONTEXT_CONTROL_PHASES) get the context tools.
    if child_env.get("SPECULAR_PHASE") in {"incremental", "main"} and context_config:
        # Newer OpenCode releases renamed the non-interactive approval flag.
        try:
            help_result = subprocess.run(
                wrap_in_sandbox(["opencode", "run", "--help"], work_dir, write=sandbox_write),
                capture_output=True,
                text=True,
                timeout=10,
            )
            if help_result.returncode == 0 and "--auto" in help_result.stdout + help_result.stderr:
                command[command.index("--dangerously-skip-permissions")] = "--auto"
        except (OSError, subprocess.TimeoutExpired):
            pass  # Keep the existing adapter behavior if help is unavailable.
        entry = json.loads(context_config)["mcpServers"]["specular_context"]
        config = json.loads(child_env.get("OPENCODE_CONFIG_CONTENT") or "{}")
        config.setdefault("mcp", {})["specular_context"] = {
            "type": "local",
            "command": [entry["command"], *entry["args"]],
            "environment": entry["env"],
            "enabled": True,
        }
        child_env["OPENCODE_CONFIG_CONTENT"] = json.dumps(config)
    child_env["OPENCODE_FAKE_VCS"] = "git"
    if child_env.get("SPECULAR_TLC_TOOL_JSON"):
        entry = json.loads(child_env["SPECULAR_TLC_TOOL_JSON"])["mcpServers"]["specular_tlc"]
        config = json.loads(child_env.get("OPENCODE_CONFIG_CONTENT") or "{}")
        config.setdefault("mcp", {})["specular_tlc"] = {
            "type": "local",
            "command": [entry["command"], *entry["args"]],
            "environment": entry["env"],
            "enabled": True,
            "timeout": entry["timeout"],
        }
        child_env["OPENCODE_CONFIG_CONTENT"] = json.dumps(config)
    _allow_external_directories(child_env)
    staged: Path | None = None
    try:
        staged = _stage_system_prompt(child_env, options.system_prompt_file)
    except OSError as exc:
        # The rules still lead the task prompt; only the system-prompt copy is lost.
        print(f"opencode adapter: system prompt not staged ({exc}); continuing without it", file=sys.stderr)
    if sandboxed:
        command = wrap_in_sandbox(command, work_dir, write=sandbox_write)
    try:
        return run_json_cli("opencode", command, options, child_env=child_env, resumed_session_id=session_id)
    finally:
        if staged is not None:
            shutil.rmtree(staged, ignore_errors=True)


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
