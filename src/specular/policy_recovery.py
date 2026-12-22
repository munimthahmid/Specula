#!/usr/bin/env python3
"""Escalating recovery after a provider content-policy stop.

After each policy block, one logical agent turn takes the next step of a fixed
ladder: continue the same native session (up to ``SESSION_CONTINUATIONS``
times), compact that session and continue (up to ``SESSION_COMPACTIONS``
times), then start a fresh conversation from the workspace. A fresh
conversation restarts the ladder. From the second fresh conversation on, its
prompt carries one of the research-context notes under ``prompts/policy``.

Every step spends one unit of the ``--policy-retries`` budget, except a
compaction that fails before the agent starts: the turn then moves straight to
a fresh conversation on that unit. Recovery also stops early when two fresh
conversations in a row leave the workspace unchanged.

Run as a script, this module is the ``compact-then-run`` wrapper: it compacts
the native session recorded in a resume-state file and, only if compaction
completed, runs the adapter command given after ``--``.
"""

from __future__ import annotations

import enum
import fnmatch
import json
import os
import subprocess
import sys
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from specular import layout, progress
from specular.adapters.utils.policy import POLICY_BLOCKED_RC
from specular.adapters.utils.sandbox import runs_sandboxed
from specular.context_control import COMPACTION_AGENTS
from specular.prompts import render

SESSION_CONTINUATIONS = 5
SESSION_COMPACTIONS = 2
RESEARCH_CONTEXT_FIRST_CONVERSATION = 2
RESEARCH_CONTEXT_VARIANTS = 3
STALLED_CONVERSATION_LIMIT = 2
# Workspace files Specular itself rewrites; they never show agent progress.
SPECULAR_OWNED_FILES = ("index.md", "summary.md")
COMPACTION_RECEIPT_SUFFIX = ".policy-compaction.json"
COMPACTION_LOG_SUFFIX = ".policy-compaction.log"

CURSOR_FIELDS = (
    "policy_conversation",
    "policy_continuations",
    "policy_compactions",
    "policy_stalled",
)


class Step(enum.Enum):
    CONTINUE = "continue"
    COMPACT = "compact"
    FRESH = "fresh"


Snapshot = dict[str, tuple[int, int]]


@dataclass
class Ladder:
    """Position of one logical turn on the recovery ladder."""

    conversation: int = 0  # fresh conversations started by recovery; 0 = the original
    continuations: int = 0  # same-session continuations in the current conversation
    compactions: int = 0  # compaction steps in the current conversation
    stalled: int = 0  # consecutive fresh conversations that changed no workspace file
    fresh_pending: bool = False  # a fresh conversation has no native session yet
    # Workspace state when the current fresh conversation began. Process-local:
    # after a restart the conversation's progress is unknown and counts as made.
    baseline: Snapshot | None = field(default=None, repr=False, compare=False)

    @classmethod
    def from_cursor(cls, cursor: Mapping[str, Any] | object) -> Ladder:
        def number(key: str) -> int:
            value = getattr(cursor, key, None) if not isinstance(cursor, Mapping) else cursor.get(key)
            return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else 0

        pending = (
            getattr(cursor, "policy_fresh_pending", False)
            if not isinstance(cursor, Mapping)
            else cursor.get("policy_fresh_pending", False)
        )
        return cls(
            conversation=number("policy_conversation"),
            continuations=number("policy_continuations"),
            compactions=number("policy_compactions"),
            stalled=number("policy_stalled"),
            fresh_pending=pending is True,
        )

    def cursor(self) -> dict[str, int | bool]:
        return {
            "policy_conversation": self.conversation,
            "policy_continuations": self.continuations,
            "policy_compactions": self.compactions,
            "policy_stalled": self.stalled,
            "policy_fresh_pending": self.fresh_pending,
        }

    def plan(
        self,
        *,
        spent: int,
        budget: int,
        session: bool,
        can_compact: bool,
        snapshot: Callable[[], Snapshot],
    ) -> Step | None:
        """The next step after a policy block, or None when recovery ends.

        ``spent`` counts budget units already used by this logical turn.
        Leaving a fresh conversation records whether it changed the workspace.
        """
        if spent >= budget:
            return None
        if self.continuations < SESSION_CONTINUATIONS:
            return Step.CONTINUE
        if session and can_compact and self.compactions < SESSION_COMPACTIONS:
            return Step.COMPACT
        if self.conversation > 0:
            changed = True if self.baseline is None else snapshot() != self.baseline
            self.stalled = 0 if changed else self.stalled + 1
            if self.stalled >= STALLED_CONVERSATION_LIMIT:
                return None
        return Step.FRESH

    def stalled_out(self) -> bool:
        return self.stalled >= STALLED_CONVERSATION_LIMIT

    def begin(self, step: Step, baseline: Snapshot | None = None) -> None:
        if step is Step.CONTINUE:
            self.continuations += 1
        elif step is Step.COMPACT:
            self.compactions += 1
        else:
            self.conversation += 1
            self.continuations = 0
            self.compactions = 0
            self.fresh_pending = True
            self.baseline = baseline

    def compaction_failed(self) -> None:
        """A failed compaction is not retried in the same conversation."""
        self.compactions = SESSION_COMPACTIONS

    def research_context(self) -> str:
        """The research-context note for the current conversation, or ""."""
        if self.conversation < RESEARCH_CONTEXT_FIRST_CONVERSATION:
            return ""
        variant = (self.conversation - RESEARCH_CONTEXT_FIRST_CONVERSATION) % RESEARCH_CONTEXT_VARIANTS + 1
        return "\n\n" + render(f"policy/research-context-{variant}").strip() + "\n"

    def research_variant(self) -> int | None:
        if self.conversation < RESEARCH_CONTEXT_FIRST_CONVERSATION:
            return None
        return (self.conversation - RESEARCH_CONTEXT_FIRST_CONVERSATION) % RESEARCH_CONTEXT_VARIANTS + 1


def can_compact(adapter_name: str) -> bool:
    return adapter_name in COMPACTION_AGENTS and not runs_sandboxed(adapter_name)


def step_label(step: Step, ladder: Ladder) -> str:
    """How a launch line describes the step the ladder is about to take."""
    if step is Step.CONTINUE:
        return f"continuing the same session ({ladder.continuations + 1}/{SESSION_CONTINUATIONS})"
    if step is Step.COMPACT:
        return f"compacting the session before continuing ({ladder.compactions + 1}/{SESSION_COMPACTIONS})"
    label = f"starting fresh conversation {ladder.conversation + 1}"
    upcoming = Ladder(conversation=ladder.conversation + 1)
    variant = upcoming.research_variant()
    return label + (f" with research context {variant}" if variant is not None else "")


def compaction_receipt(log_file: Path) -> Path:
    """The pseudo path whose per-attempt archives hold compaction receipts."""
    return log_file.with_suffix(COMPACTION_RECEIPT_SUFFIX)


def compaction_log(log_file: Path) -> Path:
    return log_file.with_suffix(COMPACTION_LOG_SUFFIX)


def compaction_completed(receipt: Path) -> bool:
    try:
        document = json.loads(receipt.read_text())
    except (OSError, ValueError):
        return False
    return isinstance(document, dict) and document.get("status") == "completed"


def workspace_snapshot(roots: Sequence[Path], runtime_files: Iterable[Path]) -> Snapshot:
    """Agent-visible workspace files under ``roots``, keyed by root and path.

    Hidden paths, Specular's own runtime files, their per-attempt archives,
    and the human index/summary pages are excluded: none of them shows agent
    progress.
    """
    runtime = [Path(path) for path in runtime_files]
    snapshot: Snapshot = {}
    for index, root in enumerate(roots):
        patterns: list[str] = list(SPECULAR_OWNED_FILES)
        for path in runtime:
            try:
                relative = path.relative_to(root)
            except ValueError:
                continue
            patterns.append(relative.as_posix())
            archive = relative.with_name(f"{relative.stem}.attempt-*{relative.suffix}")
            patterns.append(archive.as_posix())
        for relative, stamp in progress.workspace_snapshot(root, set()).items():
            name = relative.as_posix()
            if any(fnmatch.fnmatchcase(name, pattern) for pattern in patterns):
                continue
            snapshot[f"{index}/{name}"] = stamp
    return snapshot


def compact_command(
    command: Sequence[str],
    *,
    adapter_name: str,
    resume_state: Path,
    receipt: Path,
    claude_alias: str,
    usage: Path,
    root: Path,
) -> list[str]:
    """Wrap an adapter command so it runs only after the session is compacted."""
    # Analysis-only installs have the compactor but no writable tool environment yet.
    tools = root / "tools" / "context_control"
    python = layout.runtime_root(root) / "tools/context_control/.venv/bin/python"
    return [
        sys.executable,
        str(Path(__file__).resolve()),
        "compact-then-run",
        f"--agent={adapter_name}",
        f"--resume-state={resume_state}",
        f"--receipt={receipt}",
        f"--claude-alias={claude_alias}",
        f"--usage={usage}",
        f"--compactor={tools / 'compact.py'}",
        f"--python={python if python.is_file() else sys.executable}",
        "--",
        *command,
    ]


def _write_receipt(path: Path, document: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.tmp")
    temporary.write_text(json.dumps(document, indent=2, sort_keys=True) + "\n")
    os.replace(temporary, path)


def _merge_usage(agent: str, usage: Path, resume_state: Path, receipt: dict[str, Any]) -> None:
    """Add the compaction's own usage to the invocation that followed it."""
    from specular.context_runner import compaction_usage, publish_usage
    from specular.resource_summary import UsageRecord, _parse_usage_file

    work = Path(os.environ.get("SPECULAR_WORK_DIR") or usage.parent)
    try:
        session_id = json.loads(resume_state.read_text()).get("session_id")
    except (OSError, ValueError, AttributeError):
        session_id = None
    record = _parse_usage_file(work, usage) if usage.is_file() else None
    records: list[UsageRecord | None] = [record]
    # Codex reports context size for a compaction, not billable usage.
    records.append(None if agent == "codex" else compaction_usage(agent, receipt))
    publish_usage(usage, agent, session_id if isinstance(session_id, str) else None, records)


def compact_then_run(argv: list[str]) -> int:
    if "--" not in argv:
        print("policy recovery: missing adapter command", file=sys.stderr)
        return 2
    split = argv.index("--")
    options = dict(arg[2:].split("=", 1) for arg in argv[:split] if arg.startswith("--") and "=" in arg)
    command = argv[split + 1 :]
    required = ("agent", "resume-state", "receipt", "usage", "compactor", "python")
    if not command or any(not options.get(key) for key in required):
        print("policy recovery: incomplete compact-then-run options", file=sys.stderr)
        return 2
    from specular.resumelib import inherited_run_lock_fds

    receipt = Path(options["receipt"])
    resume_state = Path(options["resume-state"])
    receipt.unlink(missing_ok=True)
    env = {**os.environ, "SPECULAR_PHASE": "context_compaction"}
    env.pop("SPECULAR_ACTIVITY_LOG", None)
    print(f"Context compaction after a policy stop: {options['agent']}", flush=True)
    try:
        with receipt.with_suffix(".log").open("w") as output:
            subprocess.call(
                [
                    options["python"],
                    options["compactor"],
                    str(resume_state),
                    str(receipt),
                    options.get("claude-alias", ""),
                ],
                env=env,
                stdout=output,
                stderr=subprocess.STDOUT,
                pass_fds=inherited_run_lock_fds(),
            )
    except OSError as exc:
        _write_receipt(receipt, {"status": "failed", "error": str(exc)})
    try:
        document = json.loads(receipt.read_text())
    except (OSError, ValueError):
        document = {"status": "failed", "error": "Native compactor returned no receipt"}
        _write_receipt(receipt, document)
    if not isinstance(document, dict):
        document = {"status": "failed", "error": "Native compactor returned an invalid receipt"}
        _write_receipt(receipt, document)
    status = document.get("status", "failed")
    if status != "completed":
        note = str(document.get("error") or "").replace("\n", " ")[:240]
        print(f"Context compaction {status}; the agent was not started" + (f" ({note})" if note else ""), flush=True)
        return POLICY_BLOCKED_RC
    print("Context compaction completed; continuing the same session.", flush=True)
    rc = subprocess.call(command, pass_fds=inherited_run_lock_fds())
    try:
        _merge_usage(options["agent"], Path(options["usage"]), resume_state, document)
    except (OSError, ValueError) as exc:
        print(f"WARNING: cannot record compaction usage: {exc}", file=sys.stderr)
    return rc


def main(argv: list[str]) -> int:
    if argv[:1] == ["compact-then-run"]:
        return compact_then_run(argv[1:])
    print("usage: policy_recovery.py compact-then-run [options] -- ADAPTER [args...]", file=sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
