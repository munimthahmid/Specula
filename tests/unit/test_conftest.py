"""The shared test settings themselves."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path


def test_no_specular_setting_is_inherited() -> None:
    assert [name for name in os.environ if name.startswith("SPECULAR_")] == []


def test_settings_of_an_outer_run_do_not_reach_the_tests(tmp_path: Path) -> None:
    probe = f"{Path(__file__).resolve()}::{test_no_specular_setting_is_inherited.__name__}"
    proc = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", probe],
        cwd=Path(__file__).resolve().parents[2],
        env={**os.environ, "SPECULAR_RUN_DIR": str(tmp_path), "SPECULAR_WORK_DIR": str(tmp_path)},
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 0, proc.stdout
