"""Frontier confirmation. One agent settles several findings and proves each answer."""

from __future__ import annotations

import json
import re
import shlex
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from specular.prompts import render

GROUP_SIZE = 5
STATUS = {
    "real": "REPRODUCED",
    "harmless today": "MASKED",
    "can't show here": "ENV_LIMITED",
    "false alarm": "FALSE POSITIVE",
    "already reported": "DROPPED",
}
_DEFECTS = ("REPRODUCED", "MASKED", "ENV_LIMITED")
_METHODS = ("Public API", "Controlled timing", "State injection", "Source timing hook")
_SITE = re.compile(r"([^:\n]+):(\d+)(?:-(\d+))?")


@dataclass
class Settled:
    status: str
    report: str
    record: dict[str, Any] | None = None
    files: dict[str, str] = field(default_factory=dict)


def groups(candidates: dict[str, dict[str, Any]]) -> list[list[str]]:
    """Split findings into even groups of nearby code, so that one agent reads each part once."""

    def place(fid: str) -> tuple[str, int, str]:
        site = str((candidates[fid].get("affected_code") or [""])[0])
        match = _SITE.fullmatch(site)
        return (match[1], int(match[2]), fid) if match else (site, 0, fid)

    ids = sorted(candidates, key=place)
    count = -(-len(ids) // GROUP_SIZE)
    return [ids[len(ids) * i // count : len(ids) * (i + 1) // count] for i in range(count)]


def write_group(folder: Path, repo: Path) -> None:
    """Give the agent one command that runs its scripts against the checkout."""
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "replay.sh").write_text(
        "#!/bin/sh\n"
        "# Run the named scripts and keep the output beside each one.\n"
        'cd "$(dirname "$0")" || exit\n'
        f"export SPECULAR_TARGET_REPO_DIR={shlex.quote(str(repo))}\n"
        "for id; do\n"
        '  timeout -k 5 600 bash "$id.sh" </dev/null >"$id.log" 2>&1\n'
        '  printf \'\\n[exit %s]\\n\' "$?" >>"$id.log"\n'
        '  echo "== $id"; head -c 3000 "$id.log"\n'
        "done\n"
    )


def describe(candidate: dict[str, Any]) -> str:
    keys = ("title", "summary", "invariant", "counterexample", "affected_code")
    claim = {k: candidate[k] for k in keys if candidate.get(k)}
    return f"## {candidate['id']}\n\n{json.dumps(claim, ensure_ascii=False)}\n"


def read_reply(text: str) -> dict[str, dict[str, Any]]:
    start, end = text.find("{"), text.rfind("}")
    return {str(entry["id"]): entry for entry in json.loads(text[start : end + 1])["bugs"]}


def _file(root: Path, name: str) -> Path:
    root = root.resolve()
    path = root / name
    if Path(name).is_absolute() or ".." in path.parts or path.resolve() != path or not path.is_file():
        raise ValueError(f"expected a regular file under {root}: {name}")
    return path


def _dependencies(repo: Path, sites: list[str]) -> list[dict[str, str]]:
    selectors: list[dict[str, str]] = []
    for site in sites:
        match = _SITE.fullmatch(site)
        if not match:
            raise ValueError(f"expected file:line or file:start-end in sites, got {site}")
        lines = _file(repo, match[1]).read_text().splitlines()
        first, last = int(match[2]), int(match[3] or match[2])
        if not 1 <= first <= last <= len(lines):
            raise ValueError(f"no such lines: {site}")
        dep = {"root": "source", "path": match[1]}
        start, end = lines[first - 1], lines[last - 1]
        # Prefer conservative file invalidation to an ambiguous literal selector.
        if start.strip() and end.strip() and lines.count(start) == lines.count(end) == 1:
            dep.update(start=start, end=end)
        if dep not in selectors:
            selectors.append(dep)
    return selectors


def _texts(entry: dict[str, Any], *names: str) -> dict[str, str]:
    if missing := [k for k in names if not isinstance(entry.get(k), str) or not entry[k].strip()]:
        raise ValueError(f"missing {', '.join(missing)}")
    return {k: entry[k].strip() for k in names}


def _reproduction(fid: str, entry: dict[str, Any], folder: Path, repo: Path, test: str, log: str) -> str:
    """Check the claimed result against the log of the last run and describe how to repeat it."""
    text = _texts(entry, "method", "trials", "wrong", "normal")
    if text["method"] not in _METHODS:
        raise ValueError(f"method must be one of {', '.join(_METHODS)}")
    trials = re.match(r"[1-9]\d*/[1-9]\d*(?!\d)", text["trials"])  # agents like to add a remark
    if not trials:
        raise ValueError("trials must be triggers over runs, such as 3/5")
    output, _, status = _file(folder, f"{fid}.log").read_text(errors="replace").rpartition("\n[exit ")
    if status.strip() != "0]":
        raise ValueError("the last replay did not show the bug")
    wrong, normal = text["wrong"], text["normal"]
    if not any(a in output and b in output.partition(a)[2] for a, b in ((wrong, normal), (normal, wrong))):
        raise ValueError("wrong and normal must be separate verbatim quotes from the log of the last replay")
    return (
        f"## Reproduction\n\n| Method | Reproduced |\n|---|---|\n| {text['method']} | {trials[0]} |\n\n"
        f"[Test]({test}) · [Output]({log})\n\n"
        f"~~~sh\nSPECULAR_TARGET_REPO_DIR={shlex.quote(str(repo))} bash {test}\n~~~\n\n"
        f"Observed output\n\n~~~text\n{wrong}\n~~~\n\nNormal case\n\n~~~text\n{normal}\n~~~"
    )


def settle(candidate: dict[str, Any], entry: dict[str, Any], folder: Path, repo: Path) -> Settled:
    """Turn one answer into a report, an issue record and evidence files. Raise ValueError if it can't be used."""
    fid = candidate["id"]
    answer = str(entry.get("answer", "")).strip("` ").lower().replace("’", "'")
    if answer not in STATUS:
        raise ValueError(f"answer must be one of {', '.join(STATUS)}")
    status = STATUS[answer]
    text = _texts(entry, "title", "proof", "novelty", "search")
    if len(text["title"]) > 160 or "\n" in text["title"]:
        raise ValueError("title must be one line of at most 160 characters")
    if not re.match(r"NEW\b|PARTIALLY KNOWN \(cite: |KNOWN \(cite: ", text["novelty"]):
        raise ValueError("novelty must be NEW, PARTIALLY KNOWN (cite: ...) or KNOWN (cite: ...)")
    model = candidate.get("source") == "model-checking"
    if model and status == "DROPPED":
        raise ValueError("a defect that the model shows keeps its own answer, name the report under novelty")
    if not model and (status == "DROPPED") != text["novelty"].startswith("KNOWN "):
        raise ValueError("the answer is `already reported` exactly when novelty is KNOWN")
    sites = entry.get("sites") if status in _DEFECTS else candidate.get("affected_code") or ["not given"]
    if not isinstance(sites, list) or not sites or not all(isinstance(site, str) for site in sites):
        raise ValueError("missing sites")
    header = (
        f"- **Title**: {text['title']}\n- **Source**: {'MC' if model else 'Code Review'}\n"
        f"- **Novelty**: {' '.join(text['novelty'].split())}\n"
        f"- **Status**: {status}\n- **Location**: {', '.join(sites)}"
    )
    test, log = f"repro/test_bug{fid}_settled.sh", f"repro/test_bug{fid}_run.log"
    files = {
        name: path.read_text(errors="replace")
        for name, path in ((test, folder / f"{fid}.sh"), (log, folder / f"{fid}.log"))
        if path.is_file() and not path.is_symlink()
    }
    if status == "FALSE POSITIVE":
        header += f"\n- **Reason**: {' '.join(_texts(entry, 'reason')['reason'].split())}"
    if status not in _DEFECTS:
        report = f"{header}\n\n## Decision\n\n{text['proof']}\n\n## Supporting evidence\n\n- Prior report search — {text['search']}\n"
        return Settled(status, report, files=files)
    text |= _texts(entry, "impact", "trigger", "cause", "expected", "fix")
    dependencies = _dependencies(repo, sites)
    if status == "REPRODUCED":
        if not files.get(test, "").strip():
            raise ValueError(f"missing {fid}.sh")
        reproduction = _reproduction(fid, entry, folder, repo, test, log)
    else:
        reproduction = f"## Why it is not shown as a live bug\n\n{text['proof']}"
    report = render(
        "confirmation/settled-defect",
        header=header,
        reproduction=reproduction,
        sites=", ".join(sites),
        **{k: text[k] for k in ("impact", "trigger", "cause", "expected", "fix", "proof", "search")},
    )
    record = {
        "id": fid,
        "title": text["title"],
        "status": status,
        "source": "model-checking" if model else "code-review",
        "trigger": text["trigger"],
        "cause": text["cause"],
        "consequence": text["impact"],
        "sites": sites,
        "actions": [],
        "invariants": [candidate["invariant"]] if candidate.get("invariant") else [],
        "premises": [text["proof"]],
        "dependencies": dependencies,
        "evidence": [f"confirmation/{fid}/investigation.md", *(name for name in files if files[name].strip())],
    }
    return Settled(status, report, record, files)
