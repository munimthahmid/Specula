"""Optional outer srt sandbox shared by the agent adapters."""

from __future__ import annotations

import os
import sys
from collections.abc import Iterable

from .switches import on as switch_on


def wrap(cmd: list[str], work_dir: str, *, write: Iterable[str] = (), allow_pty: bool = False) -> list[str]:
    """Optionally wrap the agent command in the outer srt sandbox (M1.3).

    Opt-in via ``SPECULAR_SANDBOX=on``; additive — when off/unset the command is
    returned byte-for-byte (legacy). One outer srt layer wraps the agent and every
    descendant it spawns (TLC / MCP / build); the agent's own approval bypass
    stays, so there is no nested second sandbox. Backend path is repo-relative but
    overridable via ``SPECULAR_SANDBOX_BACKEND`` (e.g. an installed layout).
    ``write`` adds paths the agent itself must write for this run; ``allow_pty``
    lets it open pseudo-terminals (macOS), for an agent whose shell tool needs one.
    """
    if not switch_on("SPECULAR_SANDBOX"):
        return cmd
    backend = os.environ.get("SPECULAR_SANDBOX_BACKEND") or os.path.normpath(
        os.path.join(
            os.path.dirname(os.path.abspath(__file__)),
            "..",
            "..",
            "..",
            "..",
            "scripts",
            "launch",
            "sandbox",
            "backend.mjs",
        )
    )
    workspace = work_dir or os.getcwd()
    wrapped = ["node", backend, "--workspace", workspace]
    config = os.environ.get("SPECULAR_SANDBOX_CONFIG", "")
    if config:
        wrapped += ["--config", config]
    for path in write:
        wrapped += ["--write", path]
    if allow_pty:
        wrapped.append("--allow-pty")
    return [*wrapped, "--", *cmd]


# The agents whose adapter runs them in the sandbox.
SUPPORTED_AGENTS = ("agy", "claude-code", "codex", "copilot-cli", "cursor-cli", "opencode", "pi")


def runs_sandboxed(agent: str) -> bool:
    """Whether ``agent``'s adapter runs it in the sandbox for this run."""
    return agent in SUPPORTED_AGENTS and switch_on("SPECULAR_SANDBOX")


def warn_unsupported(agents: Iterable[str]) -> None:
    """Warn about each agent that runs without the sandbox although ``SPECULAR_SANDBOX=on``."""
    if not switch_on("SPECULAR_SANDBOX"):
        return
    for agent in sorted(set(agents) - set(SUPPORTED_AGENTS)):
        print(
            f"WARNING: SPECULAR_SANDBOX=on, but agent '{agent}' does not support the sandbox; "
            f"running it without the sandbox (supported: {', '.join(SUPPORTED_AGENTS)})",
            file=sys.stderr,
        )
