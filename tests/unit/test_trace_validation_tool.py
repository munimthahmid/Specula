"""The trace-validation tools' reading of TLC output, and where TLC keeps its state files."""

from __future__ import annotations

import asyncio
import importlib
import os
import sys
import tempfile
from pathlib import Path
from typing import Any

import pytest

TOOL_SRC = Path(__file__).resolve().parents[2] / "tools/trace_debugger/src"
if str(TOOL_SRC) not in sys.path:
    sys.path.insert(0, str(TOOL_SRC))

PASSED = """\
Computing initial states...
Finished computing initial states: 1 distinct state generated at 2026-11-30 17:51:11.
Progress(12) at 2026-11-30 17:51:11: 3 states generated, 3 distinct states found, 1 states left on queue.
Model checking completed. No error has been found.
40 states generated, 40 distinct states found, 0 states left on queue.
The depth of the complete state graph search is 40.
"""

NO_INITIAL_STATE = """\
Computing initial states...
Finished computing initial states: 0 distinct states generated at 2026-11-30 17:51:11.
Progress(1) at 2026-11-30 17:51:11: 0 states generated, 0 distinct states found, 0 states left on queue.
Checking temporal properties for the complete state space with 0 total distinct states at (2026-11-30 17:51:11)
Model checking completed. No error has been found.
0 states generated, 0 distinct states found, 0 states left on queue.
The depth of the complete state graph search is 0.
"""


def parse(output: str) -> dict[str, Any]:
    handler = importlib.import_module("tla_mcp.handlers.trace_validation").TraceValidationHandler()
    result: dict[str, Any] = handler._parse_output(output)
    return result


def test_a_matched_trace_passes_with_its_final_state_count() -> None:
    assert parse(PASSED) == {"status": "success", "states_generated": 40, "message": "Trace validation passed"}


def test_a_trace_spec_without_an_initial_state_is_not_a_pass() -> None:
    result = parse(NO_INITIAL_STATE)
    assert result["status"] == "trace_mismatch"
    assert result["failed_trace_line"] == 0 and result["states_generated"] == 0
    assert "no initial state" in result["suggestion"] and "TraceInit" in result["suggestion"]


def test_zero_states_without_the_initial_state_line_is_not_a_pass_either() -> None:
    output = "Model checking completed. No error has been found.\n0 states generated, 0 distinct states found.\n"
    assert parse(output)["status"] == "trace_mismatch"


def test_a_pass_without_a_state_count_stays_a_pass() -> None:
    result = parse("Model checking completed. No error has been found.\n")
    assert result == {"status": "success", "states_generated": 0, "message": "Trace validation passed"}


def test_the_parallel_tool_counts_a_trace_without_an_initial_state_as_failed() -> None:
    handler = importlib.import_module("tla_mcp.handlers.trace_validation_parallel").ParallelTraceValidationHandler()
    condensed = handler._condense_result(parse(NO_INITIAL_STATE))
    assert condensed["status"] == "trace_mismatch" and "TraceInit" in condensed["suggestion"]


# Logs the state directory it is given, if that exists, then passes the trace or hangs until the tool stops it.
FAKE_JAVA = """\
#!/bin/sh
while [ "$1" != -metadir ]; do shift; done
[ -d "$2" ] && echo "$2" >> "$STATE_DIR_LOG"
[ "$JSON" = hang.ndjson ] && exec sleep 60
echo "Model checking completed. No error has been found."
"""


def run_tool(module: str, handler: str, **arguments: Any) -> dict[str, Any]:
    tool = getattr(importlib.import_module(f"tla_mcp.handlers.{module}"), handler)()
    common = {"spec_file": "Trace.tla", "config_file": "Trace.cfg", "tla_jar": "a.jar", "community_jar": "b.jar"}
    result: dict[str, Any] = asyncio.run(tool.execute({**common, **arguments}))
    return result


@pytest.fixture
def state_dir_log(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Put the fake java on PATH and TMPDIR at tmp_path/tmp; return the log of the state directories."""
    java = tmp_path / "bin/java"
    java.parent.mkdir()
    java.write_text(FAKE_JAVA)
    java.chmod(0o755)
    (tmp_path / "tmp").mkdir()
    monkeypatch.setenv("PATH", f"{java.parent}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("STATE_DIR_LOG", str(tmp_path / "state-dirs"))
    monkeypatch.setenv("TMPDIR", str(tmp_path / "tmp"))
    monkeypatch.setattr(tempfile, "tempdir", None)  # Python caches TMPDIR on first use.
    monkeypatch.delenv("TLC_STATE_DIR", raising=False)
    return tmp_path / "state-dirs"


def assert_removed(log: Path, parent: Path, count: int) -> None:
    used = [Path(line) for line in log.read_text().splitlines()]
    assert len(set(used)) == count and {path.parent for path in used} == {parent}
    assert list(parent.iterdir()) == []


@pytest.mark.parametrize("variable", ["TMPDIR", "TLC_STATE_DIR"])
def test_each_trace_gets_its_own_state_directory_that_is_removed(
    variable: str, state_dir_log: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    parent = tmp_path / "tmp"
    if variable == "TLC_STATE_DIR":
        parent = tmp_path / "states"
        parent.mkdir()
        # A relative path is relative to the server, not to the work_dir that TLC runs in.
        monkeypatch.chdir(tmp_path)
        monkeypatch.setenv(variable, "states")
    one = run_tool("trace_validation", "TraceValidationHandler", trace_file="a.ndjson", work_dir=str(tmp_path / "bin"))
    assert one["status"] == "success"
    both = run_tool(
        "trace_validation_parallel",
        "ParallelTraceValidationHandler",
        trace_files=["b.ndjson", "c.ndjson"],
        work_dir=str(tmp_path / "bin"),
    )
    assert both["passed"] == 2
    assert_removed(state_dir_log, parent, 3)


def test_the_state_directory_is_removed_after_a_timeout(state_dir_log: Path, tmp_path: Path) -> None:
    with pytest.raises(Exception, match="timed out"):
        run_tool(
            "trace_validation", "TraceValidationHandler", trace_file="hang.ndjson", work_dir=str(tmp_path), timeout=5
        )
    assert_removed(state_dir_log, tmp_path / "tmp", 1)
