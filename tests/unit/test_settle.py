"""With --workflow=frontier one agent settles several findings, and its answer is final."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from specular import confirmlib as C
from specular import persistent_findings, phaselib, pipelinelib, resumelib, settle, summary_view

SCRIPT = """cd "$SPECULAR_TARGET_REPO_DIR" || exit 3
python3 -B -c 'from report import count; print("one", count(0)); print("resumed", count(1)); exit(count(1) != 2)'
"""


def answer(fid: str, kind: str = "real", **changes: Any) -> dict[str, Any]:
    entry: dict[str, Any] = {
        "id": fid,
        "answer": kind,
        "title": "Resuming counts an extra row",
        "proof": "The total is documented as the number of items",
        "novelty": "NEW",
        "search": "No local matches",
    }
    if kind == "false alarm":
        entry["reason"] = "The manual documents this (docs/manual.md:7)"
    elif kind != "already reported":
        entry |= {
            "impact": "The report counts two rows and nothing corrects it",
            "trigger": "Resume one item",
            "cause": "Adds one to the saved total",
            "expected": "One item",
            "fix": "Use the stored total, not tested",
            "sites": ["report.py:3"],
        }
    if kind == "real":
        entry |= {"method": "Public API", "trials": "1/1", "wrong": "resumed 2", "normal": "one 1"}
    return {**entry, **changes}


class Agent:
    """Stands in for the agent. It writes and runs a script for each finding, then gives the prepared replies."""

    def __init__(self, *replies: Any, script: str = SCRIPT) -> None:
        self.replies, self.script = list(replies), script
        self.prompts: list[str] = []
        self.resumed: list[Path | None] = []
        self.efforts: list[str | None] = []

    def __call__(self, adapter: Path, prompt: str, prompt_file: Path, log: Path, **kwargs: Any) -> tuple[int, str]:
        self.prompts.append(prompt)
        self.efforts.append(kwargs["effort"])
        self.resumed.append(kwargs["resume_from"])
        reply = self.replies.pop(0)
        if isinstance(reply, int):
            return reply, ""
        if self.script:
            for fid in ("CR-D-3", "CR-D-1", "MC-1"):
                (log.parent / f"{fid}.sh").write_text(self.script)
                subprocess.run(["sh", str(log.parent / "replay.sh"), fid], check=True, capture_output=True)
        log.with_suffix(".resume.json").write_text("{}")
        return 0, reply if isinstance(reply, str) else json.dumps({"bugs": reply})


@pytest.fixture
def cfg(tmp_path: Path) -> C.ConfirmConfig:
    ws = phaselib.Workspace(["T"], run_dir=tmp_path)
    work = ws.work_dir("T")
    (work / "spec").mkdir(parents=True)
    findings = [
        {"id": fid, "source": "code-review", "title": f"Defect {fid}", "affected_code": ["report.py:3"]}
        for fid in ("CR-D-1", "CR-D-3")
    ]
    (work / "spec/candidates.json").write_text(json.dumps({"findings": findings}))
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "report.py").write_text("def count(resume):\n    total = 1\n    return total + int(resume)\n")
    persistent_findings.configure(work, repo, "trial")
    return C.ConfirmConfig(
        name="T", ws=ws, adapter=tmp_path / "unused", worktree=False, frontier=True, repo_dir=str(repo)
    )


def confirm(cfg: C.ConfirmConfig, agent: Agent) -> int:
    with patch.object(C, "run_agent_blocking", agent):
        return C.run_parallel_confirmation(cfg)


def statuses(cfg: C.ConfirmConfig) -> dict[str, str]:
    paths = (cfg.ws.work_dir("T") / "confirmation").glob("*/verdict.json")
    return {path.parent.name: json.loads(path.read_text())["status"] for path in paths}


def test_one_agent_gives_every_finding_its_final_verdict(cfg: C.ConfirmConfig) -> None:
    work = cfg.ws.work_dir("T")
    agent = Agent([answer("CR-D-1"), answer("CR-D-3", "false alarm", title="No further defect")])
    assert confirm(cfg, agent) == 0
    assert len(agent.prompts) == 1 and agent.prompts[0].startswith("# Settle 2 suspected bugs")
    assert statuses(cfg) == {"CR-D-1": "REPRODUCED", "CR-D-3": "FALSE POSITIVE"}

    report = (work / "confirmed-bugs.md").read_text()
    assert "Resuming counts an extra row" in report and "resumed 2" in report
    assert summary_view._reproduction(report) == "Public API"
    assert (work / "repro/test_bugCR-D-1_settled.sh").read_text() == SCRIPT
    assert (work / "repro/test_bugCR-D-1_run.log").read_text() == "one 1\nresumed 2\n\n[exit 0]\n"
    record = persistent_findings.validate_issue_proposal(work, work / "confirmation/CR-D-1/issue.json")
    assert record["reusable"] and record["dependencies"][0]["start"] == "    return total + int(resume)"
    assert not (work / "confirmation/CR-D-3/issue.json").exists()
    view = summary_view.load(work, Path.read_text, None)
    assert view is not None and "No further defect · The manual documents this" in "\n".join(summary_view.render(view))

    # Settled findings are not paid for again.
    assert confirm(cfg, Agent()) == 0


@pytest.mark.parametrize(
    ("kind", "status"),
    [("harmless today", "MASKED"), ("can’t show here", "ENV_LIMITED"), ("already reported", "DROPPED")],
)
def test_other_answers_keep_their_proof(cfg: C.ConfirmConfig, kind: str, status: str) -> None:
    novelty = "KNOWN (cite: docs/bugs.md:4; fix-status: unfixed)" if status == "DROPPED" else "NEW"
    kind_entry = answer("CR-D-1", kind, proof="Needs a 32-bit build", novelty=novelty)
    assert confirm(cfg, Agent([kind_entry, answer("CR-D-3", "false alarm")], script="")) == 0
    assert statuses(cfg) == {"CR-D-1": status, "CR-D-3": "FALSE POSITIVE"}
    work = cfg.ws.work_dir("T")
    assert "Needs a 32-bit build" in (work / "confirmation/CR-D-1/investigation.md").read_text()
    if status != "DROPPED":
        persistent_findings.validate_issue_proposal(work, work / "confirmation/CR-D-1/issue.json")


BAD: list[Any] = [
    "I could not finish.",
    [],
    [answer("CR-D-9")],
    [answer("CR-D-1", "open")],
    [answer("CR-D-1", proof=" ")],
    [answer("CR-D-1", title="x" * 161)],
    [answer("CR-D-1", novelty="unsure")],
    [answer("CR-D-1", novelty="KNOWN (cite: docs/bugs.md:4; fix-status: unfixed)")],
    [answer("CR-D-1", "already reported")],
    [answer("CR-D-1", "false alarm", reason="")],
    [answer("CR-D-1", impact="")],
    [answer("CR-D-1", sites=[])],
    [answer("CR-D-1", sites=["report.py:40"])],
    [answer("CR-D-1", sites=["../report.py:1"])],
    [answer("CR-D-1", method="Mock")],
    [answer("CR-D-1", trials="0/5")],
    [answer("CR-D-1", wrong="resumed 3")],
    [answer("CR-D-1", wrong="one 1")],
]


@pytest.mark.parametrize("bad", BAD)
def test_an_unusable_answer_goes_back_once_to_the_same_agent(cfg: C.ConfirmConfig, bad: Any) -> None:
    good = answer("CR-D-3")
    agent = Agent(bad if isinstance(bad, str) else [*bad, good], [answer("CR-D-1"), good])
    assert confirm(cfg, agent) == 0
    assert agent.resumed[0] is None and agent.resumed[1] is not None and agent.resumed[1].is_file()
    assert "- CR-D-1: " in agent.prompts[1] and ("- CR-D-3: " in agent.prompts[1]) == isinstance(bad, str)
    assert statuses(cfg) == {"CR-D-1": "REPRODUCED", "CR-D-3": "REPRODUCED"}


def test_a_finding_without_an_answer_stays_incomplete_and_is_settled_by_a_rerun(cfg: C.ConfirmConfig) -> None:
    refused = [answer("CR-D-1", proof=""), answer("CR-D-3")]
    agent = Agent(refused, refused)
    assert confirm(cfg, agent) == 1 and len(agent.prompts) == 2
    assert statuses(cfg) == {"CR-D-3": "REPRODUCED"}
    assert "missing proof" in (cfg.ws.work_dir("T") / "confirmation/CR-D-1/error.txt").read_text()
    again = Agent([answer("CR-D-1")])
    assert confirm(cfg, again) == 0 and "# Settle 1 suspected" in again.prompts[0]


def test_a_script_that_does_not_show_the_bug_proves_nothing(cfg: C.ConfirmConfig) -> None:
    (Path(cfg.repo_dir) / "report.py").write_text("def count(resume):\n    total = 1\n    return total\n")
    claim = [answer("CR-D-1", wrong="resumed 1"), answer("CR-D-3", "false alarm")]
    assert confirm(cfg, Agent(claim, claim)) == 1
    assert statuses(cfg) == {"CR-D-3": "FALSE POSITIVE"}


def test_failures_and_rate_limits_judge_nothing(cfg: C.ConfirmConfig) -> None:
    assert confirm(cfg, Agent(1)) == 1 and not statuses(cfg)
    assert confirm(cfg, Agent(75)) == 75 and not statuses(cfg)
    assert confirm(cfg, Agent([answer("CR-D-1"), answer("CR-D-3")])) == 0
    assert sorted(p.name for p in (cfg.ws.work_dir("T") / "confirmation/.groups").iterdir()) == ["1", "2", "3"]


@pytest.mark.parametrize("setting", [{"debate": True}, {"frontier": False}, {"repair_round": 1}, {"repo_dir": ""}])
def test_other_modes_keep_one_investigation_per_finding(cfg: C.ConfirmConfig, setting: dict[str, Any]) -> None:
    finding = C.Finding({"id": "CR-D-1", "source": "code-review"}, cfg.ws.work_dir("T") / "confirmation/CR-D-1")
    counterexample = C.Finding({"id": "MC-1", "source": "model-checking"}, finding.fdir)
    scenario = C.Finding({"id": "CR-3", "source": "code-review"}, finding.fdir)
    assert C._settled_in_groups(cfg, finding) and C._settled_in_groups(cfg, counterexample)
    assert not C._settled_in_groups(cfg, scenario)
    for key, value in setting.items():
        setattr(cfg, key, value)
    assert not C._settled_in_groups(cfg, finding) and not C._settled_in_groups(cfg, counterexample)


def test_a_claim_without_a_location_can_still_be_a_false_alarm(tmp_path: Path) -> None:
    result = settle.settle({"id": "CR-D-1"}, answer("CR-D-1", "false alarm"), tmp_path, tmp_path)
    assert result.status == "FALSE POSITIVE" and result.record is None


@pytest.mark.parametrize(
    ("adapter", "chosen", "variable", "used"),
    [
        ("claude-code", None, None, "medium"),
        ("claude-code", "high", None, "high"),
        ("codex", None, None, "medium"),
        ("codex", "low", None, "low"),
        ("codex", "", None, ""),
        ("codex", None, "high", None),  # the adapter reads its own variable
    ],
)
def test_every_agent_uses_medium_unless_the_user_chose_a_level(
    cfg: C.ConfirmConfig,
    monkeypatch: pytest.MonkeyPatch,
    adapter: str,
    chosen: str | None,
    variable: str | None,
    used: str | None,
) -> None:
    monkeypatch.delenv("CODEX_EFFORT", raising=False)
    if variable:
        monkeypatch.setenv("CODEX_EFFORT", variable)
    cfg.adapter, cfg.effort = Path(f"{adapter}.py"), chosen
    agent = Agent([answer("CR-D-1"), answer("CR-D-3")])
    assert confirm(cfg, agent) == 0 and agent.efforts == [used]
    assert confirm(cfg, Agent()) == 0
    cfg.effort = "max"  # another effort is another question, so the saved verdicts don't answer it
    assert confirm(cfg, Agent([answer("CR-D-1"), answer("CR-D-3")])) == 0


def modeled(cfg: C.ConfirmConfig, **changes: Any) -> None:
    """The outputs of the modeling agent for one defect, which consolidation listed beside a ledger defect."""
    work = cfg.ws.work_dir("T")
    settle.write_group(work / "modeling", Path(str(cfg.repo_dir)))
    (work / "modeling/MC-1.sh").write_text(SCRIPT)
    subprocess.run(["sh", str(work / "modeling/replay.sh"), "MC-1"], check=True, capture_output=True)
    (work / "spec/output").mkdir()
    (work / "spec/output/resume.out").write_text("Invariant Total is violated.")
    (work / "spec/MC.tla").write_text("---- MODULE MC ----\n====\n")
    entry = {
        **answer("MC-1"),
        "source": "model-checking",
        "invariant": "Total",
        "config": "MC.cfg",
        "counterexample": "spec/output/resume.out",
        "affected_code": ["report.py:3"],
        "summary": "Resume, then count",
        **changes,
    }
    (work / "spec/findings.json").write_text(json.dumps({"workflow_complete": True, "findings": [entry]}))
    path = work / "spec/candidates.json"
    listed = json.loads(path.read_text())["findings"][:1]
    claim = {k: entry[k] for k in ("id", "source", "title", "invariant", "counterexample", "affected_code", "summary")}
    path.write_text(json.dumps({"findings": [claim, *listed]}))
    C._write_candidate_cache(cfg, path)


def test_what_modeling_proved_needs_no_second_agent(cfg: C.ConfirmConfig) -> None:
    modeled(cfg, novelty="KNOWN (cite: issue 7; fix-status: unfixed)", trials="1/1 (deterministic)")
    work = cfg.ws.work_dir("T")
    agent = Agent([answer("CR-D-1")])
    assert confirm(cfg, agent) == 0
    assert len(agent.prompts) == 1 and "MC-1" not in agent.prompts[0]
    assert statuses(cfg) == {"CR-D-1": "REPRODUCED", "MC-1": "REPRODUCED"}
    report = (work / "confirmation/MC-1/investigation.md").read_text()
    assert "- **Source**: MC\n" in report and "resumed 2" in report and "| Public API | 1/1 |" in report
    assert (work / "repro/test_bugMC-1_settled.sh").read_text() == SCRIPT
    record = persistent_findings.validate_issue_proposal(
        work, work / "confirmation/MC-1/issue.json", source_kind="model-checking"
    )
    assert record["invariants"] == ["Total"]


@pytest.mark.parametrize("changes", [{"wrong": "resumed 3"}, {"answer": "already reported"}, {"answer": ""}])
def test_what_modeling_did_not_prove_is_settled_with_the_others(cfg: C.ConfirmConfig, changes: dict[str, str]) -> None:
    modeled(cfg, **changes)
    agent = Agent([answer("CR-D-1"), answer("MC-1", "false alarm")])
    assert confirm(cfg, agent) == 0
    assert agent.prompts[0].startswith("# Settle 2 suspected bugs") and "spec/output/resume.out" in agent.prompts[0]
    assert statuses(cfg) == {"CR-D-1": "REPRODUCED", "MC-1": "FALSE POSITIVE"}


def test_one_agent_models_with_only_the_brief(cfg: C.ConfirmConfig, monkeypatch: pytest.MonkeyPatch) -> None:
    phase, work = phaselib.SpecValidationPhase(), cfg.ws.work_dir("T")
    monkeypatch.setattr(cfg.ws, "find_repo_dir", lambda name: Path(str(cfg.repo_dir)))
    cfg.ws.opts = {"workflow": "frontier"}
    assert not phase.check(cfg.ws, ["T"])
    (work / "modeling-brief.md").write_text("Can resuming count a row twice?")
    assert phase.check(cfg.ws, ["T"])
    prompt = phase.build_prompt(cfg.ws, "T")
    assert prompt.startswith("# Model T\n") and str(work / "modeling-brief.md") in prompt
    assert (work / "modeling/replay.sh").is_file()

    cfg.ws.opts["second-look"] = True
    assert not phase.check(cfg.ws, ["T"])  # there is nothing to look at yet
    (work / "spec/findings.json").write_text("{}")
    assert phase.check(cfg.ws, ["T"])
    second = phase.build_prompt(cfg.ws, "T")
    assert second.startswith("# What was missed in T?\n") and second.endswith(prompt[prompt.index("## Leave behind") :])
    log = phase.agent_files(cfg.ws, "T")["log"]
    assert log.name == "second-look.log"
    log.write_text("")
    phase.prepare_fresh_outputs(cfg.ws, "T")
    assert log.is_file()
    del cfg.ws.opts["second-look"]
    phase.prepare_fresh_outputs(cfg.ws, "T")
    assert not log.exists()  # new models need a new second look
    assert "--workflow=frontier" in str(phase.validate_options({"second-look": True}))

    assert "standard or frontier" in str(phase.validate_options({"workflow": "frontie"}))
    assert "--repair" in str(phase.validate_options({"workflow": "frontier", "repair": True}))
    monkeypatch.delenv("CODEX_EFFORT", raising=False)
    assert phase.default_effort("codex", {"workflow": "frontier"}) == "medium"
    assert phase.default_effort("codex", {}) is None
    monkeypatch.setenv("CODEX_EFFORT", "high")
    assert phase.default_effort("codex", {"workflow": "frontier"}) is None


def test_modeling_and_the_second_look_replace_three_phases(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    started: list[tuple[str, bool]] = []

    def phase(self: Any, banner: str, script: str, args: list[str]) -> None:
        assert ("--workflow=frontier" in args) == (self.byom_path is None)
        started.append((script, "--second-look" in args))

    monkeypatch.setattr(pipelinelib.Pipeline, "_phase", phase)
    monkeypatch.setattr(pipelinelib.Pipeline, "advance_confirmation_generation", lambda self, number: None)
    monkeypatch.setattr(pipelinelib.Pipeline, "get_work_dir", lambda self, name: str(tmp_path))
    pipeline = pipelinelib.Pipeline()
    assert pipeline.parse_args(["--workflow=frontier", "T|g|l|r"]) is None
    launcher = "launch_spec_validation.sh"
    pipeline.run_phase3_validation()
    assert started == [(launcher, False), (launcher, True)]

    pipeline._manual_resume_phase = "spec_validation"
    started.clear()
    pipeline.run_phase3_validation()  # stopped while modeling
    assert started == [(launcher, False), (launcher, True)]
    (tmp_path / "second-look.log").write_text("")
    started.clear()
    pipeline.run_phase3_validation()  # stopped during the second look
    assert started == [(launcher, True)]

    pipeline.byom_path = tmp_path
    started.clear()
    pipeline.run_phase3_validation()
    assert started == [(launcher, False)]


def test_groups_are_small_even_and_follow_the_code() -> None:
    found = {f"CR-D-{i}": {"affected_code": [f"{'b' if i % 2 else 'a'}.py:{i * 10}"]} for i in range(1, 8)}
    split = settle.groups(found)
    assert [len(ids) for ids in split] == [3, 4] and split[0] == ["CR-D-2", "CR-D-4", "CR-D-6"]
    assert settle.groups({"CR-1": {}}) == [["CR-1"]]


def test_the_option_reaches_its_phases_and_survives_a_resume(tmp_path: Path) -> None:
    pipeline, restored = pipelinelib.Pipeline(), pipelinelib.Pipeline()
    assert pipeline.parse_args(["--workflow=frontier", "T|g|l|r"]) is None and restored.parse_args([]) is None
    restored._restore_resume_configuration(pipeline._resume_configuration_document())
    for phase in ("confirm", "validate"):
        assert "--workflow=frontier" in restored._phase_args(["T"], phase=phase)
    restored.byom_path = tmp_path  # supplied models go through the standard phases
    assert "--workflow=frontier" not in restored._phase_args(["T"], phase="validate")
    for phase in ("analyze", "specgen", "harness", "classify", "repair"):
        assert "--workflow=frontier" not in restored._phase_args(["T"], phase=phase)
    assert "--workflow=frontier" not in restored._phase_args(["T"], pre=["--repair-round=1"], phase="confirm")
    assert pipelinelib.Pipeline().parse_args(["--legacy-confirm", "--workflow=frontier"]) == 1


def test_a_run_keeps_its_workflow_unless_it_starts_fresh(capsys: pytest.CaptureFixture[str]) -> None:
    assert pipelinelib.Pipeline().parse_args(["--workflow=frontie", "T|g|l|r"]) == 1
    assert "standard or frontier" in capsys.readouterr().err
    phase = phaselib.BugConfirmationPhase()
    assert "standard or frontier" in str(phase.validate_options({"workflow": "frontie"}))
    for first, then in (("frontier", "standard"), ("standard", "frontier")):
        original, resumed = pipelinelib.Pipeline(), pipelinelib.Pipeline()
        assert original.parse_args([f"--workflow={first}", "T|g|l|r"]) is None
        assert resumed.parse_args([f"--workflow={then}"]) is None
        stored = original._resume_configuration_document()
        with pytest.raises(resumelib.ResumeError, match=f"uses the {first} workflow; pass --fresh-context"):
            resumed._restore_resume_configuration(stored)
        resumed._restore_resume_configuration(stored, allow_overrides=True)
        assert resumed.workflow == then


def test_hybrid_runs_keep_the_ordinary_workflow(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    config = tmp_path / "agents.json"
    profile = {"agent": "codex", "model": "gpt-6.3-astra", "effort": "xhigh"}
    config.write_text(json.dumps({"version": 1, "default_profile": "main", "profiles": {"main": profile}}))
    hybrid = f"--agent-config={config}"
    for argv in ([hybrid, "--workflow=frontier", "T"], ["--workflow=frontier", hybrid, "T"]):
        assert pipelinelib.Pipeline().parse_args(argv) == 1
        assert "--agent-config conflicts with --workflow=frontier" in capsys.readouterr().err
    # --fresh-context can change agents or enable the option, but never end up with both.
    for first, then in ((hybrid, "--workflow=frontier"), ("--workflow=frontier", hybrid)):
        original, resumed = pipelinelib.Pipeline(), pipelinelib.Pipeline()
        assert original.parse_args([first, "T|g|l|r"]) is None and resumed.parse_args([then]) is None
        with pytest.raises(resumelib.ResumeError, match="--agent-config conflicts with --workflow=frontier"):
            resumed._restore_resume_configuration(original._resume_configuration_document(), allow_overrides=True)
