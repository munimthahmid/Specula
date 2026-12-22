# IronTLA accepts TLC flags for model checking and in-memory simulation.
prepare_backend() {
    CHECKER_NAME=IronTLA
    if [ -n "$JSON_DUMPTRACE" ]; then
        echo "Error: IronTLA cannot write JSON counterexamples (-j). Use --checker=tlc."
        return 1
    fi
    if [ -n "$SIMULATE_FILE" ]; then
        echo "Error: IronTLA cannot save simulation traces (-f). Omit -f or use --checker=tlc."
        return 1
    fi
    if ! [[ "${CHECKPOINT_MINUTES:-0}" =~ ^0+$ ]]; then
        echo "Error: IronTLA does not support TLC checkpoint intervals (-k). Use -k 0."
        return 1
    fi

    # A pipeline has already selected its executable. Standalone calls can also specify a path.
    if [ -z "${SPECULAR_TLC_BINARY:-}" ] && [ -n "${SPECULAR_IRONTLA_BIN:-}" ]; then
        case "$SPECULAR_IRONTLA_BIN" in
            /*) SPECULAR_TLC_BINARY="$SPECULAR_IRONTLA_BIN" ;;
            *)  SPECULAR_TLC_BINARY="$PWD/$SPECULAR_IRONTLA_BIN" ;;
        esac
    fi
    prepare_native || return 1
    case "${SPECULAR_IRONTLA_GPU:-auto}" in
        on|1|true)
            if [ "$SIMULATE_MODE" = true ] || [ "$CONTINUE_ON_ERROR" = true ] || [ "${MAX_DEPTH:-0}" != 0 ]; then
                echo "Error: IronTLA needs CPU mode for -S, -C or a depth limit (-d). Set SPECULAR_IRONTLA_GPU=off."
                return 1
            fi
            CHECKER_CMD+=(--gpu) ;;
        off|0|false) CHECKER_CMD+=(--no-gpu) ;;
        auto) ;;
        *)
            echo "Error: SPECULAR_IRONTLA_GPU must be auto, on, or off."
            return 1 ;;
    esac

    # Only tuning switches are allowed. Options such as --version exit successfully without checking.
    local flag
    local -a flags
    if [ -n "${SPECULAR_IRONTLA_FLAGS:-}" ]; then
        read -r -a flags <<< "${SPECULAR_IRONTLA_FLAGS//$'\n'/ }"
        for flag in "${flags[@]}"; do
            case "$flag" in
                --compact|--fp128|--no-dense-bitmap|--aot-cpu|--no-aot) CHECKER_CMD+=("$flag") ;;
                *)
                    echo "Error: unsupported SPECULAR_IRONTLA_FLAGS option '$flag'."
                    return 1 ;;
            esac
        done
    fi
    if [ "$SIMULATE_MODE" = false ] && [ "${MAX_DEPTH:-0}" -gt 0 ]; then
        SUCCESS_MESSAGE="No errors found up to depth $MAX_DEPTH"
    fi

    # IronTLA 1.0.8 filters successors before evaluating invariants. TLC still checks
    # the first state outside the constraint. Ignore comments and quoted constants.
    local constrained
    constrained="$("${SPECULAR_PYTHON:-python3}" - "$CONFIG_FILE" <<'PY'
from pathlib import Path
import re
import sys

try:
    cfg = Path(sys.argv[1]).read_text()
except (OSError, UnicodeError) as error:
    sys.exit(f"Cannot read IronTLA config: {error}")
cfg = re.sub(r'"(?:\\.|[^"\\])*"|\\\*[^\n]*|\(\*.*?\*\)', " ", cfg, flags=re.DOTALL)
if re.search(r"\b(?:ACTION_)?CONSTRAINTS?\b", cfg):
    print("yes")
PY
    )" || return 1
    if [ "$constrained" = yes ]; then
        echo "Warning: IronTLA can miss invariant violations on successors excluded by state or action constraints."
        echo "Use --checker=tlc to check those successors."
        SUCCESS_MESSAGE="$SUCCESS_MESSAGE within the constraints. Check excluded successors with TLC."
    fi
}
