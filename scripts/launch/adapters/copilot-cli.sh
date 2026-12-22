#!/usr/bin/env bash
# Adapter: copilot-cli
# Capabilities: model-select, effort-select, auto-approve, autopilot, background
# stop-gate: NOT supported — Copilot CLI has no stop-hook mechanism. The
# generic gate env vars (SPECULAR_PHASE/SPECULAR_WORK_DIR; see
# src/specular/stop_gate.py) are simply never read here, so the execution
# layer fails open by construction; the launcher-side acceptance audit
# still applies to runs through this adapter.
#
# Unified interface for invoking GitHub Copilot CLI.
#
# Usage:
#   scripts/launch/adapters/copilot-cli.sh [options]
#
# Options:
#   --prompt "..."         Task prompt (mutually exclusive with --prompt-file)
#   --prompt-file file.md  Read prompt from file (mutually exclusive with --prompt)
#   --max-turns N          Mapped to --max-autopilot-continues (0=unlimited, omits flag)
#   --model MODEL          AI model to use (default: $COPILOT_MODEL or Copilot CLI default)
#   --claude-alias NAME    Accepted for adapter compatibility; ignored
#   --effort LEVEL         Reasoning effort; mapped to Copilot CLI's
#                          --reasoning-effort (requires Copilot CLI 1.0.4+)
#   --log output.log       Log file path (required)
#   --resume-state PATH    Persist/resume the exact native Copilot session
#   --system-prompt-file F Load F as Copilot custom instructions (an AGENTS.md
#                          in a private COPILOT_CUSTOM_INSTRUCTIONS_DIRS entry)
#   --background           Run in background, print PID to stdout (default: foreground)
#   --help                 Show this help

set -euo pipefail

if [[ -n "${SPECULAR_PYTHON:-}" ]]; then
  python3() { "$SPECULAR_PYTHON" -I "$@"; }
fi

PROMPT=""
PROMPT_FILE=""
MAX_TURNS=""
MODEL="${COPILOT_MODEL:-}"
EFFORT=""
LOG_FILE=""
RESUME_STATE=""
RESUME_STATE_SET=false
system_prompt_file=""
system_prompt_file_set=false
BACKGROUND=false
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
    --model=*)       MODEL="${arg#*=}" ;;
    --claude-alias=*) : ;;
    --effort=*)      EFFORT="${arg#*=}" ;;
    --log=*)         LOG_FILE="${arg#*=}" ;;
    --resume-state=*) RESUME_STATE="${arg#*=}"; RESUME_STATE_SET=true ;;
    --system-prompt-file=*) system_prompt_file="${arg#*=}"; system_prompt_file_set=true ;;
    --background)    BACKGROUND=true ;;
    --help|-h)
      sed -n '2,/^$/{ s/^# //; s/^#//; p; }' "$0"
      exit 0
      ;;
    *) echo "copilot-cli adapter: unknown option: $arg" >&2; exit 1 ;;
  esac
done

# MODEL now carries the wrapper fallback or the explicit flag.  Always remove
# the environment variable before spawning Copilot so `--model=` can genuinely
# clear an inherited COPILOT_MODEL and return to settings.json / CLI defaults.
unset COPILOT_MODEL
unset SPECULAR_RESUME_STATE SPECULAR_RESUME_MODEL SPECULAR_RESUME_EFFORT
[[ "$EFFORT" == default ]] && EFFORT=""  # an explicit reset: pass no effort, as in the Claude Code adapter

# ── Validate arguments ──

if [[ -n "$PROMPT" && -n "$PROMPT_FILE" ]]; then
  echo "copilot-cli adapter: --prompt and --prompt-file are mutually exclusive" >&2
  exit 1
fi

if [[ -z "$PROMPT" && -z "$PROMPT_FILE" ]]; then
  echo "copilot-cli adapter: one of --prompt or --prompt-file is required" >&2
  exit 1
fi

if [[ -z "$LOG_FILE" ]]; then
  echo "copilot-cli adapter: --log is required" >&2
  exit 1
fi

if [[ "$RESUME_STATE_SET" == true && -z "$RESUME_STATE" ]]; then
  echo "copilot-cli adapter: --resume-state requires a path" >&2
  exit 1
fi

if [[ "$system_prompt_file_set" == true && -z "$system_prompt_file" ]]; then
  echo "copilot-cli adapter: --system-prompt-file requires a path" >&2
  exit 1
fi

if [[ -n "$system_prompt_file" && ! -f "$system_prompt_file" ]]; then
  echo "copilot-cli adapter: system prompt file not found: $system_prompt_file" >&2
  exit 1
fi

# ── Resolve prompt ──

if [[ -n "$PROMPT_FILE" ]]; then
  if [[ ! -f "$PROMPT_FILE" ]]; then
    echo "copilot-cli adapter: prompt file not found: $PROMPT_FILE" >&2
    exit 1
  fi
  PROMPT="$(cat "$PROMPT_FILE")"
fi

# ── Guard prompt size ──
#
# Unlike codex (stdin) and claude-code (stdin), the copilot CLI accepts the
# prompt ONLY as a command-line argument (-p <text>) — it exposes no stdin or
# prompt-file input. A single argv argument is capped at MAX_ARG_STRLEN (128 KiB
# on Linux), so an oversized prompt (e.g. a debate turn embedding a prior
# transcript) would otherwise fail deep in exec with a cryptic "Argument list
# too long" and no output. Fail loudly and early, and steer to an agent that can
# take large prompts. (printf is a bash builtin, so measuring is not itself
# subject to ARG_MAX.)
PROMPT_BYTES=$(printf '%s' "$PROMPT" | wc -c)
MAX_PROMPT_BYTES=124000
if (( PROMPT_BYTES > MAX_PROMPT_BYTES )); then
  ERROR="copilot-cli adapter: prompt is ${PROMPT_BYTES} bytes, over the ~${MAX_PROMPT_BYTES}-byte limit the copilot CLI accepts as a command-line argument (it has no stdin/prompt-file input). Use --agent=codex or --agent=claude-code for large-context or --debate prompts."
  printf '%s\n' "$ERROR" >&2
  if ! printf '%s\n' "$ERROR" > "$LOG_FILE"; then
    printf 'copilot-cli adapter: unable to write diagnostic log: %s\n' "$LOG_FILE" >&2
  fi
  exit 1
fi

# Probe optional CLI features once per adapter invocation.  Capability probing
# is more robust than parsing version strings across stable/prerelease channels.
COPILOT_HELP=""
COPILOT_HELP_READY=false
load_copilot_help() {
  if [[ "$COPILOT_HELP_READY" != true ]]; then
    COPILOT_HELP="$(copilot --help 2>&1 || true)"
    COPILOT_HELP_READY=true
  fi
}

ADAPTER_DIR="$(cd -P "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SPECULAR_SRC="$ADAPTER_DIR/../../../src"
python3 -I "$SPECULAR_SRC/specular/adapters/utils/switches.py" || exit 1

# ── Build command ──
#
# Note: --background is handled by the caller (launch scripts use & directly).
# The adapter always runs the command in the foreground and redirects to log.
# Copilot CLI reads skills from project .github/skills/ or global ~/.agents/skills/.

load_copilot_help
if ! grep -q -- '--autopilot' <<< "$COPILOT_HELP"; then
  echo "copilot-cli adapter: autonomous execution requires --autopilot, but the installed Copilot CLI does not advertise it; upgrade Copilot CLI" >&2
  exit 1
fi

RESUME_SESSION_ID=""
if [[ -n "$RESUME_STATE" ]]; then
  if ! grep -q -- '--output-format' <<< "$COPILOT_HELP"; then
    echo "copilot-cli adapter: --resume-state requires Copilot CLI JSON output so the exact session ID can be captured; upgrade Copilot CLI" >&2
    exit 1
  fi
  if ! grep -q -- '--resume' <<< "$COPILOT_HELP" || ! grep -q -- '--session-id' <<< "$COPILOT_HELP"; then
    echo "copilot-cli adapter: --resume-state requires Copilot CLI 1.0.51+ exact-session resume semantics; upgrade Copilot CLI" >&2
    exit 1
  fi
  if ! RESUME_SESSION_ID="$(python3 -I "$SPECULAR_SRC/specular/adapters/utils/resume.py" read \
    "$RESUME_STATE" copilot-cli "$(pwd -P)" "$MODEL" "$EFFORT")"; then
    exit 1
  fi
fi

# Keep the scripting channel free of version-specific stats footers. Provider
# diagnostics still go to stderr, which is captured below for policy recovery.
CMD=(copilot -p "$PROMPT" --allow-all --autopilot --silent)
# Context-control phases (specular.context_control.CONTEXT_CONTROL_PHASES) get the context tools.
if [[ ( "${SPECULAR_PHASE:-}" == "incremental" || "${SPECULAR_PHASE:-}" == "main" ) && -n "${SPECULAR_CONTEXT_MCP_JSON:-}" ]]; then
  CMD+=(--additional-mcp-config "$SPECULAR_CONTEXT_MCP_JSON")
elif [[ -n "${SPECULAR_TLC_TOOL_JSON:-}" ]]; then
  CMD+=(--additional-mcp-config "$SPECULAR_TLC_TOOL_JSON")
fi

if [[ -n "$RESUME_SESSION_ID" ]]; then
  if [[ ! "$RESUME_SESSION_ID" =~ ^[0-9A-Fa-f]{8}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{12}$ ]]; then
    echo "copilot-cli adapter: saved session ID is not a full UUID; refusing ambiguous resume" >&2
    exit 1
  fi
  # --session-id creates a blank session when a UUID no longer exists. A full
  # UUID passed to --resume instead fails when no stored session matches, so a
  # stale state can never receive a context-free continuation prompt.
  CMD+=(--resume "$RESUME_SESSION_ID")
fi

if [[ -n "$MODEL" ]]; then
  CMD+=(--model "$MODEL")
fi

if [[ -n "$EFFORT" ]]; then
  load_copilot_help
  if grep -q -- '--reasoning-effort' <<< "$COPILOT_HELP"; then
    CMD+=(--reasoning-effort "$EFFORT")
  elif grep -q -- '--effort' <<< "$COPILOT_HELP"; then
    # Short alias added after the canonical flag; retain this fallback for
    # unusual prerelease builds that advertise only the alias.
    CMD+=(--effort "$EFFORT")
  else
    echo "copilot-cli adapter: --effort requires Copilot CLI 1.0.4+ (installed client does not advertise --reasoning-effort)" >&2
    exit 1
  fi
fi

# Map --max-turns to --max-autopilot-continues (skip if 0 = unlimited)
if [[ -n "$MAX_TURNS" && "$MAX_TURNS" != "0" ]]; then
  CMD+=(--max-autopilot-continues "$MAX_TURNS")
fi

# ── Optional outer srt sandbox ──
# Opt-in via SPECULAR_SANDBOX=on, read in any letter case as utils/sandbox.py
# reads it; off/unset leaves the copilot argv unchanged.
# Copilot exits when it cannot register its session, so the launch may write
# this one session's directory and lock in $COPILOT_HOME/session-state, chosen
# up front with --session-id for a new session. Other sessions, which a later
# run may resume, stay read-only, as do settings, MCP configuration, agents,
# skills, hooks and plugins. The session database (the token usage that
# .usage.json reports) is writable too; Copilot keeps it in WAL mode, and the
# WAL files are created first because srt skips a write path that does not
# exist on Linux.
SANDBOX_PREFIX=()
NEW_SESSION_DIR=""  # removed on exit if Copilot never wrote to it
if [[ "${SPECULAR_SANDBOX:-}" =~ ^[Oo][Nn]$ ]]; then
  if ! grep -q -- '--session-id' <<< "$COPILOT_HELP"; then
    echo "copilot-cli adapter: SPECULAR_SANDBOX=on requires Copilot CLI --session-id (1.0.51+); upgrade Copilot CLI" >&2
    exit 1
  fi
  copilot_home="${COPILOT_HOME:-}"
  if [[ -z "$copilot_home" ]]; then
    if [[ -z "${HOME:-}" ]]; then
      echo "copilot-cli adapter: SPECULAR_SANDBOX=on needs HOME or COPILOT_HOME to find Copilot's state" >&2
      exit 1
    fi
    copilot_home="$HOME/.copilot"
  fi
  sandbox_session_id="$RESUME_SESSION_ID"
  if [[ -z "$sandbox_session_id" ]]; then
    sandbox_session_id="$(python3 -I -c 'import uuid; print(uuid.uuid4())')"
    CMD+=(--session-id "$sandbox_session_id")
  fi
  # srt matches physical paths, so resolve a relative or symlinked COPILOT_HOME.
  if ! mkdir -p "$copilot_home/session-state/$sandbox_session_id" "$copilot_home/session-state/.session-operation-locks" \
     || ! copilot_home="$(cd "$copilot_home" && pwd -P)"; then
    echo "copilot-cli adapter: cannot prepare Copilot's session state for the sandbox" >&2
    exit 1
  fi
  session_dir="$copilot_home/session-state/$sandbox_session_id"
  session_lock="$copilot_home/session-state/.session-operation-locks/$sandbox_session_id.lock"
  store="$copilot_home/session-store.db"
  if [[ -z "$RESUME_SESSION_ID" ]]; then
    NEW_SESSION_DIR="$session_dir"
  fi
  if ! touch "$session_lock" || { [[ -f "$store" ]] && ! touch "$store-wal" "$store-shm"; }; then
    [[ -z "$NEW_SESSION_DIR" ]] || rmdir -- "$NEW_SESSION_DIR" 2>/dev/null || true
    echo "copilot-cli adapter: cannot prepare Copilot's session state for the sandbox" >&2
    exit 1
  fi
  SANDBOX_PREFIX=(node "${SPECULAR_SANDBOX_BACKEND:-$ADAPTER_DIR/../sandbox/backend.mjs}" --workspace "${SPECULAR_WORK_DIR:-$PWD}")
  if [[ -n "${SPECULAR_SANDBOX_CONFIG:-}" ]]; then
    SANDBOX_PREFIX+=(--config "$SPECULAR_SANDBOX_CONFIG")
  fi
  # The rollback journal matters only while Copilot creates a new database (macOS).
  for path in "$session_dir" "$session_lock" "$store" "$store-wal" "$store-shm" "$store-journal"; do
    SANDBOX_PREFIX+=(--write "$path")
  done
  SANDBOX_PREFIX+=(--)
fi

ACTIVITY_LOG="${SPECULAR_ACTIVITY_LOG:-}"
TEMP_ACTIVITY_LOG=""
USAGE_SESSION_FILE=""
CLI_PID_FILE=""
system_prompt_dir=""
cleanup_temporary_files() {
  if [[ -n "$TEMP_ACTIVITY_LOG" ]]; then
    rm -f -- "$TEMP_ACTIVITY_LOG"
  fi
  if [[ -n "$USAGE_SESSION_FILE" ]]; then
    rm -f -- "$USAGE_SESSION_FILE"
  fi
  if [[ -n "$CLI_PID_FILE" ]]; then
    rm -f -- "$CLI_PID_FILE"
  fi
  if [[ -n "$system_prompt_dir" ]]; then
    rm -rf -- "$system_prompt_dir"
  fi
  if [[ -n "$NEW_SESSION_DIR" ]]; then
    # rmdir only removes it while empty, i.e. when Copilot never started the session.
    rmdir -- "$NEW_SESSION_DIR" 2>/dev/null || true
  fi
}
trap cleanup_temporary_files EXIT

# ── System prompt ──
#
# Copilot CLI has no system-prompt flag. Its documented
# COPILOT_CUSTOM_INSTRUCTIONS_DIRS (comma-separated; see `copilot help
# environment`) adds directories whose AGENTS.md is loaded as custom
# instructions, which Copilot renders into the system prompt of every session,
# including --resume, so they survive compaction. The file is staged as
# AGENTS.md in a private directory appended to any inherited list. Staging
# failures only lose the system-prompt copy: the rules still lead the prompt.
if [[ -n "$system_prompt_file" ]]; then
  if system_prompt_dir="$(mktemp -d "${TMPDIR:-/tmp}/specular-copilot-rules-XXXXXX")" \
     && [[ "$system_prompt_dir" != *,* ]] \
     && cp -- "$system_prompt_file" "$system_prompt_dir/AGENTS.md"; then
    export COPILOT_CUSTOM_INSTRUCTIONS_DIRS="${COPILOT_CUSTOM_INSTRUCTIONS_DIRS:+$COPILOT_CUSTOM_INSTRUCTIONS_DIRS,}$system_prompt_dir"
  else
    echo "copilot-cli adapter: system prompt not staged; continuing without it" >&2
  fi
fi
if [[ -n "$RESUME_STATE" && -z "$ACTIVITY_LOG" ]]; then
  if ! TEMP_ACTIVITY_LOG="$(mktemp "${TMPDIR:-/tmp}/specular-copilot-activity-XXXXXX")"; then
    echo "copilot-cli adapter: unable to create temporary activity log for session capture" >&2
    exit 1
  fi
  ACTIVITY_LOG="$TEMP_ACTIVITY_LOG"
fi

collect_usage() {
  local session_id="${1:-}"
  python3 -I -c \
    'import sys; sys.path.insert(0, sys.argv.pop(1)); from specular.adapters.utils.copilot_usage import main; raise SystemExit(main(sys.argv[1:]))' \
    "$SPECULAR_SRC" "$session_id" "$LOG_FILE"
}

failed_log_is_policy_blocked() {
  python3 -I -c \
    'import sys; sys.path.insert(0, sys.argv[1]); from pathlib import Path; from specular.adapters.utils.policy import failed_log_has_policy_block; raise SystemExit(0 if failed_log_has_policy_block(Path(sys.argv[2])) else 1)' \
    "$SPECULAR_SRC" "$LOG_FILE"
}

failed_log_is_transient_failure() {
  python3 -I -c \
    'import sys; sys.path.insert(0, sys.argv[1]); from pathlib import Path; from specular.adapters.utils.transient import failed_log_has_transient_failure; raise SystemExit(0 if failed_log_has_transient_failure(Path(sys.argv[2])) else 1)' \
    "$SPECULAR_SRC" "$LOG_FILE"
}

# Not logged in, an unknown model and similar failures otherwise reach only the
# phase log; show its last lines where the phase failure is reported.
report_failed_cli() {
  python3 -I -c \
    'import sys; sys.path.insert(0, sys.argv[1]); from pathlib import Path; from specular.adapters.utils.text import report_failed_cli; report_failed_cli(sys.argv[2], sys.argv[3], Path(sys.argv[4]))' \
    "$SPECULAR_SRC" copilot-cli "$1" "$LOG_FILE" || true
}

# Without JSON output nothing separates Copilot's answer from the rest of what it
# printed, so all of it is the answer. The event stream saves it otherwise.
save_plain_answer() {
  local last_message_file="${LOG_FILE%.log}.last-message.txt"
  rm -f -- "$last_message_file" && cp -- "$LOG_FILE" "$last_message_file"
}

if [[ -z "$ACTIVITY_LOG" ]]; then
  set +e
  # SANDBOX_PREFIX is empty unless sandboxed; bash < 4.4 (macOS /bin/bash) treats
  # an empty "${SANDBOX_PREFIX[@]}" as unbound under `set -u`.
  ${SANDBOX_PREFIX[@]+"${SANDBOX_PREFIX[@]}"} "${CMD[@]}" > "$LOG_FILE" 2>&1
  COPILOT_RC=$?
  collect_usage ""
  USAGE_RC=$?
  set -e
  if (( COPILOT_RC == 75 )); then
    exit 75
  fi
  if (( COPILOT_RC == POLICY_BLOCKED_RC )); then
    exit "$POLICY_BLOCKED_RC"
  fi
  if (( COPILOT_RC != 0 )) && failed_log_is_policy_blocked; then
    exit "$POLICY_BLOCKED_RC"
  fi
  if (( COPILOT_RC != 0 )) && failed_log_is_transient_failure; then
    exit "$TRANSIENT_FAILURE_RC"
  fi
  if (( COPILOT_RC != 0 )); then
    report_failed_cli "$COPILOT_RC"
  fi
  if (( COPILOT_RC == TRANSIENT_FAILURE_RC || COPILOT_RC == AUTH_REFRESH_FAILURE_RC || COPILOT_RC == STALL_TIMEOUT_RC )); then
    exit 1
  fi
  if (( USAGE_RC != 0 )); then
    exit 1
  fi
  if (( COPILOT_RC == 0 )); then
    save_plain_answer
  fi
  exit "$COPILOT_RC"
fi

# JSON streaming arrived after the first Copilot CLI releases. Old clients
# still stream plain output through the helper without unsupported flags.
load_copilot_help
COPILOT_JSON_STREAM=false
STREAM_ADAPTER=copilot
if grep -q -- '--output-format' <<< "$COPILOT_HELP"; then
  CMD+=(--output-format json)
  COPILOT_JSON_STREAM=true
  STREAM_ADAPTER=copilot-json
fi
if grep -q -- '--stream' <<< "$COPILOT_HELP"; then
  CMD+=(--stream on)
fi
if ! USAGE_SESSION_FILE="$(mktemp "${TMPDIR:-/tmp}/specular-copilot-session-XXXXXX")"; then
  echo "copilot-cli adapter: unable to create temporary session file for usage collection" >&2
  exit 1
fi

set +e
STREAM_ARGS=("$STREAM_ADAPTER" "$ACTIVITY_LOG" "$LOG_FILE" "$USAGE_SESSION_FILE")
CLI_LAUNCHER=()
if [[ -n "$RESUME_STATE" ]]; then
  STREAM_ARGS+=("$RESUME_STATE" "$(pwd -P)" "$MODEL" "$EFFORT")
  # Let the stream stop Copilot as soon as it reports another session.
  if CLI_PID_FILE="$(mktemp "${TMPDIR:-/tmp}/specular-copilot-pid-XXXXXX")"; then
    CLI_LAUNCHER=(sh -c 'echo $$ > "$0"; exec "$@"' "$CLI_PID_FILE")
    STREAM_ARGS+=("--cli-pid-file=$CLI_PID_FILE")
  else
    CLI_PID_FILE=""
    echo "copilot-cli adapter: unable to create the PID file; a session change will not stop Copilot at once" >&2
  fi
fi
${CLI_LAUNCHER[@]+"${CLI_LAUNCHER[@]}"} ${SANDBOX_PREFIX[@]+"${SANDBOX_PREFIX[@]}"} "${CMD[@]}" 2>&1 | python3 -I -c \
  'import sys; sys.path.insert(0, sys.argv.pop(1)); from specular.adapters.utils.event_stream import main; raise SystemExit(main(sys.argv[1:]))' \
  "$SPECULAR_SRC" "${STREAM_ARGS[@]}"
PIPELINE_STATUS=("${PIPESTATUS[@]}")
set -e

COPILOT_RC="${PIPELINE_STATUS[0]}"
STREAM_RC="${PIPELINE_STATUS[1]}"
USAGE_SESSION_ID="$(head -n 1 "$USAGE_SESSION_FILE" 2>/dev/null || true)"
set +e
collect_usage "$USAGE_SESSION_ID"
USAGE_RC=$?
set -e
if (( STREAM_RC == SESSION_CHANGED_RC )); then
  # Copilot continued another session; the phase runner names the ways on.
  # This outranks a retryable native status: never resume a changed ID.
  exit "$SESSION_CHANGED_RC"
fi
if (( STREAM_RC == RESUME_STATE_ERROR_RC )); then
  # Never let a retryable native exit mask a malformed exact session.
  exit 1
fi
if (( COPILOT_RC == 75 )); then
  exit 75
fi
if (( STREAM_RC == 75 )); then
  exit 75
fi
if (( COPILOT_RC == POLICY_BLOCKED_RC )); then
  exit "$POLICY_BLOCKED_RC"
fi
if (( STREAM_RC == POLICY_BLOCKED_RC )); then
  exit "$POLICY_BLOCKED_RC"
fi
if (( COPILOT_RC != 0 && STREAM_RC == PLAIN_POLICY_DIAGNOSTIC_RC )); then
  exit "$POLICY_BLOCKED_RC"
fi
if (( STREAM_RC == TRANSIENT_FAILURE_RC )); then
  exit "$TRANSIENT_FAILURE_RC"
fi
if (( COPILOT_RC != 0 && STREAM_RC == PLAIN_TRANSIENT_DIAGNOSTIC_RC )); then
  exit "$TRANSIENT_FAILURE_RC"
fi
if (( COPILOT_RC != 0 )) && [[ "$COPILOT_JSON_STREAM" != true ]] && failed_log_is_policy_blocked; then
  exit "$POLICY_BLOCKED_RC"
fi
if (( COPILOT_RC != 0 )) && [[ "$COPILOT_JSON_STREAM" != true ]] && failed_log_is_transient_failure; then
  exit "$TRANSIENT_FAILURE_RC"
fi
if (( COPILOT_RC != 0 )); then
  report_failed_cli "$COPILOT_RC"
  if (( COPILOT_RC == TRANSIENT_FAILURE_RC || COPILOT_RC == AUTH_REFRESH_FAILURE_RC || COPILOT_RC == STALL_TIMEOUT_RC )); then
    exit 1
  fi
  exit "$COPILOT_RC"
fi
if (( USAGE_RC != 0 )); then
  exit 1
fi
if [[ "$COPILOT_JSON_STREAM" != true ]]; then
  save_plain_answer
fi
if (( STREAM_RC == PLAIN_POLICY_DIAGNOSTIC_RC )); then
  exit 0
fi
if (( STREAM_RC == PLAIN_TRANSIENT_DIAGNOSTIC_RC )); then
  exit 0
fi
exit "$STREAM_RC"
