"""Regression tests for the TLC log condenser."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

PARSER = Path(__file__).resolve().parents[2] / "scripts" / "tlc" / "parse_tlc_log.py"


def test_state_diffs_continue_past_state_65(tmp_path: Path) -> None:
    log = tmp_path / "tlc.log"
    states = "".join(f"State {number}: <Next>\n/\\ x = {number}\n\n" for number in range(1, 67))
    log.write_text(
        f"Error: Invariant Good is violated.\n{states}66 states generated, 66 distinct states found.\n",
        encoding="utf-8",
    )

    result = subprocess.run(
        [sys.executable, str(PARSER), str(log)], capture_output=True, text=True, check=True, timeout=10
    )

    assert "State 66:\n  Changed:\n    x:\n      was: 65\n      now: 66" in result.stdout
    assert "\nLINES\n" not in result.stdout
