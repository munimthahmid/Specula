"""The Modeling Brief handoff: ``modeling-brief.md`` and its companion documents.

Code analysis may split a large brief into companion documents named
``modeling-brief-<topic>.md`` beside the brief. Later readers take the whole set.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

BRIEF = "modeling-brief.md"
COMPANIONS = "modeling-brief-*.md"
LEDGER = "defect-ledger.json"


def companions(work: Path) -> list[Path]:
    """The brief's companion documents in name order."""
    return [path for path in sorted(work.glob(COMPANIONS)) if path.is_file()]


def documents(work: Path) -> list[Path]:
    """The brief, when present, followed by its companion documents."""
    brief = work / BRIEF
    return [brief, *companions(work)] if brief.is_file() else companions(work)


def ledger(work: Path) -> Path:
    """The brief's defect ledger in JSON (one entry per suspected defect)."""
    return work / LEDGER


def outputs(work: Path) -> list[Path]:
    """Files written by code analysis, including any parts of a split brief."""
    return [work / BRIEF, *companions(work), ledger(work), work / "analysis-report.md"]


def link_ledger(work: Path) -> None:
    """Keep a brief that relies on the ledger distinguishable from old brief-only analyses."""
    path = work / BRIEF
    if path.is_file() and not path.is_symlink():
        text = path.read_text()
        if text.strip() and LEDGER not in text:
            with path.open("a") as out:
                out.write(f"\n\n[Defect ledger]({LEDGER})\n")


def listing(work: Path) -> str:
    """Backquoted paths of the brief and its companions; the brief path alone when none exists."""
    return ", ".join(f"`{path}`" for path in documents(work) or [work / BRIEF])


def inputs(work: Path) -> str:
    """A brief can refer to defects by ID without duplicating the ledger."""
    if not ledger(work).is_file():
        return str(work / BRIEF)
    return f"{listing(work)}, `{ledger(work)}`"


def _headings(text: str) -> set[str]:
    return {f"Scenario {number}" for number in re.findall(r"(?im)^#{2,4}\s+Scenario\s+(\d+)\s*:", text)}


def _text(work: Path) -> str:
    return "\n".join(path.read_text(errors="replace") for path in documents(work))


def scenarios(work: Path) -> set[str]:
    """Scenario headings recognized by confirmation, including companion documents."""
    return _headings(_text(work))


def ledger_rows(work: Path) -> list[Any]:
    doc = json.loads(ledger(work).read_text())
    rows = doc.get("defects") if isinstance(doc, dict) else None
    if not isinstance(rows, list):
        raise ValueError("expected a defects list, empty if there are no suspicions")
    return rows


def validate_ledger(work: Path, *, allow_legacy: bool = False) -> None:
    """Frontier keeps each claim only in the ledger. Check it before handing off."""
    seen: set[str] = set()
    text = _text(work)
    # A reused brief may predate the ledger. Never ignore a broken link to it.
    if allow_legacy and not ledger(work).exists() and LEDGER not in text:
        return
    questions = _headings(text)
    for pos, row in enumerate(ledger_rows(work), 1):
        rid = row.get("id") if isinstance(row, dict) else None
        if not isinstance(rid, str) or not re.fullmatch(r"D-[0-9]+", rid) or rid in seen:
            raise ValueError(f"row {pos} needs a unique D-n id, got {rid!r}")
        seen.add(rid)
        sites = row.get("location")
        if not isinstance(sites, list) or not sites or not all(isinstance(s, str) and s.strip() for s in sites):
            raise ValueError(f"{rid} needs source locations")
        for key in ("trigger", "wrong_behavior", "evidence"):
            if not isinstance(row.get(key), str) or not row[key].strip():
                raise ValueError(f"{rid} needs {key}")
        if row.get("verification") not in ("CR", "MC"):
            raise ValueError(f"{rid} needs verification CR or MC")
        if row["verification"] == "MC":
            ref = str(row.get("scenario"))
            if (f"Scenario {ref}" if ref.isdigit() else ref) not in questions:
                raise ValueError(f"{rid} needs a matching Scenario heading in the modeling brief")
    # A previous confirmation (CR-D-1) is not a reference to this run's D-1.
    missing = set(re.findall(r"(?<![\w-])D-[0-9]+\b", text)) - seen
    if missing:
        raise ValueError(f"missing defects cited in the modeling brief: {', '.join(sorted(missing))}")
