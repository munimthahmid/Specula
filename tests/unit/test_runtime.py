"""Runtime policy tests with no network, Java, providers or package installs."""

from __future__ import annotations

import contextlib
import errno
import json
import os
import sys
from pathlib import Path
from unittest.mock import Mock, patch

import pytest

from specular import jars, layout, registrations, runtime, skill_refs
from specular.adapters.utils.run_lock import inherited_run_lock_fds
from specular.pipelinelib import Pipeline


@pytest.mark.parametrize(
    ("release", "shown"),
    [
        ("6.6.87.2-microsoft-standard-WSL2\n", True),
        ("5.10.16.3-microsoft-standard-WSL2\n", True),
        ("4.19.128-microsoft-standard\n", True),
        ("4.4.0-19041-Microsoft\n", False),
        ("6.8.0-50-generic\n", False),
    ],
)
def test_wsl2_space_note(tmp_path: Path, release: str, shown: bool) -> None:
    path = tmp_path / "osrelease"
    path.write_text(release)
    assert (runtime.wsl2_space_note(path) is not None) is shown


def test_wsl2_space_note_without_proc(tmp_path: Path) -> None:
    assert runtime.wsl2_space_note(tmp_path / "missing") is None


def test_custom_claude_command(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    command = tmp_path / "my cli"
    command.symlink_to(sys.executable)
    monkeypatch.setenv("PATH", str(tmp_path))
    for value in (command.name, str(command)):
        monkeypatch.setenv("SPECULAR_CLAUDE_COMMAND", value)
        runtime.check_agents({"claude-code"})
        registrations.show_claude_profile(tmp_path, "project")
        assert f"'{value}' mcp get tracedebugger" in capsys.readouterr().out
    monkeypatch.setenv("SPECULAR_CLAUDE_COMMAND", "")
    with pytest.raises(ValueError, match="Cannot find claude on PATH"):
        runtime.check_agents({"claude-code"})
    (tmp_path / "claude").symlink_to(sys.executable)
    monkeypatch.setenv("SPECULAR_CLAUDE_COMMAND", "missing-cli")
    with pytest.raises(ValueError, match="Cannot find missing-cli"):
        runtime.check_agents({"claude-code"})


@pytest.fixture()
def tools(tmp_path: Path) -> runtime.Runtime:
    manager = runtime.Runtime(tmp_path)
    for name in runtime.TOOLS:
        folder = tmp_path / "tools" / name
        folder.mkdir(parents=True)
        (folder / "requirements.txt").write_text("mcp<2")
        (folder / "mcp_server.py").touch()
        python = manager.output(name)
        python.parent.mkdir(parents=True)
        python.symlink_to(sys.executable)
        (folder / ".venv/pyvenv.cfg").touch()
        (folder / f".venv/lib/python{sys.version_info.major}.{sys.version_info.minor}/site-packages/mcp").mkdir(
            parents=True
        )
    (tmp_path / "tools/cfa/src/main").mkdir(parents=True)
    (tmp_path / "tools/cfa/pom.xml").touch()
    for name in (*jars.RELEASES, "cfa"):
        output = manager.output(name)
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_bytes(b"verified")
    return manager


def adopt(tools: runtime.Runtime) -> None:
    with patch.object(tools, "verify") as verify, patch.object(jars, "smoke") as smoke:
        assert not tools.inspect()
        assert verify.call_count == len(runtime.ALL)
        smoke.assert_called_once()
    tools.save()


def test_discover_and_reuse_without_subprocesses(tools: runtime.Runtime) -> None:
    adopt(tools)
    with patch("subprocess.run", side_effect=AssertionError), patch.object(runtime, "VERSION", "1.7"):
        assert not runtime.Runtime(tools.root).inspect()
    (tools.path / "tools/tlc_tools/requirements.txt").write_text("mcp==1.1")
    assert tools.inspect() == {"tlc_tools": "Requirements changed"}
    (tools.path / "tools/cfa/src/main/A.java").touch()
    assert set(tools.inspect()) == {"cfa", "tlc_tools"}


def test_tool_venv_can_use_another_python(tools: runtime.Runtime) -> None:
    # Checkout venvs often predate the CLI's interpreter. Tools run with their own Python.
    for name in runtime.TOOLS:
        lib = tools.output(name).parents[1] / "lib"
        (lib / f"python{sys.version_info.major}.{sys.version_info.minor}").rename(lib / "python3.9")
    adopt(tools)
    with patch("subprocess.run", side_effect=AssertionError):
        assert not runtime.Runtime(tools.root).inspect()


def test_old_analyzer_check_is_repeated_once_without_rebuilding(tools: runtime.Runtime) -> None:
    adopt(tools)
    del tools.records["cfa"]["check_version"]
    tools.save()
    tools = runtime.Runtime(tools.root)
    with patch.object(jars, "smoke", side_effect=ValueError("unsupported vav")):
        assert tools.inspect() == {"cfa": "unsupported vav"}
        assert "check_version" not in tools.records["cfa"]
    with patch.object(jars, "smoke") as smoke:
        assert not tools.inspect()
        smoke.assert_called_once_with(tools.files, cfa=tools.output("cfa"))
    tools.save()
    with patch("subprocess.run", side_effect=AssertionError):
        assert not runtime.Runtime(tools.root).inspect()


@pytest.mark.parametrize(
    ("status", "output"),
    [
        (1, "Invalid algorithm: vav"),
        (0, "No issues found."),
        (0, "[MISSING] Step branch 1: Variables not assigned: [x]"),
    ],
)
def test_formatting_alone_is_not_a_working_analyzer(tmp_path: Path, status: int, output: str) -> None:
    def java(args: list[str], *, cwd: Path, **kwargs: object) -> Mock:
        if "--algorithm" not in args:
            (cwd / "Result.tla").write_text("formatted")
            return Mock(returncode=0, stdout="")
        assert args[-2:] == ["--algorithm", "vav"]
        return Mock(returncode=status, stdout=output)

    with patch("subprocess.run", side_effect=java), pytest.raises(ValueError, match="vav"):
        jars.smoke({jars.TLC: tmp_path / jars.TLC}, cfa=tmp_path / jars.CFA)


def test_selected_conflict_is_not_success(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    config = tmp_path / "config.toml"
    entries = {name: registrations.expected(tmp_path, name) for name in registrations.SERVERS}
    entries["tracedebugger"]["command"] = "/other/python"
    original = "".join(
        f'[mcp_servers.{name}]\ncommand = "{entry["command"]}"\nargs = {json.dumps(entry["args"])}\n'
        f'[mcp_servers.{name}.env]\nSPECULAR_ROOT = "{tmp_path}"\n'
        for name, entry in entries.items()
    )
    config.write_text(original)
    assert not registrations.diagnose(tmp_path, tmp_path)
    registrations.remember(tmp_path, config)
    assert registrations.diagnose(tmp_path, tmp_path)
    assert config.read_text() == original
    config.write_text("invalid TOML")
    assert registrations.diagnose(tmp_path, tmp_path)


def test_disabled_codex_integrations_are_not_repaired_silently(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    config = tmp_path / "config.toml"
    skill = tmp_path / "skills/code_analysis"
    skill.mkdir(parents=True)
    (skill / "SKILL.md").write_text("---\nname: code-analysis\n---\n")
    content = "".join(
        f'[mcp_servers.{name}]\ncommand = "{entry["command"]}"\nargs = {json.dumps(entry["args"])}\n'
        f'[mcp_servers.{name}.env]\nSPECULAR_ROOT = "{tmp_path}"\n'
        for name in registrations.SERVERS
        for entry in [registrations.expected(tmp_path, name)]
    )
    registrations.remember(tmp_path, config)
    config.write_text(content)
    with patch("specular.skill_refs.codex_plugin_status", return_value="absent"):
        assert not registrations.diagnose(tmp_path, tmp_path)
        disabled = content.replace("[mcp_servers.tracedebugger]", "[mcp_servers.tracedebugger]\nenabled=false")
        config.write_text(disabled)
        assert registrations.diagnose(tmp_path, tmp_path)
        with pytest.raises(ValueError, match="disabled"):
            registrations.reuse(tmp_path, tmp_path, "codex", "tracedebugger")
        assert config.read_text() == disabled
        config.write_text(content)
        local = tmp_path / ".codex/config.toml"
        local.parent.mkdir()
        local.write_text('[[skills.config]]\nname="code-analysis"\nenabled=false\n')
        assert registrations.diagnose(tmp_path, tmp_path)
        local.write_text('[[skills.config]]\nname="code-analysis"\nenabled=true\n')
        assert not registrations.diagnose(tmp_path, tmp_path)
        link = tmp_path / ".agents/skills/code-analysis"
        link.parent.mkdir(parents=True)
        link.symlink_to(skill)
        local.write_text(f'[[skills.config]]\npath="{link / "SKILL.md"}"\nenabled=false\n')
        assert registrations.diagnose(tmp_path, tmp_path)


def test_disabled_standalone_path_does_not_disable_plugin(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    link = tmp_path / ".agents/skills/code-analysis"
    link.parent.mkdir(parents=True)
    link.symlink_to(skill_refs.SKILLS_ROOT / "code_analysis")
    config = tmp_path / "config.toml"
    config.write_text(f'[[skills.config]]\npath="{link / "SKILL.md"}"\nenabled=false\n')
    registrations.remember(tmp_path, config, plugin=True)
    prompt = skill_refs.prompt_skill_ids("code-analysis")
    with patch.object(skill_refs, "codex_plugin_status", return_value="enabled"):
        assert not registrations.diagnose(tmp_path, tmp_path)
        assert "$specular-codex:code-analysis" in skill_refs.materialize_skill_refs(prompt, "codex", cwd=tmp_path)
    with (
        patch.object(skill_refs, "codex_plugin_status", return_value="absent"),
        pytest.raises(ValueError, match="disabled"),
    ):
        skill_refs.materialize_skill_refs(prompt, "codex", cwd=tmp_path)


def test_plugin_checks_effective_conflicts_without_requiring_standalone_entries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    path = tmp_path / "config.toml"
    registrations.remember(tmp_path, path, plugin=True)
    with patch("specular.skill_refs.codex_plugin_status", return_value="enabled") as status:
        assert not registrations.diagnose(tmp_path, tmp_path)
        status.return_value = "unknown"
        assert registrations.diagnose(tmp_path, tmp_path)
        status.return_value = "enabled"
        path.write_text('[[skills.config]]\nname="specular-codex:code-analysis"\nenabled=false\n')
        assert registrations.diagnose(tmp_path, tmp_path)
        path.write_text('[mcp_servers.tracedebugger]\ncommand = "/other/server"')
        assert registrations.diagnose(tmp_path, tmp_path)
        path.unlink()
        registrations.remember(tmp_path, path)
        assert registrations.diagnose(tmp_path, tmp_path)
        assert status.call_count == 4


def test_claude_inspection_uses_selected_profile(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("CLAUDE_ALIAS", "work profile")
    project = tmp_path / "two words"
    registrations.show_claude_profile(project, "claude")
    message = capsys.readouterr().out
    assert f"Configuration (user): {tmp_path}/.work profile/.claude.json" in message
    assert f"CLAUDE_CONFIG_DIR='{tmp_path}/.work profile' claude mcp get tracedebugger" in message
    registrations.show_claude_profile(project, "project")
    assert f"cd '{project}' && CLAUDE_CONFIG_DIR=" in capsys.readouterr().out


def test_claude_check_explains_two_existing_profiles(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("CLAUDE_ALIAS", raising=False)
    plain = tmp_path / ".claude.json"
    plain.write_text("{}")
    profile = tmp_path / ".claude"
    profile.mkdir()
    config = profile / ".claude.json"
    servers = {name: registrations.expected(tmp_path, name) for name in registrations.SERVERS}
    config.write_text(json.dumps({"mcpServers": servers}))
    registrations.remember(tmp_path, config)

    assert not registrations.diagnose(tmp_path, tmp_path)
    output = capsys.readouterr().out
    assert f"Configuration (user): {config}" in output
    assert "do not need to copy servers" in output
    assert f"CLAUDE_CONFIG_DIR={profile} claude mcp get tracedebugger" in output
    assert plain.read_text() == "{}"
    config.unlink()
    assert registrations.diagnose(tmp_path, tmp_path)
    assert str(config) in capsys.readouterr().out


def test_repair_removes_only_recorded_empty_backup(tools: runtime.Runtime) -> None:
    adopt(tools)
    directory = tools.path / "tools/tlc_tools"
    backup = directory / ".specular-repair-empty"
    backup.mkdir()
    unrelated = directory / ".specular-repair-other"
    unrelated.mkdir()
    tools.records["tlc_tools"]["pending"] = backup.name
    tools.save()
    with patch.object(tools, "verify"), patch.object(jars, "smoke"):
        tools.repair()
    assert not backup.exists()
    assert unrelated.exists()


def test_recovery_preserves_linked_backup(tools: runtime.Runtime) -> None:
    adopt(tools)
    backup = tools.path / "tools/tlc_tools/.specular-repair-link"
    other = tools.path / "other"
    (other / "previous").mkdir(parents=True)
    backup.symlink_to(other)
    tools.records["tlc_tools"]["pending"] = backup.name
    tools.save()
    with patch.object(tools, "verify"), patch.object(jars, "smoke"):
        tools.repair()
    assert backup.is_symlink() and (other / "previous").is_dir()


def test_java_error_includes_cause_and_path(tmp_path: Path) -> None:
    files = {name: tmp_path / "Team 🦊" / name for name in jars.RELEASES}
    failure = "java.lang.IllegalArgumentException: Error decoding percent encoded characters"
    with (
        patch(
            "subprocess.run",
            return_value=Mock(returncode=1, stdout="Error: A JNI error\n" + failure + "\n" + "frame\n" * 300),
        ),
        pytest.raises(ValueError) as error,
    ):
        jars.smoke(files)
    assert failure in str(error.value)
    assert str(tmp_path / "Team 🦊") in str(error.value)
    assert len(str(error.value)) < 1700
    files[jars.TLC] = tmp_path / "bad:path" / jars.TLC
    with patch("subprocess.run", side_effect=AssertionError), pytest.raises(ValueError, match="classpath"):
        jars.smoke(files)


@pytest.mark.parametrize("code", [errno.ENOSPC, errno.EFBIG, errno.EDQUOT, errno.EACCES])
def test_failed_download_identifies_destination(tmp_path: Path, code: int) -> None:
    with (
        patch("urllib.request.urlopen", side_effect=OSError(code, os.strerror(code))),
        pytest.raises((ValueError, OSError)) as error,
    ):
        jars.install(tmp_path)
    assert str(tmp_path / jars.TLC) in str(error.value)
    assert not list(tmp_path.iterdir())


def test_missing_or_damaged_state_is_not_proof_of_readiness(tools: runtime.Runtime) -> None:
    tools.state.parent.mkdir()
    tools.state.write_text("{")
    tools.reload()
    adopt(tools)
    tools.output("trace_debugger").unlink()
    assert set(tools.inspect()) == {"trace_debugger"}
    with patch.object(runtime, "RUNTIME_VERSION", 99):
        assert runtime.Runtime(tools.root).inspect().keys() == runtime.ALL


def test_failed_install_restores_previous_environment(tools: runtime.Runtime) -> None:
    adopt(tools)
    config = tools.path / "tools/tlc_tools/.venv/pyvenv.cfg"
    inode = config.stat().st_ino
    (tools.path / "tools/tlc_tools/requirements.txt").write_text("mcp==1.0")
    with (
        patch.object(runtime, "command", side_effect=ValueError("offline")),
        pytest.raises(ValueError, match="offline"),
    ):
        tools._rebuild("tlc_tools")
    assert config.stat().st_ino == inode
    assert tools.output("tlc_tools").exists()
    assert "tlc_tools" in runtime.Runtime(tools.root).inspect()


def test_read_only_diagnostics(tools: runtime.Runtime, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HOME", str(tools.path))
    with (
        patch.object(runtime, "Runtime", return_value=tools),
        patch.object(runtime, "prerequisites"),
        patch.object(runtime, "check_java"),
        patch.object(tools, "verify"),
        patch.object(jars, "smoke"),
        patch.object(registrations, "diagnose", return_value=True),
    ):
        assert runtime.setup("--check", tools.path) == 3
        tools.output("spec_analyzer").unlink()
        assert runtime.setup("--check", tools.path) == 1
    assert not tools.state.exists()


def test_leases_are_shared_and_inherited(tmp_path: Path) -> None:
    with runtime.lease(tmp_path):
        (fd,) = inherited_run_lock_fds()
        assert os.path.samefile(fd, tmp_path)
        with (
            runtime.lease(tmp_path),
            pytest.raises(ValueError, match="in use"),
            runtime.lease(tmp_path, exclusive=True),
        ):
            pytest.fail("exclusive access during a run")
        assert inherited_run_lock_fds() == (fd,)
    with runtime.lease(tmp_path, exclusive=True), pytest.raises(ValueError, match="in use"), runtime.lease(tmp_path):
        pytest.fail("launch during setup")
    assert not inherited_run_lock_fds()


@pytest.mark.parametrize("mode", ["ci", "decline", "repair", "redirect", "eof"])
def test_missing_tools_never_launch_early(mode: str, tools: runtime.Runtime, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("CI", raising=False)
    if mode == "ci":
        monkeypatch.setenv("CI", "true")
    with (
        patch.object(runtime, "Runtime", return_value=tools),
        patch.object(tools, "inspect", side_effect=[{"cfa": "missing"}, {}]),
        patch.object(tools, "repair") as repair,
        patch.object(runtime, "prerequisites"),
        patch.object(runtime, "check_java"),
        patch.object(sys.stdin, "isatty", return_value=mode != "redirect"),
        patch.object(sys.stdout, "isatty", return_value=True),
        patch(
            "builtins.input",
            side_effect=EOFError if mode == "eof" else None,
            return_value="n" if mode == "decline" else "y",
        ) as prompt,
        contextlib.ExitStack() as stack,
    ):
        if mode == "repair":
            runtime.preflight(stack, {"validate"}, set())
            repair.assert_called_once_with(runtime.ALL)
            assert inherited_run_lock_fds()
        else:
            with pytest.raises(SystemExit):
                runtime.preflight(stack, {"validate"}, set())
            repair.assert_not_called()
            assert not inherited_run_lock_fds()
        assert prompt.call_count == (0 if mode in {"ci", "redirect"} else 1)


def test_analysis_only_skips_model_tools(tools: runtime.Runtime) -> None:
    with (
        patch.object(runtime, "Runtime", return_value=tools),
        patch.object(tools, "inspect") as inspect,
        contextlib.ExitStack() as stack,
    ):
        runtime.preflight(stack, {"analyze"}, set())
        inspect.assert_not_called()


def test_native_checker_version_and_ci_identity(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from specular.ci_identity import check_key
    from specular.ci_workflow import CIPipeline

    root = tmp_path / "specular_cli/_runtime"
    root.mkdir(parents=True)
    monkeypatch.setattr(runtime, "ROOT", root)
    monkeypatch.setenv("SPECULAR_HOME", str(tmp_path / "tools"))
    monkeypatch.setenv("PATH", str(tmp_path))
    binary = layout.runtime_root(root) / "lib/warpspec"
    binary.parent.mkdir(parents=True)
    binary.write_text('#!/bin/sh\n[ "$1" = --version ] && echo "warpspec 0.4.0"\n')
    binary.chmod(0o755)
    fallback = tmp_path / "warpspec"
    fallback.write_text("#!/bin/sh\necho 'warpspec 0.3.0'\n")
    fallback.chmod(0o755)

    def pipeline() -> CIPipeline:
        p = CIPipeline()
        opts = ["--incremental", f"--ci-dir={tmp_path}", "--checker=warpspec", "--model=test"]
        assert p.parse_args(opts) is None
        return p

    p = pipeline()
    p.run_dir = tmp_path
    p._write_run_meta()
    meta = json.loads((tmp_path / "run.json").read_text())
    assert meta["checker_version"] == "warpspec 0.4.0"
    original = check_key(p, "")
    assert original
    binary.unlink()
    assert check_key(pipeline(), "") != original
    assert pipeline().checker_version == "warpspec 0.3.0"
    fallback.write_text("#!/bin/sh\nexit 1\n")
    assert pipeline().checker_version == "sha256:" + runtime.digest(fallback)
    with patch.object(runtime, "digest", side_effect=OSError):
        assert check_key(pipeline(), "") is None


def test_statehound_ci_identifies_the_selected_engine(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from specular.ci_identity import check_key
    from specular.ci_workflow import CIPipeline

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(runtime, "ROOT", tmp_path / "checkout")
    runtime.ROOT.mkdir()
    monkeypatch.setenv("PATH", str(tmp_path))
    checker = tmp_path / "statehound"
    checker.write_text(
        "#!/bin/sh\n"
        'hash=$("$STATEHOUND_EVERYSTATE") || exit 1\n'
        'echo "statehound 0.4.2 (engine: everystate 0.4.1, sha256:$hash)"\n'
    )
    checker.chmod(0o755)
    engine = tmp_path / "custom engine"
    monkeypatch.setenv("STATEHOUND_EVERYSTATE", "./custom engine")

    def pipeline() -> CIPipeline:
        p = CIPipeline()
        assert p.parse_args(["--incremental", f"--ci-dir={tmp_path}", "--checker=statehound", "--model=test"]) is None
        return p

    engine.write_text("#!/bin/sh\necho " + "a" * 64 + "\n")
    engine.chmod(0o755)
    first = pipeline()
    original = check_key(first, "")
    assert original and first.checker_version and "a" * 64 in first.checker_version
    engine.write_text("#!/bin/sh\necho " + "b" * 64 + "\n")
    changed = check_key(pipeline(), "")
    assert changed and changed != original
    # Older wrappers and failed version probes cannot identify the engine.
    for body in ("echo 'statehound 0.4.1'", "exit 1"):
        checker.write_text(f"#!/bin/sh\n{body}\n")
        assert check_key(pipeline(), "") is None


def test_rejected_preflight_does_not_create_run(tmp_path: Path) -> None:
    p = Pipeline()
    assert p.parse_args(["--run-id=untouched", "example"]) is None
    with (
        contextlib.ExitStack() as stack,
        patch.object(p, "run_storage_root", return_value=tmp_path),
        patch.object(runtime, "check_agents", side_effect=ValueError("missing CLI")),
        pytest.raises(SystemExit, match="missing CLI"),
    ):
        p._runtime_stack = stack
        p.resolve_run_dir(acquire_lock=True)
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize("agent", ["claude", "project", "cursor", "kiro", "agy", "copilot", "codex"])
def test_registration_repair_preserves_custom_entries(
    tmp_path: Path, agent: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    for name in ("CLAUDE_ALIAS", "COPILOT_HOME", "CODEX_HOME", "SPECULAR_HOME"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))
    root = tmp_path / "specular_cli/_runtime"
    (root / "src").mkdir(parents=True)
    current = layout.runtime_root(root)
    old = current.with_name("1.6.0-" + current.name)
    old.mkdir(parents=True)
    (old / "src").symlink_to(root / "src")
    name = "tracedebugger"
    path = registrations.locations(tmp_path)[agent]
    path.parent.mkdir(exist_ok=True, parents=True)
    assert registrations.reuse(root, tmp_path, agent, name) == 0
    entry = registrations.expected(old, name)
    entry["env"]["CUSTOM"] = "keep"
    if agent == "codex":
        path.write_text(
            f'[mcp_servers.{name}]\ncommand = "{entry["command"]}"\nargs = {json.dumps(entry["args"])}\n'
            f'[mcp_servers.{name}.env]\nSPECULAR_ROOT = "{old}"\nCUSTOM = "keep"\n'
        )
    else:
        path.write_text(json.dumps({"mcpServers": {name: entry}, "other": True}))
    original = path.read_bytes()
    assert registrations.diagnose(root, tmp_path)
    with patch.object(sys.stdin, "isatty", return_value=False), pytest.raises(ValueError, match="interactively"):
        registrations.reuse(root, tmp_path, agent, name)
    assert path.read_bytes() == original
    with (
        patch.object(sys.stdin, "isatty", return_value=True),
        patch.object(sys.stdout, "isatty", return_value=True),
        patch("builtins.input", Mock(return_value="y")),
    ):
        assert registrations.reuse(root, tmp_path, agent, name) == 10
    assert registrations.read(path)[2][name]["env"]["CUSTOM"] == "keep"
    assert registrations.reuse(root, tmp_path, agent, name) == 10
    assert not registrations.diagnose(root, tmp_path)
    custom = path.read_bytes().replace(b"/bin/python", b"/bin/custom")
    path.write_bytes(custom)
    with pytest.raises(ValueError, match="conflict"):
        registrations.reuse(root, tmp_path, agent, name)
    assert path.read_bytes() == custom


def test_copilot_migration_requires_an_unrestricted_user_entry(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("COPILOT_HOME", str(tmp_path))
    name = "tracedebugger"
    old = tmp_path / "old"
    entry = registrations.expected(old, name)
    current = registrations.expected(tmp_path, name)
    args = (tmp_path, tmp_path, name, str(tmp_path), current["command"], current["args"][0])
    with (
        patch.object(registrations, "copilot_servers", return_value={name: entry}),
        patch.object(layout, "previous_runtimes", return_value=[old]),
    ):
        entry["source"] = "organization"
        assert registrations.copilot_status(*args) == "conflict:organization"
        entry["source"] = "user"
        entry["tools"] = ["one"]
        assert registrations.copilot_status(*args) == "conflict:user"
        entry["tools"] = ["*"]
        assert registrations.copilot_status(*args) == "stale"
        config = tmp_path / "mcp-config.json"
        original = "{// comment\n" + json.dumps({"mcpServers": {name: entry}})[1:]
        config.write_text(original)
        with pytest.raises(ValueError, match="manually"):
            registrations.reuse(tmp_path, tmp_path, "copilot", name)
        assert config.read_text() == original
        entry.update(current)
        entry["env"] = {"SPECULA_ROOT": str(tmp_path)}
        assert registrations.copilot_status(*args) == "match:user"


def make_checkout(path: Path) -> Path:
    (path / "src/specular").mkdir(parents=True)
    (path / "src/specular/__init__.py").touch()
    (path / "scripts/infra").mkdir(parents=True)
    (path / "scripts/infra/setup.sh").touch()
    return path


def codex_entry(root: Path, name: str) -> str:
    """The layout that `codex mcp add` writes."""
    entry = registrations.expected(root, name)
    return (
        f'[mcp_servers.{name}]\ncommand = "{entry["command"]}"\nargs = {json.dumps(entry["args"])}\n\n'
        f'[mcp_servers.{name}.env]\nSPECULAR_ROOT = "{root}"\nCUSTOM = "keep"\n'
    )


@pytest.mark.parametrize("removed", [False, True])
@pytest.mark.parametrize("agent", ["claude", "project", "cursor", "kiro", "agy", "copilot", "codex"])
def test_setup_offers_to_update_checkout_registrations(
    tmp_path: Path, agent: str, removed: bool, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    for variable in ("CLAUDE_ALIAS", "COPILOT_HOME", "CODEX_HOME", "SPECULAR_HOME"):
        monkeypatch.delenv(variable, raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))
    root = tmp_path / "specular_cli/_runtime"
    (root / "src").mkdir(parents=True)
    current = layout.runtime_root(root)
    checkout = tmp_path / "Specular"
    if not removed:
        make_checkout(checkout)
    name = "spec_analyzer"
    path = registrations.locations(tmp_path)[agent]
    path.parent.mkdir(exist_ok=True, parents=True)
    if agent == "codex":
        path.write_text(codex_entry(checkout, name))
    else:
        entry = {"type": "stdio", **registrations.expected(checkout, name)}
        entry["env"]["CUSTOM"] = "keep"
        path.write_text(json.dumps({"mcpServers": {name: entry}, "other": True}))
    original = path.read_bytes()
    assert registrations.diagnose(root, tmp_path)
    assert f"{agent}: {name} uses {checkout}. Run 'specular setup' to update it." in capsys.readouterr().out
    with patch.object(sys.stdin, "isatty", return_value=False), pytest.raises(ValueError, match="interactively"):
        registrations.reuse(root, tmp_path, agent, name)
    assert path.read_bytes() == original
    for answer in ("n", "y"):
        with (
            patch.object(sys.stdin, "isatty", return_value=True),
            patch.object(sys.stdout, "isatty", return_value=True),
            patch("builtins.input", Mock(return_value=answer)),
            pytest.raises(ValueError, match="interactively") if answer == "n" else contextlib.nullcontext(),
        ):
            assert registrations.reuse(root, tmp_path, agent, name) == 10
        assert f"{agent}: {name} uses {checkout}.\nNew location: {current}\n" in capsys.readouterr().out
        if answer == "n":
            assert path.read_bytes() == original
    if agent == "codex":
        assert path.read_text() == codex_entry(current, name)
    else:
        updated = registrations.read(path)[1]
        assert updated["other"] is True
        assert updated["mcpServers"][name] == {
            "type": "stdio",
            **registrations.expected(current, name),
            "env": {"SPECULAR_ROOT": str(current), "CUSTOM": "keep"},
        }
    assert registrations.reuse(root, tmp_path, agent, name) == 10
    assert not registrations.diagnose(root, tmp_path)


def test_foreign_registrations_still_conflict(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    for variable in ("CLAUDE_ALIAS", "COPILOT_HOME", "CODEX_HOME", "SPECULAR_HOME"):
        monkeypatch.delenv(variable, raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))
    root = tmp_path / "specular_cli/_runtime"
    (root / "src").mkdir(parents=True)
    checkout = make_checkout(tmp_path / "Specular")
    other = tmp_path / "other"
    other.mkdir()
    mirror = layout.runtime_root(root).with_name("0" * 16)
    mirror.mkdir(parents=True)
    (mirror / "src").symlink_to(checkout / "src")
    (mirror / "scripts").symlink_to(checkout / "scripts")
    name = "tracedebugger"
    custom = registrations.expected(checkout, name)
    custom["command"] = "/usr/bin/python3"
    path = registrations.locations(tmp_path)["claude"]
    path.parent.mkdir()
    bundle = tmp_path / "removed/specular_cli/_runtime"
    for entry in (*(registrations.expected(location, name) for location in (other, mirror, bundle)), custom):
        path.write_text(json.dumps({"mcpServers": {name: entry}}))
        original = path.read_bytes()
        with pytest.raises(ValueError, match="conflict"):
            registrations.reuse(root, tmp_path, "claude", name)
        assert path.read_bytes() == original
        assert not registrations.diagnose(root, tmp_path)
        assert "uses a different configuration" in capsys.readouterr().out
    # A checkout only updates registrations of the installed CLI.
    path.write_text(json.dumps({"mcpServers": {name: registrations.expected(checkout, name)}}))
    with pytest.raises(ValueError, match="conflict"):
        registrations.reuse(tmp_path, tmp_path, "claude", name)


def test_copilot_checkout_entry_is_stale(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SPECULAR_HOME", str(tmp_path / "data"))
    root = tmp_path / "specular_cli/_runtime"
    name = "inv_checking_tool"
    checkout = make_checkout(tmp_path / "Specular")
    entry = {"type": "local", **registrations.expected(checkout, name), "tools": ["*"], "source": "user"}
    current = registrations.expected(layout.runtime_root(root), name)
    args = (root, tmp_path, name, current["env"]["SPECULAR_ROOT"], current["command"], current["args"][0])
    with patch.object(registrations, "copilot_servers", return_value={name: entry}):
        assert registrations.copilot_status(*args) == "stale"
        entry["source"] = "organization"
        assert registrations.copilot_status(*args) == "conflict:organization"
        entry["source"] = "user"
        entry["env"] = {"SPECULA_ROOT": str(checkout)}
        assert registrations.copilot_status(*args) == "stale"
        (checkout / "scripts/infra/setup.sh").unlink()
        assert registrations.copilot_status(*args) == "conflict:user"


def test_only_selected_integrations_must_exist(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("CLAUDE_ALIAS", raising=False)
    project = tmp_path / "project"
    path = registrations.locations(project)["project"]
    target = project / ".claude/skills"
    source = tmp_path / "skills/example"
    source.mkdir(parents=True)
    (source / "SKILL.md").write_text("---\nname: example\n---\n")
    assert not registrations.diagnose(tmp_path, project)
    registrations.remember(tmp_path, path)
    assert registrations.diagnose(tmp_path, project)
    project.mkdir()
    servers = {name: registrations.expected(tmp_path, name) for name in registrations.SERVERS}
    path.write_text(json.dumps({"mcpServers": servers}))
    assert not registrations.diagnose(tmp_path, project)
    registrations.remember(tmp_path, target)
    assert registrations.diagnose(tmp_path, project)
    target.mkdir(parents=True)
    (target / "example").symlink_to(source)
    assert not registrations.diagnose(tmp_path, project)
    path.unlink()
    assert registrations.diagnose(tmp_path, project)
    assert not registrations.diagnose(tmp_path, tmp_path / "different")


def test_java_change_rechecked_before_launch(tools: runtime.Runtime) -> None:
    adopt(tools)
    java = tools.path / "java"
    java.touch()
    with (
        patch("specular.runtime.shutil.which", return_value=str(java)),
        patch.object(runtime, "check_java", side_effect=ValueError("wrong Java")),
    ):
        assert tools.inspect() == {jars.TLC: "wrong Java"}


def test_changed_jar_checked_once_and_reused(tools: runtime.Runtime) -> None:
    adopt(tools)
    tools.output(jars.COMMUNITY).write_bytes(b"new build")
    with patch.object(tools, "verify") as verify, patch.object(jars, "smoke") as smoke:
        assert not tools.inspect()
        assert not tools.inspect()
        verify.assert_called_once_with(jars.COMMUNITY)
        smoke.assert_called_once()


def test_interrupted_update_restores_previous_tools(tools: runtime.Runtime) -> None:
    adopt(tools)
    venv = tools.output("tlc_tools").parents[1]
    backup = venv.parent / ".specular-repair-test"
    backup.mkdir()
    tools.records["tlc_tools"]["pending"] = backup.name
    tools.save()
    venv.rename(backup / "previous")
    venv.mkdir()
    (venv / "partial").touch()
    with patch.object(tools, "verify"), patch.object(jars, "smoke"), patch.object(tools, "_rebuild") as rebuild:
        tools.repair()
        rebuild.assert_not_called()
    assert not (venv / "partial").exists()
    assert (backup / "incomplete/partial").exists()
    assert not runtime.Runtime(tools.root).inspect()


def test_blocked_check_does_not_consume_ci_attempt(tmp_path: Path) -> None:
    from specular.ci_store import CIError
    from specular.github_ci import GitHubCI

    ci = GitHubCI(tmp_path / "ci", tmp_path / "repo", tmp_path / "reports", [])
    attempt = tmp_path / "attempt.json"
    with (
        patch.object(runtime, "check_agents", side_effect=ValueError("missing CLI")),
        patch.object(ci, "_invoke") as invoke,
        pytest.raises(CIError, match="missing CLI"),
    ):
        ci._run_check("a" * 40, candidate=False, attempt_path=attempt)
    invoke.assert_not_called()
    assert not attempt.exists()


def test_restoring_identical_tlc_does_not_require_maven(tools: runtime.Runtime) -> None:
    adopt(tools)
    path = tools.output(jars.TLC)
    original = path.read_bytes()
    path.unlink()
    with (
        patch.object(tools, "verify"),
        patch.object(jars, "smoke"),
        patch.object(jars, "install", side_effect=lambda *args, **kwargs: path.write_bytes(original)),
        patch.object(tools, "_rebuild") as rebuild,
    ):
        tools.repair()
        rebuild.assert_not_called()
    assert not runtime.Runtime(tools.root).inspect()


def test_failed_preflight_preserves_fresh_context_checkpoint(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    run = tmp_path / "old-run"
    run.mkdir()
    metadata = run / "run.json"
    metadata.write_text('{"run_id":"old-run","cli_version":"1.6.0"}')
    checkpoint = run / ".specular-resume"
    checkpoint.mkdir()
    marker = checkpoint / "original"
    marker.write_text("unfinished")
    monkeypatch.delenv("SPECULAR_RUN_DIR", raising=False)
    pipeline = Pipeline()
    assert pipeline.parse_args(["--run-id=old-run", "--fresh-context", "example"]) is None
    with (
        contextlib.ExitStack() as stack,
        patch.dict(os.environ),
        patch.object(pipeline, "run_storage_root", return_value=tmp_path),
        patch.object(runtime, "check_agents", side_effect=ValueError("missing CLI")),
        pytest.raises(SystemExit, match="missing CLI"),
    ):
        pipeline._runtime_stack = stack
        pipeline.resolve_run_dir()
    assert marker.read_text() == "unfinished"
    assert json.loads(metadata.read_text())["cli_version"] == "1.6.0"
    assert not (tmp_path / "latest").is_symlink()


def test_native_checker_finds_a_dependency_executable_off_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    scripts = tmp_path / "venv/bin"
    scripts.mkdir(parents=True)
    binary = scripts / "manyan"
    binary.write_text("#!/bin/sh\n")
    binary.chmod(0o755)
    monkeypatch.setattr(runtime, "ROOT", tmp_path)
    monkeypatch.setattr("sysconfig.get_path", lambda name: str(scripts))
    monkeypatch.setenv("PATH", str(tmp_path))
    assert runtime.native_checker("manyan") == binary
