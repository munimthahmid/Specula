"""Single-input CI reporting, with the existing one-shot-compatible issue store."""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest

from specular import ci_init, ci_result, ci_verdict, github_ci, output_index, resource_summary
from specular import persistent_findings as issues
from specular.ci_store import CIError, write_json
from specular.resource_summary import _confirmation_finding_statuses, findings_fragment_issue


def finding(fid: str = "CR-3", status: str = "REPRODUCED") -> dict[str, Any]:
    return {
        "id": fid,
        "title": "Configuration admission released before application",
        "status": status,
        "source": "code-review",
        "cause": "The admission cursor advances before membership application.",
        "trigger": "Advance the first entry, then propose another change before applying it.",
        "consequence": "A second membership entry commits before the first takes effect.",
        "evidence": ["spec/confirmation.md"],
        "severity": "High",
        "persistence": {
            "premises": ["The caller may acknowledge work before applying membership."],
            "dependencies": [{"root": "source", "path": "raft.go"}],
        },
    }


def result(work: Path, rows: list[dict[str, Any]], run: str = "v2") -> None:
    write_json(
        work / ci_result.FILENAME,
        {
            "version": 1,
            "run_id": run,
            "summary": "Fixture update checked; no real verification performed.",
            "validation_limits": ["Fixture tests only."],
            "findings": rows,
        },
    )


@pytest.fixture
def workspace(tmp_path: Path) -> tuple[Path, Path, Path]:
    source, old, work = (tmp_path / name for name in ("ci-source", "old", "work"))
    source.mkdir()
    (source / "raft.go").write_text("advance before apply\n")
    for args in (
        ["init", "-q"],
        ["add", "."],
        ["-c", "user.name=Fixture", "-c", "user.email=f@example.com", "commit", "-qm", "fixture"],
    ):
        subprocess.run(["git", "-C", str(source), *args], check=True, capture_output=True)
    for directory in (old, work):
        (directory / "spec").mkdir(parents=True)
        (directory / "spec/confirmation.md").write_text("Fixture confirmation, not a real experiment.\n")
    issues.configure(work, source, "v2", old)
    write_json(tmp_path / "ci-input.json", {ci_result.VERSION_KEY: 1, "old_model": str(old)})
    return source, old, work


def seed(source: Path, old: Path, work: Path, fid: str = "CR-3", **fields: str | list[str]) -> None:
    item = {**finding(fid), **fields}
    metadata = item.pop("persistence")
    issues.record_issue(old, source, "v1", {**item, **metadata, "sites": [], "actions": [], "invariants": []})
    issues.import_history(work, old)
    issues.configure(work, source, "v2", old)


def test_rechecked_cr3_requires_only_one_result_file(workspace: tuple[Path, Path, Path]) -> None:
    source, old, work = workspace
    seed(source, old, work)
    original = (old / issues._record_path("CR-3")).read_bytes()
    result(work, [finding()])
    assert ci_result.generate(work, source, "v2", old) == "FAIL"
    record = issues.load(work, "CR-3")
    assert record["origin_run"] == "v2"
    assert record["reusable"]
    assert issues.check(work, source, "CR-3") == []
    assert (old / issues._record_path("CR-3")).read_bytes() == original
    assert all((work / name).is_file() for name in ci_result.REPORTS)
    assert _confirmation_finding_statuses((work / ".confirmed-bugs.md").read_text()) == {"CR-3": "REPRODUCED"}
    assert (
        findings_fragment_issue((work / ".summary-findings.md").read_text(), (work / ".confirmed-bugs.md").read_text())
        is None
    )
    # Publication repeats the existing validator, without another proposal or AI write.
    assert ci_verdict.finalize(work, source, "v2", previous=old) == "FAIL"
    assert ci_result.generate(work, source, "v2", old) == "FAIL"
    assert (work / ".confirmed-bugs.md").read_text().count("## Entry 1:") == 1


@pytest.mark.parametrize(
    "metadata",
    [
        None,
        {},
        {"premises": []},
        {"dependencies": "wrong"},
        {"premises": ["Valid premise"], "dependencies": [{"root": [], "path": "raft.go"}]},
        {"premises": ["Valid premise"], "dependencies": [{"root": "source", "path": "missing.go"}]},
    ],
)
def test_missing_reuse_metadata_keeps_current_bug_and_disables_reuse(
    workspace: tuple[Path, Path, Path], metadata: Any
) -> None:
    source, old, work = workspace
    seed(source, old, work)
    row = finding()
    row["persistence"] = metadata
    result(work, [row])
    assert ci_result.generate(work, source, "v2", old) == "FAIL"
    assert not issues.load(work, "CR-3")["reusable"]
    assert issues.check(work, source, "CR-3")
    assert "Not automatically reusable" in (work / ".confirmed-bugs.md").read_text()
    assert ci_verdict.finalize(work, source, "v2", previous=old) == "FAIL"


def test_model_linked_finding_needs_model_dependencies_for_reuse(workspace: tuple[Path, Path, Path]) -> None:
    source, old, work = workspace
    row = finding()
    row["persistence"]["invariants"] = ["ConfigSafety"]
    result(work, [row])
    assert ci_result.generate(work, source, "v2", old) == "FAIL"
    assert not issues.load(work, "CR-3")["reusable"]


def test_reuse_keeps_original_record_and_checks_changed_dependencies(workspace: tuple[Path, Path, Path]) -> None:
    source, old, work = workspace
    seed(source, old, work)
    original = issues.load(old, "CR-3")
    result(work, [{"id": "CR-3", "reuse": "Same mechanism, consequence, and caller contract."}])
    assert ci_result.generate(work, source, "v2", old) == "FAIL"
    assert ci_result.generate(work, source, "v2", old) == "FAIL"
    assert issues.load(work, "CR-3") == original
    assert "historical conclusion reused" in (work / "confirmed-bugs.md").read_text()
    assert "Likelihood" not in (work / "confirmed-bugs.md").read_text()
    (source / "raft.go").write_text("apply before advance\n")
    with pytest.raises(CIError, match="reanalysis required"):
        ci_result.generate(work, source, "v2", old)


def test_fixed_record_is_removed_but_retained_in_current_report(workspace: tuple[Path, Path, Path]) -> None:
    source, old, work = workspace
    seed(source, old, work, "MC-1")
    result(work, [finding("MC-1", "FIXED")])
    assert ci_result.generate(work, source, "v2", old) == "PASS"
    assert issues.index(work) == {}
    assert "FIXED" in (work / ".confirmed-bugs.md").read_text()
    assert issues.index(old)
    assert ci_result.generate(work, source, "v2", old) == "PASS"


def test_mixed_fixed_and_unresolved_results_remain_parseable(workspace: tuple[Path, Path, Path]) -> None:
    source, old, work = workspace
    seed(source, old, work, "MC-1")
    result(work, [finding("MC-1", "FIXED"), finding("CR-3")])
    assert ci_result.generate(work, source, "v2", old) == "FAIL"
    report = (work / ".confirmed-bugs.md").read_text()
    fragment = (work / ".summary-findings.md").read_text()
    assert findings_fragment_issue(fragment, report) is None
    assert _confirmation_finding_statuses(report, impact_only=False) == {"MC-1": "FIXED", "CR-3": "REPRODUCED"}
    assert _confirmation_finding_statuses(report) == {"CR-3": "REPRODUCED"}
    assert set(issues.index(work)) == {"CR-3"}
    assert not (work / issues._record_path("MC-1")).exists()
    assert not (work / issues.DIRECTORY / "evidence/MC-1").exists()


@pytest.mark.parametrize(
    "status,verdict",
    [
        ("REPRODUCED", "FAIL"),
        ("ENV_LIMITED", "FAIL"),
        ("MASKED", "WARNING"),
        ("FALSE POSITIVE", "PASS"),
        ("DROPPED", "PASS"),
        ("FIXED", "PASS"),
        ("NEEDS MORE INFO", "PASS"),
        ("DEFERRED", "PASS"),
    ],
)
def test_status_semantics_are_unchanged(workspace: tuple[Path, Path, Path], status: str, verdict: str) -> None:
    source, old, work = workspace
    result(work, [finding(status=status)])
    assert ci_result.generate(work, source, "v2", old) == verdict
    assert bool(issues.index(work)) == (status in issues.LIVE)


def test_combined_report_shows_ratings_for_confirmed_bugs_only(workspace: tuple[Path, Path, Path]) -> None:
    source, old, work = workspace
    unrated = finding("MC-2", "MASKED")
    del unrated["severity"]
    result(work, [finding(), unrated, finding("MC-3", "FALSE POSITIVE")])
    assert ci_result.generate(work, source, "v2", old) == "FAIL"
    report = (work / ".bug-severity.md").read_text()
    assert "| CR-3 | REPRODUCED | High |" in report
    assert "| MC-2 | MASKED | Unassessed |" in report
    assert "| MC-3 | FALSE POSITIVE | — |" in report
    assert "- High: 1" in report
    assert "- Unassessed unresolved findings: 1" in report
    public = (work / "confirmed-bugs.md").read_text()
    assert "[Bug 1](#bug-1-" in public
    assert "| Reproduced | High | A second membership entry" in public
    assert not (work / "bug-severity.md").exists()
    assert "bug-severity.md" not in (work / "ci-report.md").read_text()
    assert "MC-2" not in public and "CR-3" not in public
    assert "REPRODUCED" not in public and "unresolved" not in public
    for name in (".confirmed-bugs.md", ".summary-findings.md"):
        assert "High" not in (work / name).read_text()
    assert "Likelihood" not in public


def test_likelihood_is_reported_and_sorted_without_changing_the_verdict(workspace: tuple[Path, Path, Path]) -> None:
    source, old, work = workspace
    rare = dict(finding(), likelihood="Low", conditions="Needs A | B\nand two simultaneous failures.")
    common = dict(finding("CR-4"), likelihood="High", conditions="A normal restart is enough.")
    result(work, [rare, common, finding("CR-5"), finding("CR-6", "MASKED")])
    assert ci_result.generate(work, source, "v2", old) == "FAIL"
    summary = resource_summary.render_summary(resource_summary.TargetState("demo", run_complete=True), work_dir=work)
    for page in (summary, (work / "ci-report.md").read_text()):
        assert page.index("| High | High |") < page.index("| High | Low |") < page.index("| High | — |")
        assert "[Bug 2](confirmed-bugs.md#bug-2-" in page
    report = (work / "confirmed-bugs.md").read_text()
    assert "**Likelihood** · Low · Needs A | B and two simultaneous failures." in report
    assert "**Likelihood** · High · A normal restart is enough." in report
    assert report.count("**Likelihood**") == 2
    assert r"Low | Needs A \| B and two simultaneous failures." in (work / ".bug-severity.md").read_text()
    for name in (".confirmed-bugs.md", ".summary-findings.md", "ci-verdict.json"):
        assert "likelihood" not in (work / name).read_text().lower()


@pytest.mark.parametrize(
    "fields",
    [
        {"likelihood": "Critical", "conditions": "A normal restart."},
        {"likelihood": "Medium"},
        {"likelihood": "Medium", "conditions": "N/A"},
        {"conditions": "A normal restart."},
        {"status": "ENV_LIMITED", "likelihood": "High", "conditions": "A normal restart."},
        {"status": "MASKED", "likelihood": "Low", "conditions": "Two failures."},
        {"status": "FALSE POSITIVE", "likelihood": "Low", "conditions": "Two failures."},
    ],
)
def test_invalid_likelihood_rejected_before_publication(
    workspace: tuple[Path, Path, Path], fields: dict[str, str]
) -> None:
    source, old, work = workspace
    result(work, [{**finding(), **fields}])
    with pytest.raises(CIError, match="CR-3:.*(likelihood|conditions)"):
        ci_result.generate(work, source, "v2", old)
    assert not (work / "ci-report.md").exists()
    assert not issues.index(work)


def test_reuse_keeps_severity_without_inventing_likelihood(workspace: tuple[Path, Path, Path]) -> None:
    source, old, work = workspace
    result(old, [finding()], "v1")
    ci_result.generate(old, source, "v1", None)
    issues.import_history(work, old)
    result(work, [{"id": "CR-3", "reuse": "The same retry path is still reachable."}])
    assert ci_result.generate(work, source, "v2", old) == "FAIL"
    page = (work / "confirmed-bugs.md").read_text()
    assert "| High |" in page
    assert "Likelihood" not in page


def test_reuse_does_not_take_ratings_from_a_different_confirmation_with_the_same_id(
    workspace: tuple[Path, Path, Path],
) -> None:
    source, old, work = workspace
    seed(source, old, work)
    # CI initialization keeps an imported record if a new worker's proposal
    # is invalid. The new classification describes a different confirmation.
    (old / "confirmation/CR-3").mkdir(parents=True)
    write_json(old / "confirmation/CR-3" / issues.SET_ASIDE_PROPOSAL, {"id": "CR-3"})
    (old / ".confirmed-bugs.md").write_text(
        "| Entry | Finding | Status | Counts as final bug? |\n|---|---|---|---|\n"
        "| 1 | CR-3 | REPRODUCED | yes |\n\n## Entry 1: Unrelated startup crash\n"
    )
    (old / ".bug-severity.md").write_text(
        "| Entry | Finding | Status | Severity | Reasoning | Likelihood | Conditions |\n"
        "|---|---|---|---|---|---|---|\n"
        "| 1 | CR-3 | REPRODUCED | Critical | Crash. | High | Any restart. |\n"
    )
    ci_verdict.from_confirmation(old, "init")
    ci_verdict.finalize(old, source, "init")
    assert issues.load(old, "CR-3")["origin_run"] == "v1"
    result(work, [{"id": "CR-3", "reuse": "The original admission issue still applies."}])
    assert ci_result.generate(work, source, "v2", old) == "FAIL"
    page = (work / "confirmed-bugs.md").read_text()
    assert finding()["title"] in page
    assert "Unassessed" in page and "Likelihood" not in page
    assert "Any restart." not in page


def test_ratings_and_literal_trigger_survive_multiple_updates(workspace: tuple[Path, Path, Path]) -> None:
    source, old, work = workspace
    trigger = "Pass `a  b` to the tokenizer."
    result(old, [dict(finding(), trigger=trigger, likelihood="Medium", conditions=trigger)], "v1")
    ci_result.generate(old, source, "v1", None)
    newer = work.parent / "newer"
    newer.mkdir()
    for previous, current, run in ((old, work, "v2"), (work, newer, "v3")):
        issues.import_history(current, previous)
        issues.configure(current, source, run, previous)
        result(current, [{"id": "CR-3", "reuse": "Same tokenizer.", "severity": None}], run)
        assert ci_result.generate(current, source, run, previous) == "FAIL"
    for directory in (old, work, newer):
        page = (directory / "confirmed-bugs.md").read_text()
        assert "| High | Medium |" in page
        assert f"**Likelihood** · Medium · {trigger}" in page
        assert f"**Trigger scenario**: {trigger}" in page


def test_legacy_incremental_reassessment_does_not_inherit_stale_classification(
    workspace: tuple[Path, Path, Path],
) -> None:
    source, old, work = workspace
    seed(source, old, work)
    # Legacy incremental runs refreshed the verdict and issue, but could leave
    # the original initialization's confirmation and severity tables untouched.
    (old / "ci-report.md").write_text("Reassessed the admission bug.")
    write_json(
        old / ci_verdict.FILENAME,
        {
            "version": 1,
            "run_id": "v1",
            "findings": [{"id": "CR-3", "status": "REPRODUCED", "evidence": "spec/confirmation.md"}],
        },
    )
    (old / "confirmed-bugs.md").write_text("| Bug | Finding | Status |\n|---|---|---|\n| 1 | CR-3 | REPRODUCED |\n")
    (old / "bug-severity.md").write_text(
        "| Entry | Finding | Status | Severity | Reasoning |\n|---|---|---|---|---|\n"
        "| 1 | CR-3 | REPRODUCED | Low | Previously only a delayed reply. |\n"
    )
    result(work, [{"id": "CR-3", "reuse": "Same admission issue."}])
    assert ci_result.generate(work, source, "v2", old) == "FAIL"
    assert "Unassessed" in (work / "confirmed-bugs.md").read_text()


@pytest.mark.parametrize("mismatch", ["entry", "status", "receipt", "verdict"])
def test_reuse_skips_unmatched_ratings_without_losing_the_verdict(
    workspace: tuple[Path, Path, Path], mismatch: str
) -> None:
    source, old, work = workspace
    result(old, [dict(finding(), likelihood="High", conditions="Any restart.")], "v1")
    ci_result.generate(old, source, "v1", None)
    issues.import_history(work, old)
    if mismatch in {"entry", "status"}:
        table = old / ".bug-severity.md"
        replacement = "2 | CR-3 | REPRODUCED" if mismatch == "entry" else "1 | CR-3 | MASKED"
        table.write_text(table.read_text().replace("1 | CR-3 | REPRODUCED", replacement))
    else:
        path = old / ci_verdict.FILENAME
        verdict = json.loads(path.read_text())
        if mismatch == "receipt":
            verdict["run_id"] = "another"
            verdict["findings"][0]["reuse"] = {"run_id": "another", "record_sha256": "stale"}
        else:
            verdict["findings"][0]["status"] = "MASKED"
        write_json(path, verdict)
    result(work, [{"id": "CR-3", "reuse": "Same admission issue."}])
    assert ci_result.generate(work, source, "v2", old) == "FAIL"
    page = (work / "confirmed-bugs.md").read_text()
    assert "Unassessed" in page and "Likelihood" not in page


@pytest.mark.parametrize("status", ["ENV_LIMITED", "MASKED"])
def test_reuse_keeps_severity_of_unreproduced_findings(workspace: tuple[Path, Path, Path], status: str) -> None:
    source, old, work = workspace
    result(old, [dict(finding(status=status), severity="Critical")], "v1")
    ci_result.generate(old, source, "v1", None)
    issues.import_history(work, old)
    result(work, [{"id": "CR-3", "reuse": "The same retry path is still reachable."}])
    ci_result.generate(work, source, "v2", old)
    ratings = (work / ".bug-severity.md").read_text()
    assert f"| CR-3 | {status} | Critical |" in ratings
    assert "Likelihood" not in ratings
    summary = resource_summary.render_summary(resource_summary.TargetState("demo", run_complete=True), work_dir=work)
    assert "| Critical |" in summary


@pytest.mark.parametrize("byom", [False, True])
def test_reuse_preserves_full_run_rating_with_multiline_impact(workspace: tuple[Path, Path, Path], byom: bool) -> None:
    source, old, work = workspace
    trigger = "Use this configuration:\n```yaml\nretries:\n  limit: 0\n```"
    (old / ".confirmed-bugs.md").write_text(
        "| Entry | Finding | Status | Counts as final bug? |\n|---|---|---|---|\n"
        "| 1 | CR-3 | REPRODUCED | yes |\n\n## Entry 1: Lost change\n"
    )
    (old / ".bug-severity.md").write_text(
        "## Per-entry classification\n\n"
        "| Entry | Finding | Status | Severity | Reasoning | Likelihood | Conditions |\n"
        "|---|---|---|---|---|---|---|\n"
        "\n| 1 | [CR-3](confirmed-bugs.md#entry-1-lost-change) | REPRODUCED | High | Data loss. | Low | Two retries. |\n"
    )
    seed(
        source,
        old,
        work,
        trigger=trigger,
        consequence="The first change is lost.\nA | B returns stale data.",
        evidence=[".confirmed-bugs.md"],
    )
    if byom:
        # A supplied legacy bundle can include an old report alongside a fresh initialization.
        (old / "ci-report.md").write_text("Previous CI results.")
        (old / "byom-modification-report.md").write_text("Adopted the supplied model.")
        ci_verdict.from_confirmation(old, "v1")
        ci_verdict.finalize(old, source, "v1")
    result(work, [{"id": "CR-3", "reuse": "The same retry path is still reachable."}])
    assert ci_result.generate(work, source, "v2", old) == "FAIL"
    assert "| High | Low |" in (work / "ci-report.md").read_text()
    assert "**Likelihood** · Low · Two retries." in (work / "confirmed-bugs.md").read_text()
    assert trigger in (work / "confirmed-bugs.md").read_text()
    assert issues.load(work, "CR-3") == issues.load(old, "CR-3")


def test_reuse_carries_prior_likelihood_by_id_but_reconfirmation_does_not(workspace: tuple[Path, Path, Path]) -> None:
    source, old, work = workspace
    result(old, [finding("CR-1", "DROPPED"), dict(finding(), likelihood="Medium", conditions="Needs a retry.")], "v1")
    assert ci_result.generate(old, source, "v1", None) == "FAIL"
    issues.import_history(work, old)
    reuse = {"id": "CR-3", "reuse": "The same retry path is still reachable."}
    result(work, [reuse])
    assert ci_result.generate(work, source, "v2", old) == "FAIL"
    page = (work / "confirmed-bugs.md").read_text()
    assert "Previously reproduced" in page
    assert "| High | Medium |" in page
    assert "**Likelihood** · Medium · Needs a retry." in page
    result(work, [dict(reuse, likelihood="High", conditions="Different trigger.")])
    with pytest.raises(CIError, match="reuse"):
        ci_result.generate(work, source, "v2", old)
    result(work, [finding()])
    assert ci_result.generate(work, source, "v2", old) == "FAIL"
    assert "Likelihood" not in (work / "confirmed-bugs.md").read_text()


def test_no_findings_generates_empty_valid_reports(workspace: tuple[Path, Path, Path]) -> None:
    source, old, work = workspace
    result(work, [])
    assert ci_result.generate(work, source, "v2", old) == "PASS"
    assert (
        findings_fragment_issue((work / ".summary-findings.md").read_text(), (work / ".confirmed-bugs.md").read_text())
        is None
    )


@pytest.mark.parametrize("field", ["id", "title", "status", "source", "cause", "trigger", "consequence", "evidence"])
def test_missing_core_fields_do_not_write_deliverables(workspace: tuple[Path, Path, Path], field: str) -> None:
    source, old, work = workspace
    row = finding()
    del row[field]
    result(work, [row])
    with pytest.raises(CIError):
        ci_result.generate(work, source, "v2", old)
    assert not (work / "ci-report.md").exists()
    assert issues.index(work) == {}


@pytest.mark.parametrize(
    "evidence", [[], ["missing.md"], ["../outside.md"], ["/etc/passwd"], ["ci-report.md"], [ci_result.FILENAME]]
)
def test_missing_or_unsafe_evidence_cannot_be_published(workspace: tuple[Path, Path, Path], evidence: Any) -> None:
    source, old, work = workspace
    row = finding()
    row["evidence"] = evidence
    result(work, [row])
    with pytest.raises(CIError):
        ci_result.generate(work, source, "v2", old)


def test_symlinked_or_empty_evidence_is_rejected(workspace: tuple[Path, Path, Path]) -> None:
    source, old, work = workspace
    result(work, [finding()])
    path = work / "spec/confirmation.md"
    path.write_text("")
    with pytest.raises(CIError, match="evidence"):
        ci_result.generate(work, source, "v2", old)
    path.unlink()
    path.symlink_to(old / "spec/confirmation.md")
    with pytest.raises(CIError, match="evidence"):
        ci_result.generate(work, source, "v2", old)


def test_old_bug_cannot_be_omitted_or_downgraded(workspace: tuple[Path, Path, Path]) -> None:
    source, old, work = workspace
    seed(source, old, work)
    for rows in ([], [finding(status="DROPPED")], [finding(status="NEEDS MORE INFO")]):
        result(work, rows)
        with pytest.raises(CIError, match="prior"):
            ci_result.generate(work, source, "v2", old)


def test_generated_ci_records_can_be_imported_and_reused_by_oneshot(workspace: tuple[Path, Path, Path]) -> None:
    source, old, work = workspace
    result(work, [finding("MC-2")])
    assert ci_result.generate(work, source, "v2", old) == "FAIL"
    later = work.parent / "oneshot"
    later.mkdir()
    ci_init._copy_assets(work, later)
    issues.configure(later, source, "oneshot", work)
    issues.reuse_issue(later, source, "oneshot", "MC-2", "Same implementation and applicable premises.")
    issues.finalize_confirmation(later)
    assert issues.load(later, "MC-2") == issues.load(work, "MC-2")


def test_cli_reports_error_then_accepts_corrected_input(
    workspace: tuple[Path, Path, Path], capsys: pytest.CaptureFixture[str]
) -> None:
    _, _, work = workspace
    args = ["--work", str(work)]
    assert ci_result.main(args) == 1
    assert "resume" in capsys.readouterr().err
    result(work, [finding()])
    assert ci_result.main(args) == 0
    assert "FAIL" in capsys.readouterr().out


def test_legacy_and_initialization_are_not_opted_in(workspace: tuple[Path, Path, Path]) -> None:
    source, _, work = workspace
    assert not ci_result.enabled({})
    for marker in (None, True, 2, "1"):
        with pytest.raises(CIError, match="version"):
            ci_result.enabled({ci_result.VERSION_KEY: marker})
    write_json(source.parent / "ci-input.json", {"version": 1})
    assert ci_result.main(["--work", str(work)]) == 1


@pytest.mark.parametrize("mutation", ["stale", "version", "duplicate", "pending", "malformed"])
def test_invalid_final_documents_are_rejected(workspace: tuple[Path, Path, Path], mutation: str) -> None:
    source, old, work = workspace
    result(work, [finding()])
    path = work / ci_result.FILENAME
    document = json.loads(path.read_text())
    if mutation == "malformed":
        path.write_text("{")
    else:
        if mutation == "stale":
            document["run_id"] = "v1"
        elif mutation == "version":
            document["version"] = True
        elif mutation == "duplicate":
            document["findings"].append(finding())
        else:
            document["findings"][0]["status"] = "PENDING REPAIR"
        write_json(path, document)
    with pytest.raises((CIError, ValueError)):
        ci_result.generate(work, source, "v2", old)
    assert not (work / "ci-verdict.json").exists()


def test_regeneration_cannot_follow_an_output_symlink(workspace: tuple[Path, Path, Path]) -> None:
    source, old, work = workspace
    protected = old / "report.md"
    protected.write_text("Prior report must stay intact.\n")
    (work / "ci-report.md").symlink_to(protected)
    result(work, [])
    assert ci_result.generate(work, source, "v2", old) == "PASS"
    assert protected.read_text() == "Prior report must stay intact.\n"
    assert not (work / "ci-report.md").is_symlink()


def test_repeated_generation_recovers_after_partial_report_write(
    workspace: tuple[Path, Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    source, old, work = workspace
    result(work, [finding()])
    original = ci_result._reports

    def interrupted(document: dict[str, Any], work: Path) -> dict[str, str]:
        raise OSError("fixture interruption after registration")

    monkeypatch.setattr(ci_result, "_reports", interrupted)
    with pytest.raises(OSError):
        ci_result.generate(work, source, "v2", old)
    monkeypatch.setattr(ci_result, "_reports", original)
    assert ci_result.generate(work, source, "v2", old) == "FAIL"
    snapshot = work.parent / "snapshot"
    shutil.copytree(work, snapshot)
    assert ci_result.generate(work, source, "v2", old) == "FAIL"
    for path in snapshot.rglob("*"):
        if path.is_file():
            assert path.read_bytes() == (work / path.relative_to(snapshot)).read_bytes()


@pytest.mark.parametrize(("status", "verdict"), [("ENV_LIMITED", "FAIL"), ("MASKED", "WARNING")])
def test_ci_explains_non_reproduced_impacts_without_promoting_them_to_bugs(
    workspace: tuple[Path, Path, Path], status: str, verdict: str
) -> None:
    source, old, work = workspace
    item = finding("MC-7", status)
    result(work, [finding("CR-2", "FALSE POSITIVE"), item])
    assert ci_result.generate(work, source, "v2", old) == verdict
    ci = (work / "ci-report.md").read_text()
    assert "## Finding 2" in ci
    for field in ("trigger", "consequence", "cause", "title"):
        assert item[field] in ci
    assert "[evidence 1](<spec/confirmation.md>)" in ci
    assert "No bugs were confirmed" in (work / "confirmed-bugs.md").read_text()
    summary = resource_summary.render_summary(resource_summary.TargetState("demo", run_complete=True), work_dir=work)
    for page in [summary, output_index.render_target_index("demo", work)]:
        assert "[Finding 2](ci-report.md#finding-2)" in page


def test_ci_export_preserves_navigation_without_copying_private_evidence(
    workspace: tuple[Path, Path, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)
    source, old, work = workspace
    item = finding("MC-7", "ENV_LIMITED")
    (work / "spec/changelog.md").write_text("Model changes")
    item["evidence"].append("spec/changelog.md")
    (work / "repro").mkdir()
    (work / "repro/test_bugCR-3_run.sh").write_text("test")
    (work / "spec/base.tla").write_text("model")
    (work / "bug-confirmation.log").write_text("log")
    result(work, [item, dict(finding("CR-3"), likelihood="Low", conditions="Needs two simultaneous failures.")])
    assert ci_result.generate(work, source, "v2", old) == "FAIL"
    (work / "summary.md").write_text(
        resource_summary.render_summary(resource_summary.TargetState("T", run_complete=True), work_dir=work)
    )
    (work / "index.md").write_text(output_index.render_target_index("T", work))

    ci = github_ci.GitHubCI(tmp_path / "ci", source, tmp_path / "reports", [])
    run = ci.store.root / "runs/v2"
    shutil.copytree(work, run / "T/.specular-output")
    write_json(run / "ci-input.json", {"target": "T"})
    ci.rows.append({"status": "complete", "verdict": "FAIL", "run_id": "v2", "commit": "cafedecaf"})
    ci.report()
    bundle = tmp_path / "reports/v2"
    for filename in ("index.md", "summary.md"):
        assert "[Finding 1](ci-report.md#finding-1)" in (bundle / filename).read_text()
    for filename in ("summary.md", "confirmed-bugs.md", "ci-report.md"):
        page = (bundle / filename).read_text()
        assert "Reproduced (on runner)" in page
        assert "[Bug 1](" in page
        assert "| High | Low |" in page
    index = (bundle / "index.md").read_text()
    for label in ("run.sh", "base.tla", "Confirmation"):
        assert f"{label} (on runner)" in index
    report = (bundle / "ci-report.md").read_text()
    assert "<code>spec/confirmation.md</code> (on runner)" in report
    assert "[evidence 2](<spec/changelog.md>)" in report
    assert "[evidence 1](<spec/confirmation.md>)" in (work / "ci-report.md").read_text()
    assert not (bundle / "spec/confirmation.md").exists()
    assert not (bundle / ".confirmed-bugs.md").exists()
