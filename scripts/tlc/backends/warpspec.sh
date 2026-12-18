# WarpSpec's tlc subcommand accepts the shared TLC flags.
prepare_backend() {
    CHECKER_NAME=WarpSpec
    prepare_native tlc || return 1
    if [ "$CONTINUE_ON_ERROR" = true ] && [ "$CHECKPOINT_MINUTES" -gt 0 ] && [ "$SIMULATE_MODE" = false ]; then
        echo "Error: WarpSpec cannot combine -C with checkpointing. Use -k 0."
        return 1
    fi
}
