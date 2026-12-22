"""On/off switches accept only on or off, in any letter case, and stop on anything else."""

from __future__ import annotations

import contextlib
import io
import os
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path

import pytest

from specular import delegation, notes, output_contract, phaselib, progress, quota, rules
from specular.adapters.utils import pricing, sandbox, switches

ROOT = Path(__file__).resolve().parents[2]
INVALID = ["1", "0", "true", "false", "yes", "no", "enabled", " on", "off "]


@pytest.fixture(autouse=True)
def _clean_switches(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in switches.DEFAULTS:
        monkeypatch.delenv(name, raising=False)


@pytest.mark.parametrize("name", list(switches.DEFAULTS))
def test_on_and_off_in_any_letter_case(name: str, monkeypatch: pytest.MonkeyPatch) -> None:
    assert switches.on(name) is switches.DEFAULTS[name]
    for value, expected in (("", switches.DEFAULTS[name]), ("on", True), ("ON", True), ("On", True)):
        monkeypatch.setenv(name, value)
        assert switches.on(name) is expected
    for value in ("off", "OFF", "Off"):
        monkeypatch.setenv(name, value)
        assert switches.on(name) is False


@pytest.mark.parametrize("name", list(switches.DEFAULTS))
@pytest.mark.parametrize("value", INVALID)
def test_any_other_value_stops_with_the_variable_name(name: str, value: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(name, value)
    with pytest.raises(SystemExit) as raised:
        switches.on(name)
    assert str(raised.value).startswith(f"{name} must be on or off, not {value!r}.")


def test_sandbox_error_says_how_to_run_without_the_sandbox() -> None:
    message = switches.error("SPECULAR_SANDBOX", {"SPECULAR_SANDBOX": "1"})
    assert message == (
        "SPECULAR_SANDBOX must be on or off, not '1'. "
        "To run without the sandbox, set SPECULAR_SANDBOX=off or leave it unset."
    )
    assert "sandbox" not in (switches.error("SPECULAR_RULES", {"SPECULAR_RULES": "1"}) or "")


def test_explicit_environment_is_read_instead_of_the_process_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SPECULAR_SANDBOX", "1")
    assert switches.on("SPECULAR_SANDBOX", {"SPECULAR_SANDBOX": "ON"})
    assert switches.error("SPECULAR_SANDBOX", {}) is None


def test_startup_check_reports_every_invalid_switch() -> None:
    err = io.StringIO()
    with contextlib.redirect_stderr(err), pytest.raises(SystemExit) as raised:
        switches.exit_on_invalid({"SPECULAR_RULES": "1", "SPECULAR_PROGRESS": "0", "SPECULAR_STOP_GATE": "OFF"})
    assert raised.value.code == 1
    assert err.getvalue() == (
        "SPECULAR_PROGRESS must be on or off, not '0'.\nSPECULAR_RULES must be on or off, not '1'.\n"
    )


def test_startup_check_passes_valid_and_unrelated_values() -> None:
    switches.exit_on_invalid({name: "On" for name in switches.DEFAULTS} | {"SPECULAR_MODEL": "1"})
    switches.exit_on_invalid({})


READERS: list[tuple[str, Callable[[], object]]] = [
    ("SPECULAR_SANDBOX", lambda: sandbox.wrap(["agent"], "/w")),
    ("SPECULAR_SANDBOX", lambda: sandbox.warn_unsupported(["kiro-cli"])),
    ("SPECULAR_SANDBOX", lambda: sandbox.runs_sandboxed("codex")),
    ("SPECULAR_SANDBOX", lambda: phaselib._pin_sandbox_config(dict(os.environ), Path.cwd())),
    ("SPECULAR_PROGRESS", progress.enabled),
    ("SPECULAR_RULES", rules.enabled),
    ("SPECULAR_NOTES", notes.enabled),
    ("SPECULAR_DELEGATION", delegation.enabled),
    ("SPECULAR_STRICT_OUTPUTS", output_contract.strict),
    ("SPECULAR_COPILOT_QUOTA", lambda: quota.check_for_agent("copilot-cli")),
    ("SPECULAR_CURSOR_QUOTA", lambda: quota.check_for_agent("cursor-cli")),
    ("SPECULAR_PRICING_AUTO_UPDATE", pricing.load_prices),
]


@pytest.mark.parametrize(("name", "read"), READERS)
def test_every_reader_stops_on_an_invalid_value(
    name: str, read: Callable[[], object], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(name, "1")
    with pytest.raises(SystemExit, match=f"^{name} must be on or off"):
        read()


def test_quota_checks_turn_on_with_on(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SPECULAR_COPILOT_QUOTA", "ON")
    monkeypatch.setenv("SPECULAR_CURSOR_QUOTA", "on")
    assert quota.check_for_agent("copilot-cli") is quota.QUOTA_CHECKS["copilot-cli"]
    assert quota.check_for_agent("cursor-cli") is quota.QUOTA_CHECKS["cursor-cli"]
    assert quota.no_check_reason("cursor-cli") == "off unless SPECULAR_CURSOR_QUOTA=on"


def _run(cmd: list[str], **env: str) -> subprocess.CompletedProcess[str]:
    clean = {k: v for k, v in os.environ.items() if k not in switches.DEFAULTS}
    return subprocess.run(cmd, cwd=ROOT, env=clean | env, capture_output=True, text=True, timeout=60)


@pytest.mark.parametrize(
    "cmd",
    [
        [sys.executable, "-m", "specular.cli", "--version"],
        ["bash", "scripts/launch/launch_pipeline.sh", "--help"],
        ["bash", "scripts/launch/launch_code_analysis.sh", "--help"],
        ["bash", "scripts/launch/launch_github_ci.sh", "--help"],
        ["bash", "scripts/exp/scheduler.sh", "--help"],
    ],
)
def test_entry_points_stop_before_running(cmd: list[str]) -> None:
    bad = _run(cmd, SPECULAR_SANDBOX="1", SPECULAR_STOP_GATE="0")
    assert bad.returncode == 1
    assert bad.stdout == ""
    assert bad.stderr == (
        "SPECULAR_SANDBOX must be on or off, not '1'. "
        "To run without the sandbox, set SPECULAR_SANDBOX=off or leave it unset.\n"
        "SPECULAR_STOP_GATE must be on or off, not '0'.\n"
    )
    assert _run(cmd, SPECULAR_SANDBOX="OFF", SPECULAR_STOP_GATE="Off").returncode == 0


def test_shell_adapters_can_run_the_check_by_path() -> None:
    script = str(ROOT / "src" / "specular" / "adapters" / "utils" / "switches.py")
    bad = _run([sys.executable, "-I", script], SPECULAR_NOTES="yes")
    assert (bad.returncode, bad.stderr) == (1, "SPECULAR_NOTES must be on or off, not 'yes'.\n")
    assert _run([sys.executable, "-I", script], SPECULAR_NOTES="ON").returncode == 0
