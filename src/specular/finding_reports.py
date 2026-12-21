"""Shared structure of the final confirmation and severity reports."""

from __future__ import annotations

import re
from collections import Counter
from pathlib import Path
from typing import NamedTuple

SEVERITIES = ("Critical", "High", "Medium", "Low")
_FINDING_ID_RE = re.compile(r"^[A-Za-z0-9._-]+$")
IMPACT_STATUSES = frozenset({"REPRODUCED", "MASKED", "ENV_LIMITED"})
_REPORT_STATUSES = (
    "PENDING REPAIR",
    "FALSE POSITIVE",
    "NEEDS MORE INFO",
    "ENV_LIMITED",
    "REPRODUCED",
    "INCOMPLETE",
    "DEFERRED",
    "DROPPED",
    "FIXED",
    "MASKED",
)


class ConfirmationEntry(NamedTuple):
    number: str
    rendered_status: str
    status: str


def confirmation_entries(content: str) -> dict[str, ConfirmationEntry] | None:
    # Only the disposition table counts; a table quoted inside Entry evidence does not.
    first_detail = re.search(r"(?m)^##\s+(?:Bug|Entry)\s+\d+\s*:", content)
    lines = content[: first_detail.start() if first_detail else len(content)].splitlines()
    headers = [
        index
        for index, line in enumerate(lines)
        if line.strip() == "| Entry | Finding | Status | Counts as final bug? |"
    ]
    if len(headers) != 1 or headers[0] + 1 >= len(lines):
        return None
    separator = [cell.strip() for cell in lines[headers[0] + 1].strip().strip("|").split("|")]
    if len(separator) != 4 or any(re.fullmatch(r":?-{3,}:?", cell) is None for cell in separator):
        return None
    entries: dict[str, ConfirmationEntry] = {}
    numbers: set[str] = set()
    for line in lines[headers[0] + 2 :]:
        if not line.strip():
            break
        if not line.lstrip().startswith("|"):
            return None
        cells = [cell.strip() for cell in line.strip().strip("|").split("|")]
        if len(cells) != 4 or not re.fullmatch(r"[1-9][0-9]*", cells[0]) or cells[0] in numbers:
            return None
        finding_id = cells[1]
        if _FINDING_ID_RE.fullmatch(finding_id) is None or finding_id in {".", ".."} or finding_id in entries:
            return None
        numbers.add(cells[0])
        status = next(
            (
                candidate
                for candidate in _REPORT_STATUSES
                if cells[2] == candidate or cells[2].startswith(f"{candidate} (")
            ),
            None,
        )
        if status is None:
            return None
        entries[finding_id] = ConfirmationEntry(cells[0], cells[2], status)
    return entries


def severity_report_issue(report: str, confirmed: str) -> str | None:
    """Check the Phase 4b table and counts against Phase 4a, without re-rating any finding."""
    expected = confirmation_entries(confirmed)
    if expected is None:
        return "cannot parse the disposition table in confirmed-bugs.md"
    lines = [line.strip() for line in report.splitlines()]
    summary, table = "## Summary", "## Per-entry classification"
    if lines.count(summary) != 1 or lines.count(table) != 1 or lines.index(summary) >= lines.index(table):
        return "has an invalid structure"
    start = lines.index(table)
    rows = [line for line in lines[start + 1 :] if line]
    if len(rows) < 2 or any(not row.startswith("|") or not row.endswith("|") for row in rows):
        return "requires a per-entry table"
    cells = [[part.strip() for part in re.split(r"(?<!\\)\|", row[1:-1])] for row in rows]
    if cells[0] != ["Entry", "Finding", "Status", "Severity", "Reasoning"] or any(len(row) != 5 for row in cells):
        return "requires five columns: Entry, Finding, Status, Severity, Reasoning"
    if not all(re.fullmatch(r":?-{3,}:?", part) for part in cells[1]):
        return "has an invalid table separator"

    counts: Counter[str] = Counter()
    seen: set[str] = set()
    for number, fid, rendered, rating, reason in cells[2:]:
        entry = expected.get(fid)
        if entry is None or fid in seen:
            return f"unknown or duplicate finding {fid!r}"
        seen.add(fid)
        if (number, rendered) != (entry.number, entry.rendered_status):
            return f"{fid}: Entry or Status differs from confirmed-bugs.md"
        if not reason:
            return f"{fid}: missing Reasoning"
        if entry.status in IMPACT_STATUSES:
            if rating not in SEVERITIES:
                return f"{fid}: expected Critical, High, Medium or Low"
            counts[rating] += 1
            counts["Reproduced bugs" if entry.status == "REPRODUCED" else "Severity-bearing findings"] += 1
        elif rating != "—":
            return f"{fid}: expected — for {entry.status}"
        else:
            counts["No-severity dispositions"] += 1
    if missing := expected.keys() - seen:
        return f"missing classification for {', '.join(sorted(missing))}"

    counts["Total entries"] = len(expected)
    fields = ("Total entries", "Reproduced bugs", "Severity-bearing findings", *SEVERITIES, "No-severity dispositions")
    summary_lines = [line for line in lines[lines.index(summary) + 1 : start] if line]
    for key in fields:
        values = [line.partition(":")[2].strip() for line in summary_lines if line.startswith(f"- {key}:")]
        if values != [str(counts[key])]:
            return f"expected one summary line '- {key}: {counts[key]}'"
    if len(summary_lines) != len(fields):
        return "unexpected lines in the severity summary"
    return None


_SEVERITY_FIELD = re.compile(r"^\s*(?:[-*+]\s+)?(?:\*\*)?severity(?:\*\*)?\s*:", re.I)
_RATING = re.compile(r"\bseverity(?:\*\*)?\s*:\s*[*` ]*(?:critical|high|medium|low)\b", re.I)


def contains_rating(text: str) -> bool:
    """Identify explicit severity labels without treating ordinary words like 'high' as ratings."""
    return _RATING.search(text) is not None


def without_severity_fields(text: str) -> str:
    """Drop confirmation metadata from all rounds, preserving fenced reproduction logs."""
    lines: list[str] = []
    fence = ""
    for line in text.splitlines(keepends=True):
        if fence:
            stripped = line.strip()
            if stripped.startswith(fence) and not stripped.strip(fence[0]):
                fence = ""
        elif match := re.match(r"^\s*(`{3,}|~{3,})", line):
            fence = match[1]
        elif _SEVERITY_FIELD.match(line) and (contains_rating(line) or "**" in line or "—" in line):
            continue
        lines.append(line)
    return "".join(lines)


def clear_classification(work: Path) -> None:
    """Invalidate both results derived from a previous confirmation."""
    if work.is_symlink():
        raise OSError(f"refusing to clear classification through a symlink: {work}")
    for filename in ("bug-severity.md", ".summary-findings.md"):
        (work / filename).unlink(missing_ok=True)
