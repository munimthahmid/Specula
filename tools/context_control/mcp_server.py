#!/usr/bin/env python3
"""Expose the CI context request without taking ownership of the native session."""

import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))

from mcp.server.fastmcp import FastMCP

from specular.context_control import (
    COMPACTION_AGENTS,
    CONFIRMATION_DESCRIPTION,
    TOOL_DESCRIPTION,
    TOOL_NAME,
    request_compaction,
    request_confirmation,
)

server = FastMCP("specular_context")


if os.environ.get("SPECULAR_CONTEXT_AGENT") in COMPACTION_AGENTS:
    server.add_tool(request_compaction, name=TOOL_NAME, description=TOOL_DESCRIPTION)


@server.tool(description=CONFIRMATION_DESCRIPTION)
def request_bug_confirmation() -> dict[str, str]:
    return request_confirmation()


if __name__ == "__main__":
    server.run()
