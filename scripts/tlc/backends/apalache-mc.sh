# Apalache checks bounded executions using an SMT solver.
prepare_backend() {
    CHECKER_NAME=Apalache
    USE_TLC_FLAGS=false
    REPLAY_FORMAT=none  # Apalache writes ITF traces.
    MAX_DEPTH=${MAX_DEPTH:-10}
    if ! [[ "$MAX_DEPTH" =~ ^[1-9][0-9]*$ ]]; then
        echo "Error: Apalache needs a positive step bound (-d, default 10)."
        return 1
    fi
    if [ "$WORKERS" != auto ] && [ "$WORKERS" != 1 ]; then
        echo "Error: Apalache uses one solver. Use -w 1 or -w auto."
        return 1
    fi
    if [ "$SIMULATE_MODE" = true ] || [ -n "$SIMULATE_NUM$SIMULATE_DEPTH$SIMULATE_FILE" ] \
        || [ "$CONTINUE_ON_ERROR" = true ] || [ -n "$JSON_DUMPTRACE" ] \
        || [ "${CHECKPOINT_MINUTES:-0}" != 0 ]; then
        echo "Error: Apalache supports bounded checks only. Omit -S, -n, -f, -p, -C, -j and nonzero -k. Traces use ITF."
        return 1
    fi

    WORKERS=1
    RESOLVED_WORKERS=1
    prepare_native check || return 1

    # Apalache 0.63 parses these directives but does not enforce them.
    # Check tokens outside comments and strings, including inline cfg sections.
    "${SPECULAR_PYTHON:-python3}" - "$CONFIG_FILE" <<'PY' || return 1
from pathlib import Path
import re
import sys

try:
    cfg = Path(sys.argv[1]).read_text()
except (OSError, UnicodeError) as error:
    sys.exit(f"Cannot read Apalache config: {error}")
cfg = re.sub(r'"(?:\\.|[^"\\])*"|\\\*[^\n]*|\(\*.*?\*\)', " ", cfg, flags=re.DOTALL)
ignored = re.search(r"\b(PROPERT(?:Y|IES)|(?:ACTION_)?CONSTRAINTS?|SYMMETRY|VIEW|ALIAS|POSTCONDITION)\b", cfg)
if ignored:
    sys.exit(f"Error: Apalache ignores {ignored[0]} in {sys.argv[1]}. Use --checker=tlc for this configuration.")
PY

    # Keep local .apalache.json settings from overriding the requested cfg.
    echo '{}' > "$CONTROL_DIR/apalache.json" || return 1
    local no_deadlock=true
    if [ "$DEADLOCK_CHECK" = true ]; then
        no_deadlock=false
    fi
    export JVM_ARGS="${JVM_ARGS:-} -Xmx$MEMORY"
    CHECKER_CMD+=("--config-file=$CONTROL_DIR/apalache.json" "--config=$CONFIG_FILE" "--length=$MAX_DEPTH"
                  "--no-deadlock=$no_deadlock" "--out-dir=$LOG_FILE.apalache" "$SPEC_FILE")
    SUCCESS_MESSAGE="No error found within $MAX_DEPTH steps (bounded check)."
    VIOLATION_MESSAGE="Apalache found a counterexample."
}
