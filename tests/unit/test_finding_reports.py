"""Cross-report invariants, including repair suffixes and non-rated dispositions."""

from pathlib import Path

import pytest

from specular import output_index, resource_summary, summary_view
from specular.finding_reports import severity_report_issue, without_severity_fields

CONFIRMED = """| Entry | Finding | Status | Counts as final bug? |
|---|---|---|---|
| 1 | CR-4 | REPRODUCED | yes |
| 2 | MC-1 | MASKED | no |
| 3 | MC-2 | ENV_LIMITED | no |
| 4 | MC-3 | DEFERRED (repair loop exhausted; RR-007 in deferred/) | no |

## Entry 1: A late operation changes an evaluation
- **Finding ID**: CR-4
- **Status**: REPRODUCED

## Entry 2: Guarded
## Entry 3: Needs a real cluster
## Entry 4: Repair deferred
"""

REPORT = r"""# Severity Classification — example

## Summary

- Total entries: 4
- Reproduced bugs: 1
- Severity-bearing findings: 2
- Critical: 1
- High: 1
- Medium: 0
- Low: 1
- No-severity dispositions: 1

## Per-entry classification

| Entry | Finding | Status | Severity | Reasoning |
|---|---|---|---|---|
| 1 | CR-4 | REPRODUCED | High | A late operation changes the result of one evaluation. |
| 2 | MC-1 | MASKED | Low | The guard `a \| b` masks a rounding error. |
| 3 | MC-2 | ENV_LIMITED | Critical | A cluster restart loses committed writes. |
| 4 | MC-3 | DEFERRED (repair loop exhausted; RR-007 in deferred/) | — | Deferred. |
"""


def test_matches_by_id_and_preserves_full_status() -> None:
    assert severity_report_issue(REPORT, CONFIRMED) is None
    assert severity_report_issue(REPORT.replace("RR-007", "RR-002"), CONFIRMED) is not None
    assert severity_report_issue(REPORT, CONFIRMED.replace("MC-1", "CR-4")) is not None


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("| 1 | CR-4", "| 3 | CR-4"),
        ("| 2 | MC-1", "| 2 | CR-4"),
        ("| 2 | MC-1", "| 2 | unknown"),
        ("MASKED", "REPRODUCED"),
        ("| High |", "| Severe |"),
        ("| Critical |", "| — |"),
        ("| Low |", "| — |"),
        ("| — |", "| Critical |"),
        ("Deferred.", ""),
        ("- High: 1", "- High: 2"),
        ("- Medium: 0", "- Medium: 1"),
        ("- High: 1", "- High: 1\n- High: 1"),
        ("- Reproduced bugs: 1", ""),
        ("- Total entries: 4", "- Total entries: 3"),
        ("- Severity-bearing findings: 2", "- Severity-bearing findings: 3"),
        ("- No-severity dispositions: 1", "- No-severity dispositions: 0"),
    ],
)
def test_rejects_bad_rows_and_totals(old: str, new: str) -> None:
    assert severity_report_issue(REPORT.replace(old, new), CONFIRMED) is not None


def test_rejects_missing_and_extra_rows() -> None:
    missing = REPORT[: REPORT.index("| 4 | MC-3")]
    assert "MC-3" in (severity_report_issue(missing, CONFIRMED) or "")
    assert severity_report_issue(REPORT + "| 5 | MC-4 | MASKED | High | Extra. |\n", CONFIRMED) is not None


def test_preserves_quoted_evidence_and_incidental_words() -> None:
    evidence = (
        "The severity field is part of the output.\n```text\n- **Severity**: High\n```\n~~~\nSeverity: Low\n~~~\n"
    )
    body = "- **Severity**: High\n" + evidence + "## Repair round 1 evidence\n* **Severity:** Medium\n"
    assert without_severity_fields(body) == evidence + "## Repair round 1 evidence\n"


def test_severity_links_round_trip_and_bind_the_exact_current_finding(tmp_path: Path) -> None:
    # Older archives linked the machine ID in the classification table.
    rendered = REPORT.replace(
        "| CR-4 |", "| [CR-4](confirmed-bugs.md#entry-1-a-late-operation-changes-an-evaluation) |"
    )
    assert "| 1 | [CR-4](confirmed-bugs.md#entry-1-a-late-operation-changes-an-evaluation) |" in rendered
    assert severity_report_issue(rendered, CONFIRMED) is None
    assert severity_report_issue(rendered.replace("entry-1-", "entry-2-"), CONFIRMED)
    assert severity_report_issue(rendered.replace("[CR-4]", "[MC-1]"), CONFIRMED)
    assert severity_report_issue(rendered.replace("confirmed-bugs.md#", "wrong.md#"), CONFIRMED)
    assert severity_report_issue(rendered.replace("RR-007", "RR-002"), CONFIRMED)
    assert severity_report_issue(rendered.replace("- Low: 1", "- Low: 2"), CONFIRMED)
    (tmp_path / "confirmed-bugs.md").write_text(CONFIRMED)
    (tmp_path / "bug-severity.md").write_text(rendered)
    view = summary_view.load(tmp_path, Path.read_text, None)
    assert view
    assert [f.severity for f in view.findings] == ["High", "Low", "Critical", None]


def test_novelty_groups_order_and_independent_impact_counts() -> None:
    def bug(number: int, severity: str, prior: summary_view.Prior | None) -> summary_view.Finding:
        return summary_view.Finding(
            number, f"MC-{number}", "REPRODUCED", "finding", prior=prior, severity=severity, label=f"Bug {number}"
        )

    findings = (
        bug(1, "Critical", summary_view.Prior("KNOWN", fixed=True)),
        bug(2, "Low", summary_view.Prior("NEW")),
        bug(3, "High", summary_view.Prior("PARTIALLY KNOWN", "https://example.com")),
        bug(4, "Critical", summary_view.Prior("NEW")),
        bug(5, "High", None),
        bug(6, "Medium", summary_view.Prior("KNOWN", fixed=False)),
        summary_view.Finding(7, "MC-7", "ENV_LIMITED", "One machine only", severity="Critical"),
        summary_view.Finding(8, "MC-8", "MASKED", "Retry", severity="High"),
    )
    view = summary_view.FindingsView(findings, None, ())
    text = "\n".join(summary_view.render(view))
    assert summary_view.headline(view) == "6 confirmed bugs"
    assert "2 newly identified · 1 partially known · 1 reported upstream but unfixed" in text
    assert "2 Critical · 2 High · 1 Medium · 1 Low" in text
    assert [line.split("]")[0] for line in text.splitlines() if line.startswith("| [")] == [
        *(f"| [Bug {i}" for i in [4, 2, 3, 6, 5, 1]),
        "| [Finding 7",
        "| [Finding 8",
    ]
    assert "## Other findings" in text
    assert "## Other results" not in text


@pytest.mark.parametrize(
    ("trials", "expected"),
    [
        ("| Controlled timing | 2/25 |\n| Public API | 1/55 |", "Public API"),
        (
            "| Public API | 0/50 |\n| Controlled timing | 6/8 |\n| Controlled timing | 5/8 |",
            "Controlled timing",
        ),
        ("| Public API | 0/10 |\n| Public API | 1/12 |", "Public API"),
        ("| Public API | 5/4 |\n| Controlled timing | 1/0 |\n| State injection | Yes |", "State injection"),
        ("| Source timing hook | 3/3 |", "Source timing hook"),
        ("| Public API | 0/55 |\n| Control | 5/5 |", None),
    ],
)
def test_uses_only_recorded_successful_methods(trials: str, expected: str | None) -> None:
    body = f"### Reproduction\n\n| Method | Reproduced |\n|---|---|\n{trials}\n\n"
    body += "### Supporting evidence\n\n| Method | Reproduced |\n|---|---|\n| Public API | 10/10 |\n"
    assert summary_view._reproduction(body) == expected


def test_public_reports_keep_one_number_per_confirmed_bug_and_hide_internal_records(tmp_path: Path) -> None:
    confirmed = """# Confirmation Report
- Dispositions: 4 total

| Entry | Finding | Status | Counts as final bug? |
|---|---|---|---|
| 1 | MC-9 | MASKED | no |
| 2 | CR-5 | REPRODUCED | yes |
| 3 | CR-7 | FALSE POSITIVE | no |
| 4 | MC-4 | REPRODUCED | yes |

## Entry 1: Suppressed effect

## Entry 2: CR-5 — A delayed response changes the result
- **Finding ID**: CR-5
- **Source**: Code Review
- **Status**: REPRODUCED
- **Novelty**: NEW
- **Location**: worker.go:7

### Impact
Users observe stale results.

### Reproduction
| Method | Reproduced |
|---|---|
| Public API | 3/7 |

```sh
run --case delayed
```

### Supporting evidence
Internal checklist and search history.

## Entry 3: Unrelated observation

## Entry 4: A restart loses a write
- **Source**: MC
- **Novelty**: KNOWN (cite: https://example.com/issues/2; fix-status: fixed)

### Reproduction
| Method | Reproduced |
|---|---|
| Controlled timing | 2/5 |
"""
    severity = """# Severity Classification
## Summary
- Total entries: 4
- Reproduced bugs: 2
- Severity-bearing findings: 1
- Critical: 1
- High: 1
- Medium: 1
- Low: 0
- No-severity dispositions: 1

## Per-entry classification
| Entry | Finding | Status | Severity | Reasoning |
|---|---|---|---|---|
| 4 | MC-4 | REPRODUCED | Critical | Acknowledged data is lost. Also see CR-5. |
| 1 | MC-9 | MASKED | Medium | Suppressed effect. |
| 2 | CR-5 | REPRODUCED | High | A request returns stale data. |
| 3 | CR-7 | FALSE POSITIVE | — | Unrelated observation. |
"""
    fragment = """A delayed reply changes the result.

## Findings
- **MC-9 — Suppressed effect** — Status: MASKED.
- **MC-4 — Writes lost on restart** — Status: REPRODUCED.
- **CR-5 — A delayed response causes stale data** — Status: REPRODUCED.

## Validation limits
None.
"""
    assert severity_report_issue(severity, confirmed) is None
    resource_summary.publish_confirmation(tmp_path, "demo", confirmed)
    before = (tmp_path / "confirmed-bugs.md").read_text()
    assert "| Bug | What happens | Reproduction |" in before
    assert "Severity" not in before and "Why it matters" not in before
    (tmp_path / "bug-severity.md").write_text("obsolete")
    resource_summary.publish_classified_report(tmp_path, "demo", confirmed, severity, fragment)
    (tmp_path / ".summary-findings.md").write_text(fragment)
    report = (tmp_path / "confirmed-bugs.md").read_text()
    assert not (tmp_path / "bug-severity.md").exists()
    assert (tmp_path / ".confirmed-bugs.md").read_text() == confirmed
    assert (tmp_path / ".bug-severity.md").read_text() == severity
    assert (
        "Specular confirmed 2 bugs (1 Critical, 1 High) in this revision, including 1 already fixed upstream." in report
    )
    overview, details = report.split("## Bug 1:", 1)
    assert "| Bug | What happens | Reproduction | Severity | Why it matters |" in overview
    assert "[Bug 1](#bug-1-a-delayed-response-changes-the-result)" in overview
    assert "| A delayed response causes stale data | Public API | High | A request returns stale data. |" in overview
    assert "| Writes lost on restart | Controlled timing | Critical | Acknowledged data is lost." in overview
    assert "3/7" in details and "2/5" in details
    assert "## Bug 1: A delayed response changes the result" in report
    assert "## Bug 2: A restart loses a write" in report
    assert "run --case delayed" in report and "worker.go:7" in report
    assert "Acknowledged data is lost. Also see Bug 1." in report
    summary = resource_summary.render_summary(
        resource_summary.TargetState("demo", run_complete=True), work_dir=tmp_path
    )
    index = output_index.render_target_index("demo", tmp_path)
    for hidden in (
        "Source",
        "MC-",
        "CR-",
        "Dispositions",
        "checklist",
        "Code Review",
        "REPRODUCED",
        "FALSE POSITIVE",
        "Suppressed effect",
        "Unrelated observation",
        "MASKED",
        "Entry",
        "Bug 3",
    ):
        assert hidden not in report
    for page in (overview, summary):
        assert "3/7" not in page and "2/5" not in page
        assert "| Test |" not in page
    for page in (summary, index):
        assert "bug-severity.md" not in page
        assert "[Bug 1](confirmed-bugs.md#bug-1-a-delayed-response-changes-the-result)" in page
        assert "[Bug 2](confirmed-bugs.md#bug-2-a-restart-loses-a-write)" in page
    assert "candidate findings reviewed" not in summary
    assert "Suppressed effect" in summary
    assert "1 Critical · 1 High" in summary
    assert "1 Medium" not in summary
    (tmp_path / "summary.md").write_text(summary)
    resource_summary.publish_confirmation(tmp_path, "demo", confirmed)
    assert (tmp_path / "confirmed-bugs.md").read_text() == report
    assert (tmp_path / "summary.md").read_text() == summary
    resource_summary.publish_confirmation(tmp_path, "demo", confirmed.replace("3/7", "4/7"))
    for name in (".bug-severity.md", "bug-severity.md", ".summary-findings.md", "summary.md"):
        assert not (tmp_path / name).exists()


def test_no_confirmed_bugs_publish_no_empty_table_or_internal_counts(tmp_path: Path) -> None:
    record = CONFIRMED.replace("REPRODUCED", "INCOMPLETE").replace("| yes |", "| no |")
    resource_summary.publish_confirmation(tmp_path, "demo", record)
    view = summary_view.load(tmp_path, Path.read_text, None)
    assert view
    public = (tmp_path / "confirmed-bugs.md").read_text()
    assert "Confirmation is incomplete" in public
    assert " | " not in public and "MC-1" not in public and "0" not in public
    assert len(view.findings) == 4


def test_method_links_runner_without_showing_counts_or_changing_evidence(tmp_path: Path) -> None:
    record = CONFIRMED.replace(
        "## Entry 2:",
        """### Reproduction
| Method | Reproduced |
|---|---|
| Public API | 0/21 |
| Controlled timing | 2/5 |

## Entry 2:""",
    )
    tests = tmp_path / "repro"
    tests.mkdir()
    (tests / "test_bugCR-4_run.sh").write_text("run")
    (tests / "test_bugCR-4_a.go").write_text("test")
    (tests / "test_bugCR-4_run.log").write_text("log")
    fragment = """A request fails.

## Findings
- **CR-4 — A delayed response changes an evaluation** — Status: `REPRODUCED`. Caveat: 2/5 with delayed messages.
- **MC-1 — Masked** — Status: `MASKED`.
- **MC-2 — Limited** — Status: `ENV_LIMITED`.

## Validation limits
None.
"""
    assert resource_summary.findings_fragment_issue(fragment, record) is None
    resource_summary.publish_confirmation(tmp_path, "demo", record)
    resource_summary.publish_classified_report(tmp_path, "demo", record, REPORT, fragment)
    view = summary_view.load(tmp_path, Path.read_text, fragment)
    assert view
    overview, details = (tmp_path / "confirmed-bugs.md").read_text().split("## Bug 1:", 1)
    for page in (overview, "\n".join(summary_view.render(view))):
        assert "[Controlled timing](<repro/test_bugCR-4_run.sh>)" in page
        assert "0/21" not in page and "2/5" not in page and "| Test |" not in page
    assert "| Public API | 0/21 |" in details
    assert "| Controlled timing | 2/5 |" in details
    assert "delayed messages" in details
    assert not (tmp_path / "bug-severity.md").exists()


def test_verified_table_wins_over_quoted_earlier_assessment(tmp_path: Path) -> None:
    old = """```markdown
| Entry | Finding | Status | Severity | Reasoning |
|---|---|---|---|---|
| 1 | CR-4 | MASKED | Critical | Obsolete grade. |
```
"""
    report = old + REPORT
    assert severity_report_issue(report, CONFIRMED) is None
    resource_summary.publish_confirmation(tmp_path, "demo", CONFIRMED)
    resource_summary.publish_classified_report(tmp_path, "demo", CONFIRMED, report, None)
    public = (tmp_path / "confirmed-bugs.md").read_text()
    assert "| High |" in public and "Obsolete grade" not in public
    view = summary_view.load(tmp_path, Path.read_text, None)
    assert view and view.bugs[0].severity == "High"


def test_legacy_run_citation_does_not_imply_an_upstream_issue() -> None:
    prior = summary_view.prior_report("- **Novelty**: KNOWN (cite: run/previous/MC-1; fix-status: unfixed)")
    assert summary_view.novelty(prior) == "UNKNOWN"


def test_script_ownership_and_rendered_heading(tmp_path: Path) -> None:
    record = CONFIRMED.replace("MC-1", "CR-4_followup").replace(
        "A late operation changes an evaluation", "Timeout if ttl < 10"
    )
    repro = tmp_path / "repro"
    repro.mkdir()
    (repro / "test_bugCR-4_followup_old.sh").write_text("different finding")
    (repro / "test_bugCR-4_run.sh").write_text("current")
    resource_summary.publish_confirmation(tmp_path, "demo", record)
    public = (tmp_path / "confirmed-bugs.md").read_text()
    assert "[Bug 1](#bug-1-timeout-if-ttl--10)" in public
    assert "[Reproduced](<repro/test_bugCR-4_run.sh>)" in public
    assert "followup_old" not in public
    index = output_index.render_target_index("demo", tmp_path)
    assert index.count("test_bugCR-4_followup_old.sh") == 1
