#!/usr/bin/env bash
# Adapter: codex
# Capabilities: max-turns, model-select, effort-select, auto-approve, background, stop-gate, resume
#
# Unified interface for invoking Codex CLI.
#
# Usage:
#   scripts/launch/adapters/codex.sh [options]
#
# Options:
#   --prompt "..."         Task prompt (mutually exclusive with --prompt-file)
#   --prompt-file file.md  Read prompt from file (mutually exclusive with --prompt)
#   --max-turns N          Max iterations, 0=unlimited (required) (Not currently supported with Codex, https://github.com/openai/codex/issues/12336)
#   --log output.log       Log file path (required)
#   --background           Run in background, print PID to stdout (default: foreground)
#   --claude-alias NAME    Accepted for launcher compatibility; ignored.
#   --model NAME           Model to use; passed to codex as -m. Env: CODEX_MODEL.
#                          Empty -> codex config.toml default.
#   --effort LEVEL         Reasoning effort (e.g. minimal|low|medium|high|ultra);
#                          passed as -c model_reasoning_effort. Env: CODEX_EFFORT.
#                          Empty -> codex config.toml default.
#   --codex-profile NAME   Codex config profile; passed as -p. The file
#                          $CODEX_HOME/NAME.config.toml must exist (Codex itself
#                          silently ignores a missing one). No env fallback.
#   --resume-state PATH    Persist the exact Codex session ID and resume it when
#                          the state already contains one. Never selects --last.
#   --system-prompt-file F Pass F's text as Codex developer_instructions (skipped
#                          when config.toml or the --codex-profile file sets its
#                          own developer_instructions).
#   --help                 Show this help

set -euo pipefail

if [[ -n "${SPECULAR_PYTHON:-}" ]]; then
  python3() { "$SPECULAR_PYTHON" -I "$@"; }
fi

PROMPT=""
PROMPT_FILE=""
MAX_TURNS=""
LOG_FILE=""
BACKGROUND=false
CLAUDE_ALIAS=""
RESUME_STATE=""
RESUME_STATE_SET=false
CODEX_PROFILE=""
CODEX_PROFILE_SET=false
codex_profile_file=""
system_prompt_file=""
system_prompt_file_set=false
# Read adapter-specific environment defaults before parsing so an explicit
# empty flag can still win and clear them.
EFFORT="${CODEX_EFFORT:-}"
MODEL="${CODEX_MODEL:-}"
POLICY_BLOCKED_RC=76  # Keep in sync with src/specular/adapters/utils/policy.py.
PLAIN_POLICY_DIAGNOSTIC_RC=77  # Internal event-stream candidate; never returned to the runner.
TRANSIENT_FAILURE_RC=74  # Keep in sync with src/specular/adapters/utils/transient.py.
AUTH_REFRESH_FAILURE_RC=72  # Keep in sync with src/specular/adapters/utils/transient.py.
PLAIN_TRANSIENT_DIAGNOSTIC_RC=78  # Internal event-stream candidate; never returned to the runner.
SESSION_CHANGED_RC=79  # The CLI continued another session; keep in sync with src/specular/adapters/utils/resume.py.
RESUME_STATE_ERROR_RC=80  # Internal event-stream integrity failure; never returned to the runner. Keep in sync with resume.py.
STALL_TIMEOUT_RC=81  # Adapter watchdog stall contract; never a native passthrough. Keep in sync with transient.py.

for arg in "$@"; do
  case "$arg" in
    --prompt=*)      PROMPT="${arg#*=}" ;;
    --prompt-file=*) PROMPT_FILE="${arg#*=}" ;;
    --max-turns=*)   MAX_TURNS="${arg#*=}" ;;
    --log=*)         LOG_FILE="${arg#*=}" ;;
    --background)    BACKGROUND=true ;;
    --claude-alias=*) CLAUDE_ALIAS="${arg#*=}" ;;
    --effort=*)      EFFORT="${arg#*=}" ;;
    --model=*)       MODEL="${arg#*=}" ;;
    --codex-profile=*) CODEX_PROFILE="${arg#*=}"; CODEX_PROFILE_SET=true ;;
    --resume-state=*) RESUME_STATE="${arg#*=}"; RESUME_STATE_SET=true ;;
    --system-prompt-file=*) system_prompt_file="${arg#*=}"; system_prompt_file_set=true ;;
    --help|-h)
      sed -n '2,/^$/{ s/^# //; s/^#//; p; }' "$0"
      exit 0
      ;;
    *) echo "codex adapter: unknown option: $arg" >&2; exit 1 ;;
  esac
done

# The resolved values are carried by argv below.  Do not leak the wrapper's
# fallback variables into Codex itself: an explicit `--model=` / `--effort=`
# must genuinely return to config.toml defaults.
unset CODEX_MODEL CODEX_EFFORT
unset SPECULAR_RESUME_STATE SPECULAR_RESUME_MODEL SPECULAR_RESUME_EFFORT
[[ "$EFFORT" == default ]] && EFFORT=""  # an explicit reset: pass no effort, as in the Claude Code adapter

# ── Validate arguments ──

if [[ -n "$PROMPT" && -n "$PROMPT_FILE" ]]; then
  echo "codex adapter: --prompt and --prompt-file are mutually exclusive" >&2
  exit 1
fi

if [[ -z "$PROMPT" && -z "$PROMPT_FILE" ]]; then
  echo "codex adapter: one of --prompt or --prompt-file is required" >&2
  exit 1
fi

if [[ -z "$MAX_TURNS" ]]; then
  echo "codex adapter: --max-turns is required" >&2
  exit 1
fi

if [[ -z "$LOG_FILE" ]]; then
  echo "codex adapter: --log is required" >&2
  exit 1
fi

if [[ "$RESUME_STATE_SET" == true && -z "$RESUME_STATE" ]]; then
  echo "codex adapter: --resume-state requires a path" >&2
  exit 1
fi

if [[ -n "$RESUME_STATE" && -d "$RESUME_STATE" ]]; then
  echo "codex adapter: --resume-state must be a file path: $RESUME_STATE" >&2
  exit 1
fi

if [[ "$system_prompt_file_set" == true && -z "$system_prompt_file" ]]; then
  echo "codex adapter: --system-prompt-file requires a path" >&2
  exit 1
fi

if [[ -n "$system_prompt_file" && ! -f "$system_prompt_file" ]]; then
  echo "codex adapter: system prompt file not found: $system_prompt_file" >&2
  exit 1
fi

if [[ "$CODEX_PROFILE_SET" == true ]]; then
  if [[ -z "$CODEX_PROFILE" || "$CODEX_PROFILE" == */* || "$CODEX_PROFILE" == "." || "$CODEX_PROFILE" == ".." ]]; then
    echo "codex adapter: --codex-profile requires a profile name" >&2
    exit 1
  fi
  # Codex falls back to the base config when the profile file is missing, which
  # would silently run the wrong model/provider.
  codex_profile_file="${CODEX_HOME:-$HOME/.codex}/$CODEX_PROFILE.config.toml"
  if [[ ! -f "$codex_profile_file" ]]; then
    echo "codex adapter: Codex profile file not found: $codex_profile_file" >&2
    exit 1
  fi
fi

# ── Resolve prompt ──

if [[ -n "$PROMPT_FILE" ]]; then
  if [[ ! -f "$PROMPT_FILE" ]]; then
    echo "codex adapter: prompt file not found: $PROMPT_FILE" >&2
    exit 1
  fi
  PROMPT="$(cat "$PROMPT_FILE")"
fi

ADAPTER_DIR="$(cd -P "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SPECULAR_SRC="$ADAPTER_DIR/../../../src"
python3 -I "$SPECULAR_SRC/specular/adapters/utils/switches.py" || exit 1
RESUME_CWD="$(pwd -P)"
RESUME_SESSION_ID=""

read_resume_session_id() {
  local -a profile_arg=()
  [[ -n "$CODEX_PROFILE" ]] && profile_arg=("$CODEX_PROFILE")
  python3 -I "$SPECULAR_SRC/specular/adapters/utils/resume.py" read \
    "$RESUME_STATE" codex "$RESUME_CWD" "$MODEL" "$EFFORT" ${profile_arg[@]+"${profile_arg[@]}"}
}

if [[ -n "$RESUME_STATE" ]]; then
  if ! RESUME_SESSION_ID="$(read_resume_session_id)"; then
    echo "codex adapter: invalid or incompatible resume state: $RESUME_STATE" >&2
    exit 1
  fi
fi

# ── Run ──
#
# Note: Codex CLI currently does not expose a direct --max-turns flag for `exec`.
# We keep this option for adapter parity and rely on Codex defaults when running.

run_codex() {
  local log_file="$1"
  local last_message_file="${log_file%.log}.last-message.txt"
  local activity_log="${SPECULAR_ACTIVITY_LOG:-/dev/null}"
  local adapter_dir
  local specular_src
  adapter_dir="$(cd -P "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
  specular_src="$adapter_dir/../../../src"
  # ── Optional outer srt sandbox (M1.3) ──
  # Opt-in via SPECULAR_SANDBOX=on, read in any letter case as utils/sandbox.py
  # reads it; additive — off/unset leaves the codex argv
  # byte-for-byte. One outer layer wraps codex and every descendant (TLC/MCP/
  # build); the inner --dangerously-bypass-approvals-and-sandbox stays (YOLO,
  # no nested second sandbox). Backend path repo-relative, overridable.
  local -a cmd=()
  local sandbox_sqlite_home=""
  if [[ "${SPECULAR_SANDBOX:-}" =~ ^[Oo][Nn]$ ]]; then
    local backend
    backend="${SPECULAR_SANDBOX_BACKEND:-$adapter_dir/../sandbox/backend.mjs}"
    cmd+=(node "$backend" --workspace "${SPECULAR_WORK_DIR:-$PWD}")
    [[ -n "${SPECULAR_SANDBOX_CONFIG:-}" ]] && cmd+=(--config "$SPECULAR_SANDBOX_CONFIG")
    # Codex exits unless it can write these. Its SQLite file names change between
    # versions, so they get their own folder. srt needs existing, real paths.
    local codex_home="${CODEX_HOME:-$HOME/.codex}" sessions_dir locks_dir
    if ! { mkdir -p "$codex_home/sessions" "$codex_home/thread-writer-locks" "$codex_home/specular-sandbox-state" \
      && { [[ -e "$codex_home/installation_id" ]] || : > "$codex_home/installation_id"; } \
      && sessions_dir="$(cd -P "$codex_home/sessions" && pwd)" \
      && locks_dir="$(cd -P "$codex_home/thread-writer-locks" && pwd)" \
      && sandbox_sqlite_home="$(cd -P "$codex_home/specular-sandbox-state" && pwd)" \
      && codex_home="$(cd -P "$codex_home" && pwd)"; }; then
      echo "codex adapter: cannot prepare $codex_home for the sandbox" >&2
      return 1
    fi
    cmd+=(--write "$sessions_dir" --write "$locks_dir" --write "$codex_home/installation_id" --write "$sandbox_sqlite_home")
    cmd+=(--)
  fi
  local code_mode_enabled=""
  if [[ -n "${SPECULAR_TLC_TOOL_CODEX:-}" ]]; then
    # A nested override replaces boolean code_mode=true with a table. Preserve
    # Codex's resolved feature state in the same environment as the session.
    # cmd is empty unless sandboxed; bash < 4.4 (macOS /bin/bash) treats an
    # empty "${cmd[@]}" as unbound under `set -u`.
    if ! code_mode_enabled="$(${cmd[@]+"${cmd[@]}"} codex features list </dev/null | awk '$1 == "code_mode" {print $NF}')"; then
      echo "codex adapter: could not read the configured Code Mode state" >&2
      return 1
    fi
    case "$code_mode_enabled" in
      true|false) ;;
      *) echo "codex adapter: Code Mode state was missing or invalid" >&2; return 1 ;;
    esac
  fi
  # Feed the prompt via stdin (`-`), never as one argv element: Linux caps a
  # single argument at MAX_ARG_STRLEN, while confirmation/debate prompts can be
  # substantially larger. Preserve the activity stream and the Codex exit code
  # added by the progress lifecycle work.
  cmd+=(codex exec --dangerously-bypass-approvals-and-sandbox --output-last-message "$last_message_file")
  # Keep one large tool result from jumping past Codex's auto-compaction point.
  cmd+=(-c "tool_output_token_limit=10000")
  # -c also beats a sqlite_home in config.toml.
  [[ -n "$sandbox_sqlite_home" ]] && cmd+=(-c "sqlite_home=$sandbox_sqlite_home")
  # Context-control phases (specular.context_control.CONTEXT_CONTROL_PHASES) get the context tools.
  if [[ ( "${SPECULAR_PHASE:-}" == "incremental" || "${SPECULAR_PHASE:-}" == "main" ) && -n "${SPECULAR_CONTEXT_CODEX_CONFIG:-}" ]]; then
    cmd+=(-c "mcp_servers.specular_context=$SPECULAR_CONTEXT_CODEX_CONFIG")
  fi
  if [[ -n "${SPECULAR_TLC_TOOL_CODEX:-}" ]]; then
    cmd+=(-c "mcp_servers.specular_tlc=$SPECULAR_TLC_TOOL_CODEX")
    # Keep a blocking TLC wait out of Code Mode's yielding exec/wait loop.
    cmd+=(-c 'features.code_mode.direct_only_tool_namespaces=["mcp__specular_tlc"]')
    cmd+=(-c "features.code_mode.enabled=$code_mode_enabled")
  fi
  # Model / reasoning effort (additive — empty leaves codex config.toml default).
  [[ -n "$MODEL" ]] && cmd+=(-m "$MODEL")
  [[ -n "$EFFORT" ]] && cmd+=(-c "model_reasoning_effort=$EFFORT")
  [[ -n "$CODEX_PROFILE" ]] && cmd+=(-p "$CODEX_PROFILE")
  # Codex has no system-prompt file flag; its documented `developer_instructions`
  # config string is injected into the session as developer instructions and
  # survives compaction. It is an exec-level override, so it also applies to
  # `resume`. The text is encoded as a TOML basic string (JSON string escapes
  # are valid TOML) and travels in argv, so it must stay small. A user's own
  # developer_instructions, in config.toml or in the selected profile file, is
  # never replaced: the rules then stay in the task prompt only. The profile
  # file is checked first because Codex uses its value when both set the key.
  if [[ -n "$system_prompt_file" ]]; then
    local codex_config user_config=""
    for codex_config in ${codex_profile_file:+"$codex_profile_file"} "${CODEX_HOME:-$HOME/.codex}/config.toml"; do
      if [[ -f "$codex_config" ]] && grep -Eq '^[[:space:]]*developer_instructions[[:space:]]*=' "$codex_config"; then
        user_config="$codex_config"
        break
      fi
    done
    if [[ -n "$user_config" ]]; then
      echo "codex adapter: $user_config sets developer_instructions; leaving it in place (system prompt file not applied)" >&2
    else
      local developer_instructions
      if ! developer_instructions="$(python3 -I -c '
import json, sys
with open(sys.argv[1], encoding="utf-8") as stream:
    text = stream.read()
sys.stdout.write(json.dumps(text, ensure_ascii=False).replace("\x7f", "\\u007f"))
' "$system_prompt_file")"; then
        echo "codex adapter: cannot read system prompt file: $system_prompt_file" >&2
        return 1
      fi
      cmd+=(-c "developer_instructions=$developer_instructions")
    fi
  fi
  if [[ -n "$RESUME_SESSION_ID" ]]; then
    cmd+=(resume "$RESUME_SESSION_ID")
  fi

  local codex_rc=0
  local transient_classified=false
  # Never let a failed/retried turn reuse the preceding turn's answer.
  rm -f "$last_message_file"
  set +e
  local -a pipeline_status
  local -a stream_args=(codex "$activity_log" "$log_file")
  local stream_rc
  local cli_pid_file=""
  local -a cli_launcher=()
  if [[ -n "$RESUME_STATE" ]]; then
    stream_args+=("$RESUME_STATE" "$RESUME_CWD" "$MODEL" "$EFFORT")
    [[ -n "$CODEX_PROFILE" ]] && stream_args+=("--codex-profile=$CODEX_PROFILE")
    # Let the stream stop codex as soon as it reports another session.
    if cli_pid_file="$(mktemp "${TMPDIR:-/tmp}/specular-codex-pid-XXXXXX")"; then
      cli_launcher=(sh -c 'echo $$ > "$0"; exec "$@"' "$cli_pid_file")
      stream_args+=("--cli-pid-file=$cli_pid_file")
    else
      cli_pid_file=""
      echo "codex adapter: unable to create the PID file; a session change will not stop codex at once" >&2
    fi
  fi
  # A named profile can route the same model name to a different provider.
  local usage_model="$MODEL"
  [[ -n "$CODEX_PROFILE" ]] && usage_model=""
  printf '%s' "$PROMPT" | ${cli_launcher[@]+"${cli_launcher[@]}"} "${cmd[@]}" --json - 2>&1 | python3 -I -c \
    'import sys; sys.path.insert(0, sys.argv.pop(1)); from specular.adapters.utils.event_stream import main; raise SystemExit(main(sys.argv[2:], codex_model=sys.argv[1]))' \
    "$specular_src" "$usage_model" "${stream_args[@]}"
  pipeline_status=("${PIPESTATUS[@]}")
  codex_rc="${pipeline_status[1]}"
  stream_rc="${pipeline_status[2]}"
  [[ -n "$cli_pid_file" ]] && rm -f "$cli_pid_file"
  if (( stream_rc == SESSION_CHANGED_RC )); then
    # Codex continued another session; the phase runner names the ways on.
    # This outranks a retryable native status: never resume a changed ID.
    codex_rc="$SESSION_CHANGED_RC"
  elif (( stream_rc == RESUME_STATE_ERROR_RC )); then
    # Session-integrity failure is fail-closed even when the native CLI also
    # reports a retryable status.
    codex_rc=1
  elif (( codex_rc == 75 || stream_rc == 75 )); then
    codex_rc=75  # Rate limiting remains the highest-priority retry outcome.
  elif (( stream_rc == POLICY_BLOCKED_RC )); then
    codex_rc="$POLICY_BLOCKED_RC"
  elif (( codex_rc == POLICY_BLOCKED_RC )); then
    : # Preserve an already-normalized policy outcome over transient status.
  elif (( codex_rc != 0 && stream_rc == PLAIN_POLICY_DIAGNOSTIC_RC )); then
    codex_rc="$POLICY_BLOCKED_RC"
  elif (( stream_rc == TRANSIENT_FAILURE_RC )); then
    # A structured provider envelope is authoritative over an ordinary CLI
    # failure (and over an accidental zero exit), but not over 75/76 above.
    codex_rc="$TRANSIENT_FAILURE_RC"
    transient_classified=true
  elif (( codex_rc != 0 && stream_rc == PLAIN_TRANSIENT_DIAGNOSTIC_RC )); then
    codex_rc="$TRANSIENT_FAILURE_RC"
    transient_classified=true
  elif (( codex_rc == 0 )); then
    # A plain diagnostic is only actionable when the CLI itself failed.
    # Structured policy failures use POLICY_BLOCKED_RC above and remain
    # authoritative even if a provider CLI accidentally exits zero.
    if (( stream_rc != PLAIN_POLICY_DIAGNOSTIC_RC \
          && stream_rc != PLAIN_TRANSIENT_DIAGNOSTIC_RC )); then
      codex_rc="$stream_rc"
    fi
  else
    # Not logged in, an unknown model and similar failures otherwise reach only
    # the phase log; show its last lines where the phase failure is reported.
    python3 -I -c \
      'import sys; sys.path.insert(0, sys.argv[1]); from pathlib import Path; from specular.adapters.utils.text import report_failed_cli; report_failed_cli(sys.argv[2], sys.argv[3], Path(sys.argv[4]))' \
      "$specular_src" codex "$codex_rc" "$log_file" || true
  fi
  set -e

  if (( codex_rc == TRANSIENT_FAILURE_RC )) && [[ "$transient_classified" != true ]]; then
    # Native 74 is EX_IOERR; only a classified provider diagnostic may expose
    # Specular's retry/resume contract to the phase runner.
    codex_rc=1
  elif (( codex_rc == AUTH_REFRESH_FAILURE_RC || codex_rc == STALL_TIMEOUT_RC )); then
    codex_rc=1  # Likewise never a native passthrough.
  fi

  return "$codex_rc"
}

# ── Stop gate (execution layer) ──
# Generic gate interface: the phase launcher exports SPECULAR_PHASE +
# SPECULAR_WORK_DIR (see src/specular/stop_gate.py). Parallel workers may narrow
# gate state/PID scanning with SPECULAR_STOP_GATE_WORK_DIR. Codex discovers
# hooks from the project layer (<git toplevel of cwd>/.codex/hooks.json), so arm
# the gate by writing a Stop hook there; per-run specifics travel via env, so the file
# content is identical for every run. A hooks.json THIS run created is removed
# again on exit (an EXIT trap), so foreign checkouts are not left polluted; a
# pre-existing foreign hooks.json is never touched — the gate disarms with a
# warning instead (the launcher-side acceptance audit still applies). Known
# limitation: concurrent codex agents sharing one toplevel race that cleanup
# (hooks are read at codex startup, so running agents are unaffected).
#
# The whole block is fail-open: under this script's `set -e`, any setup
# failure (no python3, read-only fs) must disarm the gate with a warning,
# never kill the adapter before codex even starts.
GATE_WORK_DIR="${SPECULAR_STOP_GATE_WORK_DIR:-${SPECULAR_WORK_DIR:-}}"
if [[ -n "${SPECULAR_PHASE:-}" && -n "${SPECULAR_WORK_DIR:-}" \
      && ! "${SPECULAR_STOP_GATE:-}" =~ ^[Oo][Ff][Ff]$ && -d "${SPECULAR_WORK_DIR:-}" \
      && -d "$GATE_WORK_DIR" ]]; then
  ADAPTER_DIR="$(cd -P "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
  GATE_PY="$ADAPTER_DIR/../../../src/specular/stop_gate.py"
  HOOKS_ROOT="$(git rev-parse --show-toplevel 2>/dev/null || pwd)"
  HOOKS_FILE="$HOOKS_ROOT/.codex/hooks.json"
  HOOKS_PREEXISTED=false
  [[ -e "$HOOKS_FILE" || -L "$HOOKS_FILE" ]] && HOOKS_PREEXISTED=true
  {
    python3 "$GATE_PY" reset "$GATE_WORK_DIR" &&   # fresh fuse per agent run
    if ! $HOOKS_PREEXISTED; then
      mkdir -p "$HOOKS_ROOT/.codex" &&
      python3 -I -c '
import json, shlex, sys
command = shlex.join([sys.executable, "-I", sys.argv[1], "codex"])
hook = {"type": "command", "command": command, "timeout": 60}
with open(sys.argv[2], "x") as stream:
    json.dump({"hooks": {"Stop": [{"hooks": [hook]}]}}, stream)
' "$GATE_PY" "$HOOKS_FILE" &&
      trap 'rm -f "$HOOKS_FILE" 2>/dev/null; rmdir "$HOOKS_ROOT/.codex" 2>/dev/null || true' EXIT
    elif ! grep -q "stop_gate.py" "$HOOKS_FILE" 2>/dev/null; then
      echo "codex adapter: $HOOKS_FILE exists without the stop gate; leaving it untouched (gate disarmed for this run)" >&2
    fi
  } || echo "codex adapter: stop-gate setup failed; continuing without the gate" >&2
fi

# Launch scripts already background the adapter process when they pass
# --background, matching the claude-code adapter. Keep the Codex process in
# this adapter's foreground so the parent can wait on the real work.
run_codex "$LOG_FILE"
