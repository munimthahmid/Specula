"""IronTLA installation and checker selection, with offline release fixtures."""

from __future__ import annotations

import hashlib
import os
import subprocess
from pathlib import Path

import pytest

from specular import runtime
from specular.ci_identity import check_key
from specular.ci_workflow import CIPipeline

INSTALL_SCRIPT = Path(__file__).resolve().parents[2] / "scripts/tlc/install_irontla.sh"


def executable(path: Path, body: str) -> None:
    path.write_text(f"#!/bin/sh\n{body}\n")
    path.chmod(0o755)


def test_irontla_pins_custom_build_and_distinguishes_ci_settings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    binary = tmp_path / "custom build"
    executable(binary, "echo 'IronTLA 1.0.8'")
    monkeypatch.setenv("SPECULAR_IRONTLA_BIN", "./custom build")
    monkeypatch.setenv("SPECULAR_IRONTLA_GPU", "off")
    monkeypatch.delenv("SPECULAR_IRONTLA_FLAGS", raising=False)

    def pipeline() -> CIPipeline:
        p = CIPipeline()
        assert p.parse_args(["--incremental", f"--ci-dir={tmp_path}", "--checker=irontla", "--model=test"]) is None
        return p

    first = pipeline()
    assert first._resolve_checker() == binary
    key = check_key(first, "")
    assert key and first.checker_version and "IronTLA 1.0.8" in first.checker_version
    monkeypatch.setenv("SPECULAR_IRONTLA_GPU", "on")
    gpu = check_key(pipeline(), "")
    assert gpu and gpu != key
    monkeypatch.setenv("SPECULAR_IRONTLA_GPU", "off")
    monkeypatch.setenv("SPECULAR_IRONTLA_FLAGS", "--compact")
    compact = check_key(pipeline(), "")
    assert compact and compact != key
    executable(binary, "# Rebuilt with the same version\necho 'IronTLA 1.0.8'")
    rebuilt = check_key(pipeline(), "")
    assert rebuilt and rebuilt != compact
    monkeypatch.chdir(tmp_path.parent)
    assert first._resolve_checker() == binary
    with pytest.raises(ValueError, match="SPECULAR_IRONTLA_BIN"):
        runtime.native_checker("irontla")


@pytest.fixture
def release(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("PATH", f"{tmp_path}:{os.environ['PATH']}")
    monkeypatch.setenv("IRONTLA_DIR", str(tmp_path / "tools"))
    monkeypatch.setenv("IRONTLA_VERSION", "latest")
    monkeypatch.setenv("RELEASE", str(tmp_path))
    executable(tmp_path / "uname", 'if [ "$1" = -s ]; then echo Linux; else echo x86_64; fi')
    executable(
        tmp_path / "curl",
        'if [ "$1" = -fsSI ]; then echo "Location: https://github.com/miolini/irontla/releases/tag/v1.0.8"; exit 0; fi\n'
        'if [ "$2" != -o ]; then exit 2; fi\n'
        'cp "$RELEASE/$(basename "$4")" "$3"',
    )
    return tmp_path


def checksum(asset: Path) -> str:
    return f"{hashlib.sha256(asset.read_bytes()).hexdigest()}  {asset.name}\n"


def install(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["bash", str(INSTALL_SCRIPT), *args], capture_output=True, text=True, timeout=10)


def test_installer_checks_release_and_replaces_only_working_builds(release: Path) -> None:
    dest = release / "tools/irontla"
    help_result = install("--help")
    assert help_result.returncode == 0 and "IRONTLA_VERSION" in help_result.stdout
    assert not dest.parent.exists()

    binary = release / "irontla-v1.0.8-x86_64-linux"
    executable(binary, 'test "$1" = -version || exit 1\necho "IronTLA 1.0.8"')
    sums = release / "SHA256SUMS.txt"
    sums.write_text(checksum(binary))
    result = install()
    assert result.returncode == 0, result.stderr
    assert os.access(dest, os.X_OK)
    original = dest.read_bytes()
    assert original == binary.read_bytes()

    executable(binary, "exit 132")
    bad_hash = install("--version", "1.0.8")
    assert bad_hash.returncode != 0 and "SHA-256 mismatch" in bad_hash.stderr
    assert dest.read_bytes() == original
    sums.write_text(checksum(binary))
    incompatible = install("--version", "v1.0.8")
    assert incompatible.returncode != 0 and "132" in incompatible.stderr
    assert dest.read_bytes() == original
