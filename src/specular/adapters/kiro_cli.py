"""Adapter: kiro-cli (Kiro CLI).

Options:
  --prompt=...          Task prompt (mutually exclusive with --prompt-file)
  --prompt-file=FILE    Read prompt from file (mutually exclusive with --prompt)
  --max-turns=N         Accepted for launcher compatibility; ignored
  --claude-alias=NAME   Accepted for launcher compatibility; ignored
  --effort=LEVEL        Kiro reasoning effort, e.g. low, medium, high; the levels
                        depend on the model (default: KIRO_EFFORT)
  --model=NAME          Kiro model ID; list them with `kiro-cli chat --list-models`
                        (default: KIRO_MODEL)
  --log=FILE            Log file path (required)
  --resume-state=PATH   Persist/resume the exact native Kiro session
  --system-prompt-file=FILE
                        Prepend FILE to the prompt if not already included
  --background          Accepted; caller handles backgrounding
  --help                Show this help

Authenticate first with `kiro-cli login` or set KIRO_API_KEY.
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
import tempfile
from dataclasses import replace
from pathlib import Path

if __package__:
    from .utils.json_cli import AdapterArgumentError, AdapterOptions, parse_options, run_json_cli
    from .utils.resume import ResumeStateError, read_session_id
else:
    from utils.json_cli import (  # type: ignore[import-not-found, no-redef]
        AdapterArgumentError,
        AdapterOptions,
        parse_options,
        run_json_cli,
    )
    from utils.resume import ResumeStateError, read_session_id  # type: ignore[import-not-found, no-redef]

HELP = __doc__
# Oldest Kiro CLI build this adapter has been tested with. Older builds are
# still attempted; the adapter only warns.
MIN_TESTED_VERSION = "3.7.1"
_VERSION_RE = re.compile(r"^\s*kiro-cli\s+(\d+)\.(\d+)\.(\d+)\b")
_COMPACTION_GUIDANCE = (
    "To request optional context compaction, use this command:\n"
    '"$SPECULAR_CONTEXT_PYTHON" "$SPECULAR_ROOT/tools/context_control/request.py" "<handoff-path>"\n'
    "Replace <handoff-path> with the path to your saved Markdown handoff. Follow the returned yield instruction."
)


def supports_compaction(executable: str = "kiro-cli", *, warn_untested: bool = False) -> bool:
    """Only Kiro 3.12+ disables configured MCP servers in an untrusted ACP workspace."""
    try:
        result = subprocess.run([executable, "--version"], capture_output=True, text=True, timeout=15, check=False)
    except (OSError, subprocess.TimeoutExpired):
        return False  # a missing/hung CLI is reported by the real launch
    match = _VERSION_RE.search(result.stdout)
    minimum = _VERSION_RE.match(f"kiro-cli {MIN_TESTED_VERSION}")
    if result.returncode or match is None or minimum is None:
        return False
    version = tuple(map(int, match.groups()))
    if warn_untested and version < tuple(map(int, minimum.groups())):
        print(
            f"kiro-cli adapter: Kiro CLI {match.group(0)} is older than the oldest tested version "
            f"{MIN_TESTED_VERSION}; continuing",
            file=sys.stderr,
        )
    return version >= (3, 12, 0)


def _stage_prompt(options: AdapterOptions, *, can_compact: bool) -> AdapterOptions:
    """Prepend pinned rules and the optional shell bridge instructions to the prompt.

    Kiro takes its system prompt from an agent configuration, which Specular
    must not write into the analyzed workspace or the user's Kiro settings.
    """
    context_control = (
        can_compact
        and os.environ.get("SPECULAR_PHASE") in {"incremental", "main"}
        and os.environ.get("SPECULAR_CONTEXT_REQUEST")
        and os.environ.get("SPECULAR_CONTEXT_PYTHON")
        and os.environ.get("SPECULAR_ROOT")
    )
    if options.system_prompt_file is None and not context_control:
        return options
    prompt_text = options.prompt_path.read_text(encoding="utf-8", errors="replace")
    prefix = []
    if options.system_prompt_file is not None:
        system_text = options.system_prompt_file.read_text(encoding="utf-8", errors="replace").strip()
        if system_text and system_text not in prompt_text:
            prefix.append(system_text)
    if context_control and _COMPACTION_GUIDANCE not in prompt_text:
        prefix.append(_COMPACTION_GUIDANCE)
    if not prefix:
        return options
    fd, raw_path = tempfile.mkstemp(prefix="specular-kiro-cli-stdin-", suffix=".txt", text=True)
    staged = Path(raw_path)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write("\n\n---\n\n".join([*prefix, prompt_text]))
    except BaseException:
        staged.unlink(missing_ok=True)
        raise
    return replace(options, prompt_path=staged, temporary_prompt=True)


def main(argv: list[str]) -> int:
    if len(argv) == 1 and argv[0] in {"--help", "-h"}:
        print(HELP)
        return 0
    try:
        options = parse_options(
            argv,
            adapter_name="kiro-cli",
            model_env="KIRO_MODEL",
            effort_env="KIRO_EFFORT",
        )
    except AdapterArgumentError as exc:
        print(exc, file=sys.stderr)
        return 1

    try:
        session_id = read_session_id(
            options.resume_state,
            adapter="kiro-cli",
            cwd=os.getcwd(),
            model=options.model,
            effort=options.effort,
        )
    except ResumeStateError as exc:
        options.cleanup()
        print(f"kiro-cli adapter: {exc}", file=sys.stderr)
        return 1

    executable = "kiro-cli"
    can_compact = supports_compaction(executable, warn_untested=True)

    # --v3: the engine whose stream-json carries runError details; headless runs
    #   otherwise pick an engine from the other flags. stream-json implies --no-interactive.
    # --trust-all-tools: there is nobody to approve a tool call.
    # No --trust-workspace: it only skips an interactive prompt, which a headless run never shows.
    command = [
        executable,
        "chat",
        "--v3",
        "--no-interactive",
        "--trust-all-tools",
        "--output-format",
        "stream-json",
    ]
    if session_id is not None:
        # The exact session ID captured from this logical turn; never --resume,
        # which takes the newest session of the directory. Kiro refuses an
        # unknown ID with a runError, so a lost session is not silently replaced.
        command += ["--resume-id", session_id]
    if options.model:
        command += ["--model", options.model]
    if options.effort:
        command += ["--effort", options.effort]

    try:
        stream_options = _stage_prompt(options, can_compact=can_compact)
    except OSError as exc:
        options.cleanup()
        print(f"kiro-cli adapter: failed to stage prompt: {exc}", file=sys.stderr)
        return 1
    try:
        return run_json_cli("kiro-cli", command, stream_options, child_env=os.environ.copy())
    finally:
        options.cleanup()
        stream_options.cleanup()


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
