"""CI context requests and native completion protocols; no paid model calls."""

from __future__ import annotations

import asyncio
import contextlib
import importlib
import json
import os
import subprocess
import sys
import urllib.request
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from specular import context_control as control
from specular import context_runner as runner
from specular import native_compaction as native
from specular.adapters.utils import event_stream
from specular.resource_summary import UsageRecord


def configure(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    work = tmp_path / "work"
    work.mkdir()
    monkeypatch.setenv("SPECULAR_PHASE", "incremental")
    monkeypatch.setenv("SPECULAR_WORK_DIR", str(work))
    monkeypatch.setenv(control.REQUEST_ENV, str(tmp_path / "request.json"))
    monkeypatch.setenv(control.TOKEN_ENV, "this-invocation")
    return work


def test_request_requires_saved_handoff_but_not_a_semantic_schema(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    work = configure(monkeypatch, tmp_path)
    with pytest.raises(ValueError, match="handoff"):
        control.request_compaction("missing.md")
    (work / "handoff.md").write_text("Pending counterexample. Final regression has not run.\n")
    result = control.request_compaction("handoff.md")
    assert result["status"] == "requested"
    assert control.YIELD_PREFIX in result["instruction"]
    saved = json.loads((tmp_path / "request.json").read_text())
    assert saved == {"token": "this-invocation", "handoff_path": str(work / "handoff.md")}
    outside = tmp_path / "outside.md"
    outside.write_text("unrelated")
    with pytest.raises(ValueError):
        control.request_compaction(str(outside))
    monkeypatch.setenv("SPECULAR_PHASE", "code_analysis")
    with pytest.raises(ValueError, match="incremental"):
        control.request_compaction("handoff.md")


def test_request_keeps_two_invocations_separate(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    work = configure(monkeypatch, tmp_path)
    (work / "handoff.md").write_text("important")
    for name in ("first", "second"):
        directory = tmp_path / name
        directory.mkdir()
        env = runner.tool_environment(directory, work, Path(sys.executable))
        with monkeypatch.context() as scoped:
            for key, value in env.items():
                scoped.setenv(key, value)
            control.request_compaction("handoff.md")
        assert json.loads((directory / "request.json").read_text())["token"] == env[control.TOKEN_ENV]
    assert (tmp_path / "first/request.json").read_text() != (tmp_path / "second/request.json").read_text()


def test_confirmation_request_uses_existing_inputs_and_requires_incremental_scope(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    work = configure(monkeypatch, tmp_path)
    with pytest.raises(ValueError, match="modeling-brief"):
        control.request_confirmation()
    (work / "modeling-brief.md").write_text("## Scenario 1: CR candidate")
    (work / "spec").mkdir()
    (work / "spec/bug-report.md").write_text("No MC violation; CR candidates remain.")
    result = control.request_confirmation()
    assert "confirmation" in result["instruction"]
    assert control.YIELD_PREFIX in result["instruction"]
    assert json.loads((tmp_path / "request.json").read_text()) == {"token": "this-invocation", "action": "confirm"}
    monkeypatch.setenv("SPECULAR_PHASE", "bug_confirmation_turn")
    with pytest.raises(ValueError, match="incremental"):
        control.request_confirmation()


@pytest.mark.parametrize(
    "agent", ["cursor-cli", "kiro-cli", "claude-code", "pi", "codex", "agy", "copilot-cli", "opencode"]
)
@pytest.mark.parametrize("phase", ["main", "incremental"])
def test_prompt_only_describes_the_available_compaction_method(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, agent: str, phase: str
) -> None:
    from specular.ci_phase import IncrementalPhase
    from specular.phaselib import Workspace
    from specular.single_session import SingleSessionPhase

    monkeypatch.delenv("SPECULAR_SANDBOX", raising=False)
    ws = Workspace(["project"], run_dir=tmp_path)
    ws.work_dir("project").mkdir(parents=True)
    control.write_json(tmp_path / "ci-input.json", {"old_source": "old", "old_model": "model"})
    launcher = SingleSessionPhase() if phase == "main" else IncrementalPhase()
    launcher._agent = agent
    prompt = launcher.build_prompt(ws, "project")
    assert control.CONFIRMATION_TOOL in prompt
    assert '"$SPECULAR_CONTEXT_PYTHON" "$SPECULAR_ROOT/tools/context_control/request.py" --confirm' in prompt
    assert (control.TOOL_NAME in prompt) == (agent not in {"cursor-cli", "kiro-cli"})
    assert ("the compaction command" in prompt) == (agent == "kiro-cli")
    if agent == "cursor-cli":
        assert "## Preserve Context" not in prompt
    if agent == "codex":
        launcher._codex_profile = "work"
        assert control.TOOL_NAME not in launcher.build_prompt(ws, "project")
    if agent == "claude-code":
        monkeypatch.setenv("SPECULAR_SANDBOX", "on")
        assert control.TOOL_NAME not in launcher.build_prompt(ws, "project")


@pytest.mark.asyncio
async def test_mcp_discovery_and_real_tool_call(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    work = configure(monkeypatch, tmp_path)
    monkeypatch.setenv("SPECULAR_CONTEXT_AGENT", "agy")
    (work / "handoff.md").write_text("Unresolved evidence stays unresolved.")
    server = Path(control.__file__).resolve().parents[2] / "tools/context_control/mcp_server.py"
    params = StdioServerParameters(command=sys.executable, args=[str(server)], env=dict(os.environ))
    async with stdio_client(params) as (reader, writer), ClientSession(reader, writer) as session:
        await session.initialize()
        listed = await session.list_tools()
        assert {tool.name for tool in listed.tools} == {control.TOOL_NAME, control.CONFIRMATION_TOOL}
        result = await session.call_tool(control.TOOL_NAME, {"handoff_path": "handoff.md"})
        assert not result.isError
    assert json.loads((tmp_path / "request.json").read_text())["handoff_path"] == str(work / "handoff.md")


@pytest.mark.asyncio
@pytest.mark.parametrize("phase", ["main", "incremental"])
async def test_cursor_offers_confirmation_without_compaction(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, phase: str
) -> None:
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client
    from test_single_session import write_valid_outputs

    from specular.adapters import cursor_cli

    work = configure(monkeypatch, tmp_path)
    monkeypatch.setenv("SPECULAR_PHASE", phase)
    write_valid_outputs(work)
    (work / "handoff.md").write_text("Next: validation.")
    env = runner.tool_environment(tmp_path, work, Path(sys.executable), "cursor-cli")
    server = cursor_cli._run_servers(env)["specular_context"]
    params = StdioServerParameters.model_validate(server)
    async with stdio_client(params) as (reader, writer), ClientSession(reader, writer) as session:
        await session.initialize()
        assert [tool.name for tool in (await session.list_tools()).tools] == [control.CONFIRMATION_TOOL]
        refused = await session.call_tool(control.TOOL_NAME, {"handoff_path": "handoff.md"})
        assert refused.isError
        assert not (tmp_path / "request.json").exists()
        result = await session.call_tool(control.CONFIRMATION_TOOL, {})
    assert not result.isError
    assert json.loads((tmp_path / "request.json").read_text())["action"] == "confirm"


@pytest.mark.parametrize("agent", ["cursor-cli", "unknown"])
def test_unsupported_compaction_script_does_not_yield(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, agent: str
) -> None:
    work = configure(monkeypatch, tmp_path)
    monkeypatch.setenv("SPECULAR_CONTEXT_AGENT", agent)
    (work / "handoff.md").write_text("Next: validation.")
    script = runner.ROOT / "tools/context_control/request.py"
    result = subprocess.run([sys.executable, str(script), "handoff.md"], capture_output=True, text=True, timeout=30)
    assert result.returncode != 0
    assert f"Native compaction is not available for {agent}" in result.stderr
    assert not (tmp_path / "request.json").exists()


@pytest.mark.parametrize(
    ("agent", "argument"), [("pi", "handoff.md"), ("kiro-cli", "handoff.md"), ("kiro-cli", "--confirm")]
)
def test_request_script_dispatches_supported_actions(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, agent: str, argument: str
) -> None:
    work = configure(monkeypatch, tmp_path)
    monkeypatch.setenv("SPECULAR_CONTEXT_AGENT", agent)
    (work / "handoff.md").write_text("Next: validation.")
    (work / "modeling-brief.md").write_text("## Scenario 1")
    (work / "spec").mkdir()
    (work / "spec/bug-report.md").write_text("No MC violation.")
    script = runner.ROOT / "tools/context_control/request.py"
    result = subprocess.run([sys.executable, str(script), argument], capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr
    request = json.loads((tmp_path / "request.json").read_text())
    if argument == "handoff.md":
        assert request["handoff_path"] == str(work / "handoff.md")
    else:
        assert request["action"] == "confirm"


@pytest.mark.asyncio
async def test_mcp_confirmation_returns_output_problems_as_the_tool_result(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    work = configure(monkeypatch, tmp_path)
    monkeypatch.setenv("SPECULAR_PHASE", "main")
    (work / "modeling-brief.md").write_text("## Scenario 1: CR candidate")
    (work / "spec").mkdir()
    (work / "spec/bug-report.md").write_text("No MC violation.")
    server = Path(control.__file__).resolve().parents[2] / "tools/context_control/mcp_server.py"
    params = StdioServerParameters(command=sys.executable, args=[str(server)], env=dict(os.environ))
    async with stdio_client(params) as (reader, writer), ClientSession(reader, writer) as session:
        await session.initialize()
        result = await session.call_tool(control.CONFIRMATION_TOOL, {})
    assert result.isError
    text = "".join(getattr(item, "text", "") for item in result.content)
    assert "Confirmation was not requested. Required outputs are missing or invalid" in text
    assert "`spec/MC.tla` is missing" in text and "`spec/findings.json` is missing" in text
    assert not (tmp_path / "request.json").exists()


@pytest.mark.parametrize("agent", ["codex", "claude-code", "pi", "opencode", "copilot-cli", "agy", "cursor-cli"])
@pytest.mark.parametrize("outcome", ["completed", "failed"])
@pytest.mark.parametrize("native_failure", [False, True])
def test_internal_yield_compacts_and_continues_original_session(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    agent: str,
    outcome: str,
    native_failure: bool,
) -> None:
    work = configure(monkeypatch, tmp_path)
    monkeypatch.setattr(runner, "ROOT", tmp_path)
    monkeypatch.delenv("SPECULAR_RUN_DIR", raising=False)
    tool = tmp_path / "tools/context_control"
    (tool / ".venv/bin").mkdir(parents=True)
    (tool / ".venv/bin/python").symlink_to(sys.executable)
    (tool / "compact.py").write_text(
        "import json,sys\nfrom pathlib import Path\n"
        "state=json.loads(Path(sys.argv[1]).read_text())\n"
        "assert state['session_id']=='original-session'\n"
        f"Path(sys.argv[2]).write_text(json.dumps({{'status':{outcome!r}, 'usage_in_native_session': True}}))\n"
    )
    real_src = Path(control.__file__).resolve().parents[1]
    adapter = tmp_path / f"{agent}.sh"
    adapter.write_text(
        f"#!{sys.executable}\n"
        "import json,os,sys\nfrom pathlib import Path\n"
        f"sys.path.insert(0,{str(real_src)!r})\n"
        "from specular.context_control import request_compaction\n"
        "opts=dict(x[2:].split('=',1) for x in sys.argv[1:] if x.startswith('--') and '=' in x)\n"
        "work=Path(os.environ['SPECULAR_WORK_DIR']); log=Path(opts['log']); resume=Path(opts['resume-state'])\n"
        "second=resume.exists()\n"
        "if second:\n"
        " assert json.loads(resume.read_text())['session_id']=='original-session'\n"
        " assert 'First read the saved handoff' in Path(opts['prompt-file']).read_text()\n"
        " assert (work/'ci-context.md').read_text()=='Unresolved cex: do not mark passed.'\n"
        " response='SPECULAR_INCREMENTAL_COMPLETE test-run'\n"
        "else:\n"
        f" resume.write_text(json.dumps({{'adapter':{agent!r},'session_id':'original-session','cwd':{str(tmp_path)!r}}}))\n"
        " (work/'ci-context.md').write_text('Unresolved cex: do not mark passed.')\n"
        " request_compaction('ci-context.md')\n"
        " response='SPECULAR_CONTEXT_YIELD '+os.environ['SPECULAR_CONTEXT_TOKEN']\n"
        # The log can end with a CLI warning after the answer.
        "log.write_text(response+'\\n'+('' if second else 'CLI warning\\n')); log.with_suffix('.last-message.txt').write_text(response+'\\n')\n"
        f"log.with_suffix('.usage.json').write_text(json.dumps({{'agent':{agent!r},'session_id':'original-session','total_cost_usd':2.0 if second else 1.0,'usage':{{'total_tokens':200 if second else 100,'cached_input_tokens':20 if second else 10}}}}))\n"
        f"raise SystemExit(9 if second and {native_failure!r} else 0)\n"
    )
    adapter.chmod(0o755)
    prompt = work / "prompt.md"
    prompt.write_text("Original task")
    log = work / "incremental.log"
    args = [f"--log={log}", f"--resume-state={work / 'incremental.resume.json'}", f"--prompt-file={prompt}"]
    # A real execution failure still wins over a final-looking model response.
    assert runner.run(adapter, args) == (9 if native_failure else 0)
    assert log.read_text().strip() == "SPECULAR_INCREMENTAL_COMPLETE test-run"
    receipts = list(work.glob(".context-control/invocation-*/1/compaction.json"))
    assert len(receipts) == 1
    assert json.loads(receipts[0].read_text())["status"] == outcome
    assert json.loads((work / "incremental.resume.json").read_text())["session_id"] == "original-session"
    usage = json.loads(log.with_suffix(".usage.json").read_text())
    if agent in ("codex", "copilot-cli"):
        assert usage["observed_cost_usd"] == 2.0  # Not 1 + 2: native cumulative accounting.
        assert usage["observed_usage"]["total_tokens"] == 200
        assert usage["usage_complete"] is False  # Native compaction's billable usage is unavailable.
    else:
        assert usage["usage_complete"] is False  # The fixture did not provide compaction usage.
        assert usage["total_cost_usd"] is None


@pytest.mark.parametrize("agent", ["claude-code", "codex", "copilot-cli", "opencode"])
def test_sandboxed_round_skips_compaction_and_keeps_its_usage_complete(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    agent: str,
) -> None:
    work = configure(monkeypatch, tmp_path)
    monkeypatch.setattr(runner, "ROOT", tmp_path)
    monkeypatch.delenv("SPECULAR_RUN_DIR", raising=False)
    monkeypatch.setenv("SPECULAR_SANDBOX", "on")
    real_src = Path(control.__file__).resolve().parents[1]
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for cli in ("claude", "codex", "copilot", "opencode"):
        (bin_dir / cli).write_text(f"#!/bin/sh\necho {cli} >> {tmp_path / 'started'}\n")
        (bin_dir / cli).chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    tool = tmp_path / "tools/context_control"
    (tool / ".venv/bin").mkdir(parents=True)
    (tool / ".venv/bin/python").symlink_to(sys.executable)
    (tool / "compact.py").write_text(
        f"import sys\nsys.path.insert(0,{str(real_src)!r})\n"
        "from specular.native_compaction import main\nraise SystemExit(main())\n"
    )
    adapter = tmp_path / f"{agent}.sh"
    adapter.write_text(
        f"#!{sys.executable}\n"
        "import json,os,shutil,sys\nfrom pathlib import Path\n"
        f"sys.path.insert(0,{str(real_src)!r})\n"
        "from specular.context_control import request_compaction\n"
        "opts=dict(x[2:].split('=',1) for x in sys.argv[1:] if x.startswith('--') and '=' in x)\n"
        "work=Path(os.environ['SPECULAR_WORK_DIR']); log=Path(opts['log']); resume=Path(opts['resume-state'])\n"
        "second=resume.exists()\n"
        "if second:\n"
        " shutil.copy(opts['prompt-file'], work/'continue-seen.md')\n"
        " response='SPECULAR_INCREMENTAL_COMPLETE test-run'\n"
        "else:\n"
        f" resume.write_text(json.dumps({{'adapter':{agent!r},'session_id':'original-session','cwd':{str(tmp_path)!r}}}))\n"
        " (work/'ci-context.md').write_text('Pending')\n"
        " request_compaction('ci-context.md')\n"
        " response='SPECULAR_CONTEXT_YIELD '+os.environ['SPECULAR_CONTEXT_TOKEN']\n"
        "log.write_text(response+'\\n'); log.with_suffix('.last-message.txt').write_text(response+'\\n')\n"
        f"log.with_suffix('.usage.json').write_text(json.dumps({{'agent':{agent!r},'session_id':'original-session','total_cost_usd':2.0 if second else 1.0,'usage':{{'total_tokens':200 if second else 100,'cached_input_tokens':0}}}}))\n"
    )
    adapter.chmod(0o755)
    log = work / "incremental.log"
    args = [f"--log={log}", f"--resume-state={work / 'incremental.resume.json'}", "--prompt=Original task"]

    assert runner.run(adapter, args) == 0

    assert not (tmp_path / "started").exists()
    note = f"SPECULAR_SANDBOX=on, and compacting would start {agent} outside the sandbox"
    receipt = json.loads(next(work.glob(".context-control/invocation-*/1/compaction.json")).read_text())
    assert receipt == {"status": "skipped", "error": note}
    out = capsys.readouterr().out
    assert "Context compaction skipped; continuing the same CI conversation." in out
    assert f"Compaction note: {note}" in out
    assert "if it was skipped, do not request it again." in (work / "continue-seen.md").read_text()
    usage = json.loads(log.with_suffix(".usage.json").read_text())
    assert usage["usage_complete"] is True
    # Codex and Copilot report the whole native session; Claude Code and OpenCode report each launch.
    per_launch = agent in ("claude-code", "opencode")
    assert usage["total_cost_usd"] == (3.0 if per_launch else 2.0)
    assert usage["usage"]["total_tokens"] == (300 if per_launch else 200)


@pytest.mark.parametrize("agent", ["claude-code", "copilot-cli"])
def test_round_without_a_usage_file_does_not_count_the_round_before_it_again(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, agent: str
) -> None:
    work = configure(monkeypatch, tmp_path)
    monkeypatch.setattr(runner, "ROOT", tmp_path)
    monkeypatch.delenv("SPECULAR_RUN_DIR", raising=False)
    monkeypatch.setenv("SPECULAR_SANDBOX", "on")  # The compaction is skipped, so only the two launches have usage.
    real_src = Path(control.__file__).resolve().parents[1]
    tool = tmp_path / "tools/context_control"
    (tool / ".venv/bin").mkdir(parents=True)
    (tool / ".venv/bin/python").symlink_to(sys.executable)
    (tool / "compact.py").write_text(
        f"import sys\nsys.path.insert(0,{str(real_src)!r})\n"
        "from specular.native_compaction import main\nraise SystemExit(main())\n"
    )
    adapter = tmp_path / f"{agent}.sh"
    adapter.write_text(
        f"#!{sys.executable}\n"
        "import json,os,sys\nfrom pathlib import Path\n"
        f"sys.path.insert(0,{str(real_src)!r})\n"
        "from specular.context_control import request_compaction\n"
        "opts=dict(x[2:].split('=',1) for x in sys.argv[1:] if x.startswith('--') and '=' in x)\n"
        "work=Path(os.environ['SPECULAR_WORK_DIR']); log=Path(opts['log']); resume=Path(opts['resume-state'])\n"
        "answer=log.with_suffix('.last-message.txt')\n"
        "if resume.exists():\n"
        " answer.write_text('SPECULAR_INCREMENTAL_COMPLETE test-run\\n')\n"  # The second launch writes no usage.
        " raise SystemExit(0)\n"
        f"resume.write_text(json.dumps({{'adapter':{agent!r},'session_id':'original-session','cwd':{str(tmp_path)!r}}}))\n"
        "(work/'ci-context.md').write_text('Pending')\n"
        "request_compaction('ci-context.md')\n"
        "answer.write_text('SPECULAR_CONTEXT_YIELD '+os.environ['SPECULAR_CONTEXT_TOKEN']+'\\n')\n"
        f"log.with_suffix('.usage.json').write_text(json.dumps({{'agent':{agent!r},'session_id':'original-session',"
        "'total_cost_usd':1.0,'usage':{'total_tokens':100,'cached_input_tokens':0}}))\n"
    )
    adapter.chmod(0o755)
    log = work / "incremental.log"
    args = [f"--log={log}", f"--resume-state={work / 'incremental.resume.json'}", "--prompt=Original task"]

    assert runner.run(adapter, args) == 0

    usage = json.loads(log.with_suffix(".usage.json").read_text())
    assert usage["observed_cost_usd"] == 1.0  # Not 1 + 1.
    assert usage["observed_usage"]["total_tokens"] == 100
    if agent == "claude-code":
        # Claude Code reports each launch, and the second launch reported nothing.
        assert usage["usage_complete"] is False
        assert usage["total_cost_usd"] is None and usage["usage"]["total_tokens"] is None
    else:
        # Copilot's file is the session's total so far; it still holds after a launch that wrote none.
        assert usage["usage_complete"] is True
        assert usage["total_cost_usd"] == 1.0 and usage["usage"]["total_tokens"] == 100


def test_whole_session_usage_replaces_only_the_earlier_rounds_of_its_session() -> None:
    def record(session: str | None, tokens: int | None) -> UsageRecord:
        return UsageRecord("copilot-cli", session, tokens, 0 if tokens is not None else None, None, tokens is not None)

    first, later, other, later_other = record("a", 100), record("a", 300), record("b", 50), record("b", 80)
    unavailable = record("a", None)
    add = runner.add_round_usage
    assert add("copilot-cli", [first], later) == [later]
    assert add("copilot-cli", [None], later) == [later]  # The session's total covers a round that reported nothing.
    assert add("copilot-cli", [first], other) == [first, other]  # Another session's total does not include the first.
    assert add("copilot-cli", [first, other], later_other) == [first, later_other]
    assert add("copilot-cli", [first], unavailable) == [first, unavailable]  # What was observed is kept.
    assert add("copilot-cli", [first], None) == [first, None]
    assert add("claude-code", [first], later) == [first, later]  # Claude Code reports each launch on its own.


def test_accounting_includes_compaction_and_does_not_invent_missing_cost(tmp_path: Path) -> None:
    receipt = {"pi_usage": {"input": 10, "output": 4, "cacheRead": 6, "cost": {"total": 0.2}}}
    row = runner.compaction_usage("pi", receipt)
    assert row is not None and row.total_tokens == 20 and row.cost_usd == 0.2
    target = tmp_path / "usage.json"
    runner.publish_usage(target, "pi", "id", [row, row])
    assert json.loads(target.read_text())["total_cost_usd"] == 0.4
    runner.publish_usage(target, "pi", "id", [row, None])
    assert json.loads(target.read_text())["total_cost_usd"] is None
    assert json.loads(target.read_text())["observed_cost_usd"] == 0.2
    assert json.loads(target.read_text())["usage_complete"] is False


def test_copilot_autopilot_yield_uses_successful_native_completion(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    work = configure(monkeypatch, tmp_path)
    monkeypatch.setenv("SPECULAR_CONTEXT_AGENT", "copilot-cli")
    (work / "handoff.md").write_text("Pending")
    result = control.request_compaction("handoff.md")
    assert "task_complete" in result["instruction"]
    record = {"type": "session.task_complete", "data": {"success": True, "summary": "SPECULAR_CONTEXT_YIELD token"}}
    assert event_stream._copilot_events(record, False)[0].text == "SPECULAR_CONTEXT_YIELD token"
    record["data"] = {"success": False, "summary": "SPECULAR_CONTEXT_YIELD token"}
    assert not event_stream._copilot_events(record, False)
    monkeypatch.setenv("SPECULAR_PHASE", "code_analysis")
    record["data"] = {"success": True, "summary": "SPECULAR_CONTEXT_YIELD token"}
    assert event_stream._copilot_events(record, False)[0].text == "SPECULAR_CONTEXT_YIELD token"


class Input:
    def __init__(self, output: asyncio.StreamReader, handler: Any) -> None:
        self.output = output
        self.handler = handler
        self.messages: list[Any] = []

    def write(self, raw: bytes) -> None:
        message = json.loads(raw) if raw.lstrip().startswith(b"{") else raw.decode().strip()
        self.messages.append(message)
        for response in self.handler(message):
            self.output.feed_data((json.dumps(response) + "\n").encode())

    async def drain(self) -> None:
        pass

    def close(self) -> None:
        pass


def mock_process(monkeypatch: pytest.MonkeyPatch, handler: Any) -> tuple[list[list[str]], list[Input]]:
    commands: list[list[str]] = []
    inputs: list[Input] = []

    @contextlib.asynccontextmanager
    async def fake(argv: list[str], _log: Path, _env: Any = None) -> Any:
        commands.append(argv)
        output = asyncio.StreamReader()
        stdin = Input(output, handler)
        inputs.append(stdin)
        yield SimpleNamespace(stdin=stdin, stdout=output, returncode=None)

    monkeypatch.setattr(native, "process", fake)
    return commands, inputs


@pytest.mark.asyncio
@pytest.mark.parametrize("sandbox", ["on", "On", "off", ""])
@pytest.mark.parametrize("agent", ["agy", "claude-code", "codex", "copilot-cli", "kiro-cli", "opencode", "pi"])
async def test_compactor_never_starts_a_sandboxed_cli_outside_the_sandbox(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    agent: str,
    sandbox: str,
) -> None:
    started: list[str] = []

    def compactor(name: str) -> Any:
        async def run(*_args: Any) -> dict[str, Any]:
            started.append(name)
            return {"status": "completed"}

        return run

    for name in ("agy", "claude", "codex", "copilot", "kiro", "opencode", "pi"):
        monkeypatch.setattr(native, name, compactor(name))
    monkeypatch.setenv("SPECULAR_SANDBOX", sandbox)
    state = {"adapter": agent, "session_id": "original", "cwd": str(tmp_path)}

    result = await native.compact(state, tmp_path / "log")

    if sandbox.lower() == "on" and agent in ("agy", "claude-code", "codex", "copilot-cli", "opencode", "pi"):
        note = f"SPECULAR_SANDBOX=on, and compacting would start {agent} outside the sandbox"
        assert result == {"status": "skipped", "error": note}
        assert started == []
    else:
        assert result == {"status": "completed"}
        assert len(started) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("sandbox", ["on", "off"])
async def test_agent_without_native_compaction_is_reported_as_such(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    sandbox: str,
) -> None:
    monkeypatch.setenv("SPECULAR_SANDBOX", sandbox)
    state = {"adapter": "cursor-cli", "session_id": "original", "cwd": str(tmp_path)}
    with pytest.raises(ValueError, match="Native compaction is not available for cursor-cli"):
        await native.compact(state, tmp_path / "log")


@pytest.mark.asyncio
async def test_codex_profile_session_is_not_compacted_under_the_base_config(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    commands, _ = mock_process(monkeypatch, lambda m: [])
    state = {"session_id": "original", "cwd": str(tmp_path), "model": "glm-5.3", "codex_profile": "glm"}
    with pytest.raises(RuntimeError, match="does not support Codex profiles"):
        await native.codex(state, tmp_path / "log")
    assert commands == []


@pytest.mark.asyncio
@pytest.mark.parametrize("finished", [True, False])
async def test_codex_requires_actual_compaction_completion(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    finished: bool,
) -> None:
    def handler(m: dict[str, Any]) -> list[dict[str, Any]]:
        if m["method"] == "initialized":
            return []
        result = {"thread": {"id": "original"}} if m["method"] == "thread/resume" else {}
        messages = [{"id": m["id"], "result": result}]
        if m["method"] == "thread/compact/start":
            if finished:
                messages.append(
                    {
                        "method": "item/completed",
                        "params": {"threadId": "original", "item": {"type": "contextCompaction"}},
                    }
                )
            messages.append(
                {"method": "turn/completed", "params": {"threadId": "original", "turn": {"status": "completed"}}}
            )
        return messages

    _, inputs = mock_process(monkeypatch, handler)
    state = {"session_id": "original", "cwd": str(tmp_path), "model": "selected-model", "effort": "high"}
    if finished:
        result = await native.codex(state, tmp_path / "log")
        assert result["status"] == "completed"
    else:
        with pytest.raises(RuntimeError, match="did not complete"):
            await native.codex(state, tmp_path / "log")
    assert all(m.get("method") != "thread/start" for m in inputs[0].messages)
    resume = next(m for m in inputs[0].messages if m.get("method") == "thread/resume")
    assert resume["params"]["model"] == "selected-model"


@pytest.mark.asyncio
@pytest.mark.parametrize("boundary", [True, False])
async def test_claude_distinguishes_noop_from_completed_compaction(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    boundary: bool,
) -> None:
    def handler(_m: Any) -> list[dict[str, Any]]:
        records = [{"type": "system", "subtype": "compact_boundary", "session_id": "original"}] if boundary else []
        return records + [{"type": "result", "subtype": "success", "session_id": "original", "total_cost_usd": 0.1}]

    commands, inputs = mock_process(monkeypatch, handler)
    result = await native.claude({"session_id": "original"}, tmp_path / "log", "alias")
    assert result["status"] == ("completed" if boundary else "skipped")
    assert commands[0][commands[0].index("--resume") + 1] == "original"
    assert inputs[0].messages == ["/compact"]


@pytest.mark.asyncio
@pytest.mark.parametrize(("command", "expected"), [(None, "claude"), ("", "claude"), ("mycli", "mycli")])
async def test_claude_compaction_runs_the_configured_cli(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    command: str | None,
    expected: str,
) -> None:
    if command is not None:
        monkeypatch.setenv("SPECULAR_CLAUDE_COMMAND", command)

    def handler(_m: Any) -> list[dict[str, Any]]:
        return [{"type": "result", "subtype": "success", "session_id": "original"}]

    commands, _inputs = mock_process(monkeypatch, handler)
    await native.claude({"session_id": "original"}, tmp_path / "log", "alias")
    assert commands[0][:3] == [expected, "--print", "--resume"]


@pytest.mark.asyncio
async def test_claude_compaction_receipt_keeps_restored_session_totals(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    # The resumed helper reports session running totals (here $1.25 saved by
    # earlier turns + $0.25 of compaction); the receipt keeps the restore point.
    monkeypatch.setenv("HOME", str(tmp_path))
    transcript = tmp_path / ".alias" / "projects" / "-work" / "original.jsonl"
    transcript.parent.mkdir(parents=True)
    model = {"inputTokens": 10, "outputTokens": 20, "cacheReadInputTokens": 30, "cacheCreationInputTokens": 40}
    saved = {"m": {**model, "webSearchRequests": 0, "costUSD": 1.25}}
    durations = ("totalAPIDuration", "totalAPIDurationWithoutRetries", "totalToolDuration", "totalDuration")
    state = {"type": "cost-state", "sessionId": "original", "totalCostUSD": 1.25, "modelUsage": saved}
    state.update(dict.fromkeys(durations, 1000), totalLinesAdded=0, totalLinesRemoved=0, startTime=1)
    transcript.write_text(json.dumps(state) + "\n")
    after = {"m": {**{k: v * 2 for k, v in model.items()}, "costUSD": 1.5}}

    def handler(_m: Any) -> list[dict[str, Any]]:
        return [
            {"type": "system", "subtype": "compact_boundary", "session_id": "original"},
            {
                "type": "result",
                "subtype": "success",
                "session_id": "original",
                "total_cost_usd": 1.5,
                "modelUsage": after,
            },
        ]

    mock_process(monkeypatch, handler)
    result = await native.claude({"session_id": "original"}, tmp_path / "log", "alias")
    assert result["restored_usage"] == {"total_cost_usd": 1.25, "model_usage": saved}
    record = runner.compaction_usage("claude-code", result)
    assert record is not None and record.complete
    assert record.cost_usd == 0.25 and record.total_tokens == 100


def agy_stream(monkeypatch: pytest.MonkeyPatch, events: list[dict[str, Any]]) -> list[list[str]]:
    """Make native.process start a fake agy that prints ``events`` and exits."""
    commands: list[list[str]] = []

    @contextlib.asynccontextmanager
    async def fake(argv: list[str], _log: Path, _env: Any = None) -> Any:
        commands.append(argv)
        output = asyncio.StreamReader()
        for event in events:
            output.feed_data((json.dumps(event) + "\n").encode())
        output.feed_eof()
        yield SimpleNamespace(stdin=Input(output, lambda _m: []), stdout=output, returncode=None)

    monkeypatch.setattr(native, "process", fake)
    return commands


AGY_CHECKPOINT = {
    "event": "step_update",
    "step_update": {
        "conversation_id": "original",
        "state": "DONE",
        "step_type": "checkpoint",
        "usage": {"input_tokens": 10, "output_tokens": 5, "cache_read_tokens": 2},
    },
}
# The result's usage is the conversation's running total, not the compaction's.
AGY_RESULT = {
    "event": "result",
    "result": {"conversation_id": "original", "status": "SUCCESS", "usage": {"input_tokens": 900}},
}


@pytest.mark.asyncio
@pytest.mark.parametrize("checkpoint", [True, False])
async def test_agy_compacts_with_its_own_compact_command(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    checkpoint: bool,
) -> None:
    commands = agy_stream(monkeypatch, [AGY_CHECKPOINT, AGY_RESULT] if checkpoint else [AGY_RESULT])
    state = {"session_id": "original", "model": "selected-model", "effort": "high"}
    result = await native.agy(state, tmp_path / "log")
    argv = commands[0]
    assert argv[:3] == ["agy", "-p", "/compact"] and "--disable-slash-commands" not in argv
    assert argv[argv.index("--conversation") + 1] == "original"
    assert argv[argv.index("--model") + 1] == "selected-model" and argv[argv.index("--effort") + 1] == "high"
    assert result["status"] == ("completed" if checkpoint else "skipped")
    if checkpoint:
        record = runner.compaction_usage("agy", result)
        # The checkpoint's 10 + 5 + 2 cached tokens, not the result's running total.
        assert record is not None and (record.total_tokens, record.cached_input_tokens) == (17, 2)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("events", "message"),
    [
        ([AGY_CHECKPOINT, {"event": "result", "result": {"status": "ERROR"}}], "agy compaction failed"),
        ([{"event": "init", "conversation_id": "other"}, AGY_RESULT], "changed conversation identity"),
        ([AGY_CHECKPOINT], "exited before a completion response"),
    ],
)
async def test_agy_compaction_failures_are_reported(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    events: list[dict[str, Any]],
    message: str,
) -> None:
    agy_stream(monkeypatch, events)
    with pytest.raises(RuntimeError, match=message):
        await native.agy({"session_id": "original"}, tmp_path / "log")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case",
    [
        "unsupported",
        "no-strict-load",
        "null-capabilities-meta",
        "no-echo",
        "null-load-meta",
        "null-update-meta",
        "wrong-session",
        "wrong-top-level-id",
        "rejected",
        "failed",
        "no-op",
        "delayed-first-event",
        "delayed-completion",
        "early",
        "late",
    ],
)
async def test_kiro_needs_a_new_summary_in_the_existing_session(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, case: str
) -> None:
    monkeypatch.setattr("specular.adapters.kiro_cli.supports_compaction", lambda: True)
    if case in ("no-op", "delayed-completion"):
        monkeypatch.setattr(native, "KIRO_FIRST_EVENT_TIMEOUT", 0.05)
    method = "_kiro/session/compact"
    state = {"adapter": "kiro-cli", "session_id": "original", "cwd": str(tmp_path)}

    def update(kind: str, session: str = "original", *, replay: bool = False) -> dict[str, Any]:
        meta = {"kind": kind, "replay": replay, "conversationSummary": "private text"}
        body = {"sessionUpdate": "session_info_update", "_meta": {"kiro": meta}}
        return {"method": "session/update", "params": {"sessionId": session, "update": body}}

    def handler(message: dict[str, Any]) -> list[dict[str, Any]]:
        assert message["jsonrpc"] == "2.0"
        key = message["id"]
        if message["method"] == "initialize":
            features = {
                "extensionMethods": [] if case == "unsupported" else [method],
                "strictSessionLoad": case != "no-strict-load",
            }
            caps = {"loadSession": True, "_meta": None if case == "null-capabilities-meta" else {"kiro": features}}
            return [{"id": key, "result": {"agentCapabilities": caps}}]
        if message["method"] == "session/load":
            assert message["params"] == {
                "sessionId": "original",
                "cwd": str(tmp_path),
                "mcpServers": [],
                "_meta": {"kiro": {"requireExisting": True}},
            }
            loaded: dict[str, Any] = {"_meta": {"id": "original"}}
            if case == "no-echo":
                loaded = {}
            elif case == "null-load-meta":
                loaded = {"_meta": None}
            elif case == "wrong-session":
                loaded["_meta"]["id"] = "other"
            elif case == "wrong-top-level-id":
                loaded["sessionId"] = "other"
            return [update("summarization_completed"), {"id": key, "result": loaded}]
        assert message["method"] == method and message["params"] == {"sessionId": "original"}
        reply = {"id": key, "result": {"success": case != "rejected"}}
        if case == "no-op":
            return [update("summarization_completed", "other"), update("summarization_completed", replay=True), reply]
        done = update("summarization_failed" if case == "failed" else "summarization_completed")
        if case in ("delayed-first-event", "delayed-completion"):
            # Exercise both a first event after the old two-second limit and a
            # completion after the first-event deadline once work has started.
            delay = 2.2 if case == "delayed-first-event" else 0.15
            asyncio.get_running_loop().call_later(delay, inputs[0].output.feed_data, (json.dumps(done) + "\n").encode())
            return [reply] if case == "delayed-first-event" else [update("summarization_started"), reply]
        if case == "null-update-meta":
            unrelated = {"sessionUpdate": "session_info_update", "_meta": None, "title": "New title"}
            return [reply, {"method": "session/update", "params": {"sessionId": "original", "update": unrelated}}, done]
        return [update("summarization_started"), *([reply, done] if case == "late" else [done, reply])]

    commands, inputs = mock_process(monkeypatch, handler)
    if case in ("wrong-session", "wrong-top-level-id", "rejected", "failed"):
        with pytest.raises(RuntimeError, match="Kiro"):
            await native.compact(state, tmp_path / "log")
        if case in ("wrong-session", "wrong-top-level-id"):
            assert len(inputs[0].messages) == 2
        return
    result = await native.compact(state, tmp_path / "log")
    assert commands == [["kiro-cli", "acp", "--agent-engine", "v3", "--workspace-trust", "untrusted"]]
    if case in ("unsupported", "no-strict-load", "null-capabilities-meta"):
        assert len(inputs[0].messages) == 1
        assert result["status"] == "skipped"
    elif case == "no-op":
        assert result["status"] == "skipped"
    else:
        assert result == {
            "status": "completed",
            "evidence": {"sessionId": "original", "kind": "summarization_completed"},
        }


@pytest.mark.asyncio
async def test_pi_native_rpc_preserves_session_and_returns_compaction_usage(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    def handler(m: dict[str, Any]) -> list[dict[str, Any]]:
        data = (
            {"sessionId": "original"}
            if m["type"] == "get_state"
            else {
                "summary": "Pending check remains pending",
                "firstKeptEntryId": "entry",
                "usage": {"input": 12},
            }
        )
        return [{"id": m["id"], "type": "response", "command": m["type"], "success": True, "data": data}]

    commands, inputs = mock_process(monkeypatch, handler)
    result = await native.pi({"session_id": "original", "effort": "high"}, tmp_path / "log")
    assert result["status"] == "completed" and result["pi_usage"] == {"input": 12}
    assert [m["type"] for m in inputs[0].messages] == ["get_state", "compact"]
    assert "original" in commands[0]


@pytest.mark.asyncio
@pytest.mark.parametrize("success", [True, False])
async def test_copilot_obeys_native_success_not_just_rpc_return(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    success: bool,
) -> None:
    session = SimpleNamespace(
        on=lambda callback: None,
        rpc=SimpleNamespace(
            history=SimpleNamespace(
                compact=AsyncMock(return_value=SimpleNamespace(to_dict=lambda: {"success": success}))
            )
        ),
    )
    client = SimpleNamespace(start=AsyncMock(), resume_session=AsyncMock(return_value=session), force_stop=AsyncMock())
    sdk = SimpleNamespace(
        CopilotClient=lambda **kwargs: client, RuntimeConnection=SimpleNamespace(for_stdio=lambda **kwargs: None)
    )
    monkeypatch.setattr(importlib, "import_module", lambda name: sdk)
    result = await native.copilot({"session_id": "original", "cwd": str(tmp_path)}, tmp_path / "log")
    assert result["status"] == ("completed" if success else "failed")
    client.resume_session.assert_awaited_once_with(
        "original", model=None, reasoning_effort=None, working_directory=str(tmp_path)
    )
    client.force_stop.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("checkpoint", [True, False])
async def test_opencode_checks_new_native_checkpoint(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    checkpoint: bool,
) -> None:
    mock_process(monkeypatch, lambda _: [])
    calls: list[Any] = []
    count = 0

    def urlopen(request: Any, timeout: int) -> Any:
        nonlocal count
        calls.append(request)
        url = request.full_url
        if url.endswith("/global/health"):
            value: Any = {"healthy": True}
        elif url.endswith("/session/original"):
            value = {"id": "original"}
        elif url.endswith("/summarize"):
            assert json.loads(request.data) == {"providerID": "provider", "modelID": "model"}
            value = True
        else:
            count += 1
            value = [{"info": {"id": "old", "role": "assistant"}}]
            if count > 1 and checkpoint:
                value.append(
                    {
                        "info": {
                            "id": "new",
                            "role": "assistant",
                            "summary": True,
                            "time": {"completed": 1},
                            "tokens": {},
                            "cost": 0.1,
                        }
                    }
                )
        return contextlib.nullcontext(SimpleNamespace(read=lambda: json.dumps(value).encode()))

    monkeypatch.setattr(urllib.request, "urlopen", urlopen)
    if checkpoint:
        result = await native.opencode(
            {"session_id": "original", "model": "provider/model", "cwd": str(tmp_path)}, tmp_path / "log"
        )
        assert result["status"] == "completed"
    else:
        with pytest.raises(RuntimeError, match="checkpoint"):
            await native.opencode(
                {"session_id": "original", "model": "provider/model", "cwd": str(tmp_path)}, tmp_path / "log"
            )
    assert all("127.0.0.1" in c.full_url for c in calls)
    assert all(c.get_header("Authorization") for c in calls)
