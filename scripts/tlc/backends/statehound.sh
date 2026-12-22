# Statehound takes TLC's command line and runs the everystate engine, with guided hunters next to the
# exhaustive search. It finds the everystate next to its own binary before looking on PATH.
prepare_backend() {
    CHECKER_NAME=Statehound
    if [ "$CONTINUE_ON_ERROR" = true ]; then
        echo "Error: Statehound does not support -C yet. Omit -C, or use --checker=tlc."
        return 1
    fi
    prepare_native || return 1
    if ! [[ "$CHECKPOINT_MINUTES" =~ ^0+$ ]]; then
        echo "Error: Statehound does not checkpoint yet. Use -k 0."
        return 1
    fi
    # Statehound 0.4.2 can reuse a cached result across different builds with the same version.
    export STATEHOUND_CACHE=off
    if ! [[ "$CHECKER_WORKERS" =~ ^[1-9][0-9]*$ ]]; then
        return 0  # The shared runner reports invalid worker counts.
    fi
    # Each hunter is one more process. JSON traces and simulations run none.
    local hunters=0
    if [ -z "$JSON_DUMPTRACE" ] && [ "$SIMULATE_MODE" != true ]; then
        hunters="${STATEHOUND_HUNTERS:-}"
        if [ -z "$hunters" ]; then
            hunters=1
            if [ "$CHECKER_WORKERS" -ge 2 ]; then
                hunters=2
            fi
        elif ! [[ "$hunters" =~ ^[0-9]+$ ]] || ! [ "$hunters" -ge 0 ] 2>/dev/null; then
            echo "Error: STATEHOUND_HUNTERS must be a non-negative integer (got '$hunters')."
            return 1
        fi
    fi
    hunters=$((10#$hunters))
    # Auto shares the available CPUs, keeping at least one for exhaustive search.
    if [ "$WORKERS" = auto ]; then
        if [ "$hunters" -ge "$CHECKER_WORKERS" ]; then
            hunters=$((CHECKER_WORKERS - 1))
        fi
        CHECKER_WORKERS=$((CHECKER_WORKERS - hunters))
    else
        RESOLVED_WORKERS=$((CHECKER_WORKERS + hunters))
    fi
    export STATEHOUND_HUNTERS="$hunters"
}
