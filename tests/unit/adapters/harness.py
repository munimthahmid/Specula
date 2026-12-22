"""Shared fake-CLI harness for the agent adapter tests in this folder.

The adapter tests pin the *command-construction contract*: given the
launcher-facing flags, what does each adapter invoke the underlying CLI with,
which flags map/skip, and how does argument validation behave. This is the
only coverage of that contract now that the characterization goldens are
gone: a wrong flag here silently breaks every agent call.

`AdapterCase` runs the real adapter as a subprocess with a fake `claude`/
`codex`/`copilot`/`opencode`/`pi`/`cursor-agent` on PATH that records the argv
(and, when asked, stdin + the exported CLAUDE_CONFIG_DIR + a session-env
marker) it observed; tests then assert on the recording. All adapters are
exercised through their shipped launch scripts.
"""

from __future__ import annotations

import contextlib
import fcntl
import json
import os
import signal
import stat
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from typing import TypedDict

REPO_ROOT = Path(__file__).resolve().parents[3]


CLAUDE_PY = REPO_ROOT / "src" / "specular" / "adapters" / "claude_code.py"


OPENCODE_SH = REPO_ROOT / "scripts" / "launch" / "adapters" / "opencode.sh"


PI_SH = REPO_ROOT / "scripts" / "launch" / "adapters" / "pi.sh"


CODEX_SH = REPO_ROOT / "scripts" / "launch" / "adapters" / "codex.sh"


COPILOT_SH = REPO_ROOT / "scripts" / "launch" / "adapters" / "copilot-cli.sh"


# A minimal well-formed claude result: the claude adapter parses this for
# .log/.usage.json. codex/copilot don't parse it, so any text is fine for them.
CLAUDE_JSON = {
    "result": "done",
    "total_cost_usd": 0.5,
    "num_turns": 3,
    "duration_ms": 1000,
    "stop_reason": "end_turn",
    "session_id": "",
    "usage": {},
    "modelUsage": {},
}


# env that would otherwise steer the adapters; popped so construction is
# deterministic regardless of the harness's ambient environment.
_VOLATILE = (
    "CLAUDE_CODE_DISABLE_BACKGROUND_TASKS",
    "CLAUDE_CONFIG_DIR",
    "CLAUDE_CODE_PROJECT_DIR_NAME",
    "CLAUDE_ALIAS",
    "CLAUDE_EFFORT",
    "CLAUDE_MODEL",
    "COPILOT_HOME",
    "COPILOT_MODEL",
    "CODEX_MODEL",
    "CODEX_EFFORT",
    "OPENCODE_MODEL",
    "OPENCODE_EFFORT",
    "OPENCODE_CONFIG",
    "OPENCODE_CONFIG_CONTENT",
    "OPENCODE_PERMISSION",
    "PI_MODEL",
    "PI_EFFORT",
    "CLAUDECODE",
    "CLAUDE_CODE_SSE_PORT",
    "CLAUDE_CODE_ENTRYPOINT",
    "SPECULAR_PHASE",
    "SPECULAR_WORK_DIR",
    "SPECULAR_STOP_GATE",
    "SPECULAR_STOP_GATE_WORK_DIR",
    "SPECULAR_SANDBOX",
    "SPECULAR_SANDBOX_BACKEND",
    "SPECULAR_SANDBOX_CONFIG",
    "SPECULAR_ACTIVITY_LOG",
    "SPECULAR_RESUME_STATE",
    "SPECULAR_RESUME_MODEL",
    "SPECULAR_RESUME_EFFORT",
    "CODEX_HOME",
    "CODEX_FEATURES_TEXT",
    "CODEX_FEATURES_EXIT",
    "ADAPTER_EXIT_CODE",
    "COPILOT_HELP_TEXT",
    "COPILOT_CUSTOM_INSTRUCTIONS_DIRS",
    "ADAPTER_INSTRUCTIONS_FILE",
    "ADAPTER_PI_SESSION_FIXTURE",
    "ADAPTER_PROVIDER_PID_FILE",
    "ADAPTER_READY_FILE",
    "ADAPTER_WAIT_SECONDS",
    "ADAPTER_LINGER_SECONDS",
    "SPECULAR_RUN_LOCK_FD",
)


class AdapterRun(TypedDict):
    returncode: int
    stdout: str
    stderr: str
    argv: list[str]
    configdir: str
    sessionenv: str
    modelenv: str
    effortenv: str
    vcsenv: str
    opencode_config: str
    opencode_permission: str
    resumeenv: str
    bgtasksenv: str
    cursor_mcp: str
    agy_mcp: str
    stdin: str | None
    base: Path


def failing_sink(case: unittest.TestCase) -> tuple[Path, int]:
    """A path that opens for writing but fails every write, on Linux and macOS alike: the write end of
    a pipe whose read end is closed, so writes fail with EPIPE. A child process needs the fd in pass_fds;
    without it, opening the path fails instead of writing to it."""
    read_fd, write_fd = os.pipe()
    os.close(read_fd)
    case.addCleanup(os.close, write_fd)
    return Path(f"/dev/fd/{write_fd}"), write_fd


class AdapterCase(unittest.TestCase):
    """A tmp sandbox with a fake underlying CLI on PATH that records what the
    adapter invoked it with."""

    def sandbox(self) -> Path:
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        return Path(d.name).resolve()

    def _write_fake(self, bindir: Path, name: str, fixture: Path, record_extra: bool) -> None:
        """A stub CLI that records its argv (and, when record_extra, the exported
        CLAUDE_CONFIG_DIR + CLAUDECODE it sees + its stdin) into side channels,
        then prints the fixture so the adapter's post-processing runs."""
        bindir.mkdir(parents=True, exist_ok=True)
        lines = [
            "#!/usr/bin/env bash",
        ]
        if name == "copilot":
            lines += [
                'if [[ "${1:-}" == "--help" ]]; then',
                '  printf "%s\\n" "${COPILOT_HELP_TEXT:-}"',
                "  exit 0",
                "fi",
                # System-prompt staging: the instruction dirs Copilot sees, plus
                # a copy of the last dir's AGENTS.md (it is removed on exit).
                'if [[ -n "${ADAPTER_INSTRUCTIONS_FILE:-}" ]]; then',
                '  printf "%s\\n" "${COPILOT_CUSTOM_INSTRUCTIONS_DIRS-<unset>}" > "$ADAPTER_INSTRUCTIONS_FILE"',
                '  last="${COPILOT_CUSTOM_INSTRUCTIONS_DIRS##*,}"',
                '  if [[ -f "$last/AGENTS.md" ]]; then cp "$last/AGENTS.md" "$ADAPTER_INSTRUCTIONS_FILE.copy"; fi',
                "fi",
            ]
        if name == "opencode":
            lines += [
                'if [[ "${1:-}" == "--version" ]]; then',
                '  printf "%s\\n" "${OPENCODE_VERSION_TEXT-1.14.48}"',
                '  exit "${OPENCODE_VERSION_EXIT:-0}"',
                "fi",
                # System-prompt staging: copy the last config `instructions` file
                # while it exists (the adapter removes it after the CLI exits).
                'if [[ -n "${ADAPTER_INSTRUCTIONS_FILE:-}" ]]; then',
                '  python3 -I -c "import json, os, shutil, sys; '
                "c = json.loads(os.environ.get('OPENCODE_CONFIG_CONTENT') or '{}'); "
                "p = (c.get('instructions') or [None])[-1]; "
                'p and shutil.copyfile(p, sys.argv[1])" "$ADAPTER_INSTRUCTIONS_FILE.copy"',
                "fi",
            ]
        if name == "cursor-agent":
            # The adapter never runs `mcp` subcommands; fail loudly if it does.
            lines += ['if [[ "${1:-}" == "mcp" ]]; then echo "unexpected cursor-agent mcp $*" >&2; exit 97; fi']
            # The MCP servers of the temporary plugin the adapter passes with --plugin-dir.
            lines.append(
                'plugin=""; prev=""; for arg in "$@"; do [[ "$prev" == "--plugin-dir" ]] && plugin="$arg"; prev="$arg"; done;'
                ' if [[ -n "$plugin" ]]; then cp "$plugin/mcp.json" "${ADAPTER_CURSOR_MCP_FILE:-/dev/null}"; fi;'
                ' [[ -d .cursor ]] && echo "workspace .cursor" >&2'
            )
        if name == "agy":
            # The MCP servers of the temporary plugin the adapter passes with --add-dir.
            lines.append(
                'prev=""; for arg in "$@"; do if [[ "$prev" == "--add-dir" ]]; then'
                ' f="$arg/.agents/plugins/specular/mcp_config.json";'
                ' [[ -f "$f" ]] && cp "$f" "${ADAPTER_AGY_MCP_FILE:-/dev/null}"; fi; prev="$arg"; done;'
                ' [[ -d .agents ]] && echo "workspace .agents" >&2'
            )
        if name == "codex":
            lines += [
                'if [[ "${1:-}" == "features" && "${2:-}" == "list" ]]; then',
                '  printf "%s\\n" "${CODEX_FEATURES_TEXT-code_mode under development false}"',
                '  exit "${CODEX_FEATURES_EXIT:-0}"',
                "fi",
            ]
        lines.append('printf "%s\\n" "$@" > "${ADAPTER_ARGV_FILE:-/dev/null}"')
        model_var = {
            "claude": "CLAUDE_MODEL",
            "codex": "CODEX_MODEL",
            "copilot": "COPILOT_MODEL",
            "opencode": "OPENCODE_MODEL",
            "pi": "PI_MODEL",
        }.get(name)
        effort_var = {
            "claude": "CLAUDE_EFFORT",
            "codex": "CODEX_EFFORT",
            "opencode": "OPENCODE_EFFORT",
            "pi": "PI_EFFORT",
        }.get(name)
        if model_var:
            lines.append(f'printf "%s\\n" "${{{model_var}-<unset>}}" > "${{ADAPTER_MODEL_ENV_FILE:-/dev/null}}"')
        if effort_var:
            lines.append(f'printf "%s\\n" "${{{effort_var}-<unset>}}" > "${{ADAPTER_EFFORT_ENV_FILE:-/dev/null}}"')
        lines.append(
            'printf "%s|%s|%s\\n" "${SPECULAR_RESUME_STATE-<unset>}" '
            '"${SPECULAR_RESUME_MODEL-<unset>}" "${SPECULAR_RESUME_EFFORT-<unset>}" '
            '> "${ADAPTER_RESUME_ENV_FILE:-/dev/null}"'
        )
        if name == "claude":
            lines.append(
                'printf "%s\\n" "${CLAUDE_CODE_DISABLE_BACKGROUND_TASKS-<unset>}" '
                '> "${ADAPTER_BG_TASKS_ENV_FILE:-/dev/null}"'
            )
        if name == "opencode":
            lines.append('printf "%s\\n" "${OPENCODE_FAKE_VCS-<unset>}" > "${ADAPTER_VCS_ENV_FILE:-/dev/null}"')
            lines.append('printf "%s\\n" "${OPENCODE_CONFIG-<unset>}" > "${ADAPTER_CONFIGDIR_FILE:-/dev/null}"')
            lines.append(
                'printf "%s\\n" "${OPENCODE_PERMISSION-<unset>}" > "${ADAPTER_OPENCODE_PERMISSION_FILE:-/dev/null}"'
            )
            lines.append(
                'if [[ -n "${OPENCODE_CONFIG:-}" && -f "$OPENCODE_CONFIG" ]]; then '
                'cat "$OPENCODE_CONFIG" > "${ADAPTER_OPENCODE_CONFIG_FILE:-/dev/null}"; fi'
            )
            lines.append(
                'if [[ -n "${OPENCODE_CONFIG_CONTENT:-}" ]]; then '
                'printf "%s" "$OPENCODE_CONFIG_CONTENT" > "${ADAPTER_OPENCODE_CONFIG_FILE:-/dev/null}"; fi'
            )
        if record_extra:
            if name != "opencode":
                lines.append('printf "%s\\n" "${CLAUDE_CONFIG_DIR:-<unset>}" > "${ADAPTER_CONFIGDIR_FILE:-/dev/null}"')
            lines += [
                'printf "%s\\n" "${CLAUDECODE:-<unset>}" > "${ADAPTER_SESSIONENV_FILE:-/dev/null}"',
                'cat > "${ADAPTER_STDIN_FILE:-/dev/null}"',
            ]
        if name == "pi":
            lines += [
                'printf "%s\\n" "${PI_CODING_AGENT_DIR-<unset>}" "${PI_CODING_AGENT_SESSION_DIR-<unset>}"'
                ' > "${ADAPTER_PI_DIRS_FILE:-/dev/null}"',
                'if [[ -n "${ADAPTER_PI_SESSION_FIXTURE:-}" ]]; then',
                '  mkdir -p "$TMPDIR/pi-subagent-session-test/run-0"',
                '  cp "$ADAPTER_PI_SESSION_FIXTURE" "$TMPDIR/pi-subagent-session-test/run-0/session.jsonl"',
                "fi",
            ]
        lines.append(
            'if [[ -n "${ADAPTER_PROVIDER_PID_FILE:-}" ]]; then printf "%s\\n" "$$" > "$ADAPTER_PROVIDER_PID_FILE"; fi'
        )
        lines += [
            'if [[ -n "${ADAPTER_READY_FILE:-}" ]]; then',
            '  printf "ready\\n" > "$ADAPTER_READY_FILE"',
            '  sleep "${ADAPTER_WAIT_SECONDS:-30}"',
            "fi",
        ]
        lines.append(f"cat {json.dumps(str(fixture))}")
        # Keep working after the output, as one process, so only stopping it ends the stream.
        lines.append('if [[ -n "${ADAPTER_LINGER_SECONDS:-}" ]]; then exec sleep "$ADAPTER_LINGER_SECONDS"; fi')
        lines.append('exit "${ADAPTER_EXIT_CODE:-0}"')
        stub = bindir / name
        stub.write_text("\n".join(lines) + "\n")
        stub.chmod(stub.stat().st_mode | stat.S_IEXEC | stat.S_IXGRP | stat.S_IXOTH)

    def assert_log_tail_reported(self, r: AdapterRun, agent: str, log: Path) -> list[str]:
        """The report on stderr is the last ten non-blank lines of the log; return them."""
        logged = [" ".join(line.split()) for line in log.read_text().splitlines() if line.strip()]
        shown = logged[-10:]
        report = [f"CLI exited with status {r['returncode']}; last lines of {log}:", *(f"| {line}" for line in shown)]
        self.assertIn("".join(f"{agent} adapter: {line}\n" for line in report), r["stderr"])
        self.assertEqual(r["stderr"].count(f"{agent} adapter: | "), len(shown))
        return shown

    def run_adapter(
        self,
        cmd: list[str],
        flags: list[str],
        *,
        fake_name: str,
        fixture_text: str | bytes,
        env_extra: dict[str, str] | None = None,
        with_fake: bool = True,
        record_extra: bool = False,
        timeout: float | None = None,
        run_dir: Path | None = None,
        pass_fds: tuple[int, ...] = (),
    ) -> AdapterRun:
        base = run_dir or self.sandbox()
        bindir = base / "bin"
        fixture = base / "fixture.txt"
        if isinstance(fixture_text, bytes):
            fixture.write_bytes(fixture_text)
        else:
            fixture.write_text(fixture_text)
        record = {
            "ADAPTER_ARGV_FILE": base / "argv.txt",
            "ADAPTER_CONFIGDIR_FILE": base / "configdir.txt",
            "ADAPTER_SESSIONENV_FILE": base / "sessionenv.txt",
            "ADAPTER_MODEL_ENV_FILE": base / "modelenv.txt",
            "ADAPTER_EFFORT_ENV_FILE": base / "effortenv.txt",
            "ADAPTER_VCS_ENV_FILE": base / "vcsenv.txt",
            "ADAPTER_OPENCODE_CONFIG_FILE": base / "opencode_config.json",
            "ADAPTER_OPENCODE_PERMISSION_FILE": base / "opencode_permission.json",
            "ADAPTER_RESUME_ENV_FILE": base / "resumeenv.txt",
            "ADAPTER_BG_TASKS_ENV_FILE": base / "bgtasksenv.txt",
            "ADAPTER_CURSOR_MCP_FILE": base / "cursor_mcp.json",
            "ADAPTER_AGY_MCP_FILE": base / "agy_mcp.json",
            "ADAPTER_STDIN_FILE": base / "stdin.txt",
        }
        env = {k: v for k, v in os.environ.items() if k not in _VOLATILE}
        env["HOME"] = str(base)
        if with_fake:
            self._write_fake(bindir, fake_name, fixture, record_extra)
            env["PATH"] = f"{bindir}:/usr/bin:/bin"
        else:
            env["PATH"] = "/usr/bin:/bin"
        env.update({k: str(v) for k, v in record.items()})
        env.update(env_extra or {})
        proc = subprocess.run(
            cmd + flags, cwd=str(base), env=env, capture_output=True, text=True, timeout=timeout, pass_fds=pass_fds
        )

        def read(p: Path) -> str | None:
            return p.read_text() if p.exists() else None

        return {
            "returncode": proc.returncode,
            "stdout": proc.stdout,
            "stderr": proc.stderr,
            "argv": (read(record["ADAPTER_ARGV_FILE"]) or "").splitlines(),
            "configdir": (read(record["ADAPTER_CONFIGDIR_FILE"]) or "").strip(),
            "sessionenv": (read(record["ADAPTER_SESSIONENV_FILE"]) or "").strip(),
            "modelenv": (read(record["ADAPTER_MODEL_ENV_FILE"]) or "").strip(),
            "effortenv": (read(record["ADAPTER_EFFORT_ENV_FILE"]) or "").strip(),
            "vcsenv": (read(record["ADAPTER_VCS_ENV_FILE"]) or "").strip(),
            "opencode_config": read(record["ADAPTER_OPENCODE_CONFIG_FILE"]) or "",
            "opencode_permission": (read(record["ADAPTER_OPENCODE_PERMISSION_FILE"]) or "").strip(),
            "resumeenv": (read(record["ADAPTER_RESUME_ENV_FILE"]) or "").strip(),
            "bgtasksenv": (read(record["ADAPTER_BG_TASKS_ENV_FILE"]) or "").strip(),
            "cursor_mcp": read(record["ADAPTER_CURSOR_MCP_FILE"]) or "",
            "agy_mcp": read(record["ADAPTER_AGY_MCP_FILE"]) or "",
            "stdin": read(record["ADAPTER_STDIN_FILE"]),
            "base": base,
        }

    def unwritable_log(self, base: Path) -> Path:
        """A log path that cannot be created, even by root: its parent is a regular file."""
        parent = base / "not-a-directory"
        parent.write_text("")
        return parent / "out.log"

    def with_prompt_file(self, base: Path, text: str = "the prompt\n") -> str:
        p = base / "prompt.md"
        p.write_text(text)
        return f"--prompt-file={p}"

    def assert_provider_keeps_run_lock(
        self,
        base: Path,
        cmd: list[str],
        flags: list[str],
        *,
        fake_name: str,
        fixture_text: str,
    ) -> None:
        bindir = base / "bin"
        fixture = base / "fixture.txt"
        fixture.write_text(fixture_text)
        self._write_fake(bindir, fake_name, fixture, record_extra=False)
        ready = base / "provider.ready"
        provider_pid_file = base / "provider.pid"
        lock_path = base / "run.lock"
        owner_fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
        owner_closed = False
        probe_fd: int | None = None
        adapter: subprocess.Popen[str] | None = None

        try:
            fcntl.flock(owner_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            env = {key: value for key, value in os.environ.items() if key not in _VOLATILE}
            env.update(
                {
                    "HOME": str(base),
                    "PATH": f"{bindir}:/usr/bin:/bin",
                    "SPECULAR_RUN_LOCK_FD": str(owner_fd),
                    "ADAPTER_PROVIDER_PID_FILE": str(provider_pid_file),
                    "ADAPTER_READY_FILE": str(ready),
                    "ADAPTER_WAIT_SECONDS": "30",
                }
            )
            adapter = subprocess.Popen(
                [*cmd, *flags],
                cwd=base,
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                pass_fds=(owner_fd,),
                start_new_session=True,
            )

            deadline = time.monotonic() + 5
            while not ready.is_file() and adapter.poll() is None and time.monotonic() < deadline:
                time.sleep(0.01)
            self.assertTrue(ready.is_file(), "fake provider did not become ready")
            provider_pid = int(provider_pid_file.read_text().strip())

            os.kill(adapter.pid, signal.SIGKILL)
            adapter.wait(timeout=5)
            self.assertEqual(adapter.returncode, -signal.SIGKILL)
            os.close(owner_fd)
            owner_closed = True

            os.kill(provider_pid, 0)
            probe_fd = os.open(lock_path, os.O_RDWR)
            with self.assertRaises(BlockingIOError):
                fcntl.flock(probe_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)

            os.killpg(adapter.pid, signal.SIGKILL)
            acquired = False
            deadline = time.monotonic() + 5
            while not acquired and time.monotonic() < deadline:
                try:
                    fcntl.flock(probe_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    acquired = True
                except BlockingIOError:
                    time.sleep(0.01)
            self.assertTrue(acquired, "provider process group did not release the run lock")
        finally:
            if adapter is not None:
                with contextlib.suppress(ProcessLookupError, PermissionError):
                    os.killpg(adapter.pid, signal.SIGKILL)
                if adapter.poll() is None:
                    with contextlib.suppress(subprocess.TimeoutExpired):
                        adapter.wait(timeout=5)
                if adapter.stdout is not None:
                    adapter.stdout.close()
                if adapter.stderr is not None:
                    adapter.stderr.close()
            if not owner_closed:
                os.close(owner_fd)
            if probe_fd is not None:
                os.close(probe_fd)
