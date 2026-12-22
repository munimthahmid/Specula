#!/usr/bin/env python3
"""Shell bridge to the same context request handler as MCP."""

import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))

from specular.context_control import COMPACTION_AGENTS, request_compaction, request_confirmation

if __name__ == "__main__":
    try:
        if sys.argv[1:] == ["--confirm"]:
            result = request_confirmation()
        else:
            agent = os.environ.get("SPECULAR_CONTEXT_AGENT", "")
            if agent not in COMPACTION_AGENTS:
                raise ValueError(f"Native compaction is not available for {agent}")
            result = request_compaction(sys.argv[1])
    except ValueError as exc:
        if os.environ.get("SPECULAR_PHASE") != "main":
            raise  # the incremental CI workflow keeps its original failure output
        # Refused without writing a request: report why, as the MCP tool's error does.
        print(json.dumps({"status": "refused", "reason": str(exc)}))
        print(exc, file=sys.stderr)
        raise SystemExit(1) from None
    print(json.dumps(result))
