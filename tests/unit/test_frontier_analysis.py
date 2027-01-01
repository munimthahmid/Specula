"""Frontier discovery keeps one record per suspicion for modeling and confirmation."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from specular import brief, confirmlib, notes, output_index, persistent_findings, phaselib

ROW: dict[str, Any] = {
    "id": "D-1",
    "location": ["counter.py:20"],
    "trigger": "Two read-modify-write operations overlap",
    "wrong_behavior": "Only one increment is visible",
    "evidence": "The store at line 20 uses a stale read. No test yet.",
    "verification": "MC",
    "scenario": "Scenario 3",
    "category": "concurrency",
    "known": None,
}


@pytest.fixture
def workspace(tmp_path: Path) -> phaselib.Workspace:
    repo = tmp_path / "source with spaces"
    repo.mkdir()
    ws = phaselib.Workspace(["app"], artifact=str(repo), run_dir=tmp_path / "run", opts={"pipeline": "frontier"})
    work = ws.work_dir("app")
    work.mkdir(parents=True)
    (work / brief.BRIEF).write_text("What happens when increments overlap?")
    (work / "modeling-brief-detail.md").write_text("### Scenario 3: Overlapping increments\n")
    (work / "analysis-report.md").write_text("Checked the caller and storage paths.")
    brief.ledger(work).write_text(json.dumps({"defects": [ROW]}))
    return ws


def test_frontier_is_explicit_and_keeps_scope(workspace: phaselib.Workspace, monkeypatch: pytest.MonkeyPatch) -> None:
    phase, work = phaselib.CodeAnalysisPhase(), workspace.work_dir("app")
    target = "app|owner/app|Python|counter|reference"
    (work / ".prompt-extra.md").write_text("Include the storage callback.")
    monkeypatch.setenv(notes.NOTES_ENV, "on")
    workspace.opts.clear()
    default = phase.build_prompt(workspace, target)
    assert phase.parse_flag("--pipeline=standard", workspace.opts)
    assert phase.build_prompt(workspace, target) == default
    assert "code-analysis" in default
    assert phase.parse_flag("--pipeline=frontier", workspace.opts)
    assert phase.validate_options(workspace.opts) is None
    assert "standard or frontier" in str(phase.validate_options({"pipeline": "other"}))
    assert not phase.parse_flag("--legacy-confirm", workspace.opts)
    prompt = phase.build_prompt(workspace, target)
    for value in ("owner/app", "Python", "counter|reference", workspace.artifact, str(work), "INDEX.md", brief.LEDGER):
        assert value in prompt
    assert prompt.endswith("Include the storage callback.")
    assert "code-analysis" not in prompt and "persistent-findings.md" not in prompt
    index = work / persistent_findings.INDEX
    index.parent.mkdir(parents=True)
    index.write_text('{"CR-1": {"title": "A prior finding"}}')
    assert "persistent-findings.md" in phase.build_prompt(workspace, "app")


def test_untested_and_known_rows_reach_consumers(
    workspace: phaselib.Workspace, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv(phaselib.BYOM_PATH_ENV, raising=False)
    work = workspace.work_dir("app")
    rows = [ROW, dict(ROW, id="D-2", verification="CR", scenario=None, known="issue 2")]
    original = json.dumps({"defects": rows})
    brief.ledger(work).write_text(original)
    phase = phaselib.CodeAnalysisPhase()
    assert not phase.finalize_outputs(workspace, ["app"], adapter=work, dry_run=False)
    assert not phase.check_handoff(workspace, ["app"], dry_run=False)
    for prompt in (
        phaselib.SpecGenerationPhase().build_prompt(workspace, "app"),
        phaselib.ReviewPhase()._analysis_prompt(work, "app"),
    ):
        for path in [*brief.documents(work), brief.ledger(work)]:
            assert str(path) in prompt
        assert ROW["trigger"] not in prompt
    assert confirmlib._ledger_ids(work) == ["D-1", "D-2"]
    assert brief.ledger(work).read_text() == original
    assert "[Defect ledger](defect-ledger.json)" in output_index.render_target_index("app", work)


@pytest.mark.parametrize(
    "content",
    [
        "",
        "[]",
        "{}",
        '{"defects":null}',
        '{"defects":[true]}',
        json.dumps({"defects": [ROW, ROW]}),
        json.dumps({"defects": [dict(ROW, id="CR-2")]}),
        json.dumps({"defects": [dict(ROW, trigger=" ")]}),
        json.dumps({"defects": [dict(ROW, location=[])]}),
        json.dumps({"defects": [dict(ROW, location=[1])]}),
        json.dumps({"defects": [dict(ROW, wrong_behavior=None)]}),
        json.dumps({"defects": [dict(ROW, evidence={})]}),
        json.dumps({"defects": [dict(ROW, verification="maybe")]}),
        json.dumps({"defects": [dict(ROW, scenario="Scenario 9")]}),
    ],
)
def test_malformed_ledger_is_not_a_clean_run(workspace: phaselib.Workspace, content: str) -> None:
    work = workspace.work_dir("app")
    brief.ledger(work).write_text(content)
    phase = phaselib.CodeAnalysisPhase()
    assert phase.finalize_outputs(workspace, ["app"], adapter=work, dry_run=False) == [("app", 1)]
    assert brief.ledger(work).read_text() == content


def test_explicitly_empty_is_different_from_missing(workspace: phaselib.Workspace) -> None:
    phase, work = phaselib.CodeAnalysisPhase(), workspace.work_dir("app")
    brief.ledger(work).unlink()
    brief.validate_ledger(work, allow_legacy=True)
    assert not phase.finalize_outputs(workspace, ["app"], adapter=work, dry_run=True)
    assert phase.finalize_outputs(workspace, ["app"], adapter=work, dry_run=False) == [("app", 1)]
    brief.ledger(work).write_text('{"defects":[]}')
    assert not phase.finalize_outputs(workspace, ["app"], adapter=work, dry_run=False)
    (work / "analysis-report.md").write_text("  ")
    assert phase.finalize_outputs(workspace, ["app"], adapter=work, dry_run=False) == [("app", 1)]
    workspace.opts.clear()
    brief.ledger(work).unlink()
    assert not phase.finalize_outputs(workspace, ["app"], adapter=work, dry_run=False)


def test_missing_row_referenced_in_a_companion(workspace: phaselib.Workspace) -> None:
    work = workspace.work_dir("app")
    detail = work / "modeling-brief-detail.md"
    heading = "### Scenario 3: Compare D-1 to the previous CR-D-7\n"
    detail.write_text(heading)
    brief.validate_ledger(work)
    detail.write_text(heading + "See D-2 for the second writer.")
    with pytest.raises(ValueError, match="missing defects .* D-2"):
        brief.validate_ledger(work)


def test_brief_without_a_link_still_requires_its_ledger_on_resume(workspace: phaselib.Workspace) -> None:
    phase, work = phaselib.CodeAnalysisPhase(), workspace.work_dir("app")
    path = work / brief.BRIEF
    for _ in range(2):
        assert not phase.finalize_outputs(workspace, ["app"], adapter=work, dry_run=False)
    assert path.read_text().count(brief.LEDGER) == 1
    brief.ledger(work).unlink()
    with pytest.raises(FileNotFoundError):
        brief.validate_ledger(work, allow_legacy=True)
    path.write_text("  ")
    brief.link_ledger(work)
    assert not path.read_text().strip()


def test_fresh_analysis_cannot_inherit_previous_defects(
    workspace: phaselib.Workspace, capsys: pytest.CaptureFixture[str]
) -> None:
    phase, work = phaselib.CodeAnalysisPhase(), workspace.work_dir("app")
    phase.prepare_fresh_outputs(workspace, "app")
    (work / brief.BRIEF).write_text("New behavior and contracts. No suspected defects.")
    (work / "analysis-report.md").write_text("Checked a different revision.")
    assert phase.finalize_outputs(workspace, ["app"], adapter=work, dry_run=False) == [("app", 1)]
    message = capsys.readouterr().out
    assert brief.LEDGER in message and "modeling-brief-detail.md" in message
    brief.ledger(work).write_text('{"defects":[]}')
    (work / "modeling-brief-detail.md").unlink()
    assert not phase.finalize_outputs(workspace, ["app"], adapter=work, dry_run=False)
