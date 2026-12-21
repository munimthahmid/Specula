"""Cross-report invariants, including repair suffixes and non-rated dispositions."""

import pytest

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
