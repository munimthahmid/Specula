prepare_backend() {
    local modules="$RUNTIME_ROOT/lib/CommunityModules-deps.jar"
    CHECKER_NAME=Manyan
    prepare_native -allow-io || return 1
    if [ "$CONTINUE_ON_ERROR" = true ] && [ "$CHECKPOINT_MINUTES" -gt 0 ] && [ "$SIMULATE_MODE" = false ]; then
        echo "Error: Manyan cannot combine -C with checkpointing. Use -k 0."
        return 1
    fi
    if [ -f "$modules" ]; then
        CHECKER_CMD+=("-DTLA-Library=$modules")
    fi
}
