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

    # Apalache 0.63 ignores these directives and drops the fairness that PROPERTY
    # checks rely on. Its cfg lexer also reads a name such as VIEW_SAFE as the
    # keyword it starts with. Check tokens outside comments and strings,
    # including inline cfg sections.
    "${SPECULAR_PYTHON:-python3}" - "$CONFIG_FILE" <<'PY' || return 1
from pathlib import Path
import re
import sys

try:
    cfg = Path(sys.argv[1]).read_text()
except (OSError, UnicodeError) as error:
    sys.exit(f"Cannot read Apalache config: {error}")
cfg = re.sub(r'"(?:\\.|[^"\\])*"|\\\*[^\n]*|\(\*.*?\*\)', " ", cfg, flags=re.DOTALL)
token = re.search(
    r"(?<![A-Za-z0-9_])(PROPERT(?:Y|IES)|(?:ACTION_)?CONSTRAINTS?|SYMMETRY|VIEW|ALIAS|POSTCONDITION)(\w*)", cfg
)
if token:
    word, keyword, path = token[0], token[1], sys.argv[1]
    if token[2]:
        sys.exit(f"Error: Apalache reads {word} in {path} as the {keyword} keyword. Rename {word}.")
    if keyword.startswith("PROPERT"):
        sys.exit(
            f"Error: Apalache ignores fairness, so its {keyword} results for {path} would not match TLC. "
            "This configuration needs TLC."
        )
    sys.exit(f"Error: Apalache ignores {keyword} in {path}. This configuration needs TLC.")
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
    # The launcher leaves a SANY directory in TMPDIR, or in ./tmp without TMPDIR.
    # Point only the checker at CONTROL_DIR: the resource guard finds its shared
    # state through the caller's TMPDIR.
    CHECKER_CMD=(env "TMPDIR=$CONTROL_DIR" "${CHECKER_CMD[@]}")
    SUCCESS_MESSAGE="No error found within $MAX_DEPTH steps (bounded check)."
    VIOLATION_MESSAGE="Apalache found a counterexample."
}
