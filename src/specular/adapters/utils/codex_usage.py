"""Write the cumulative usage of a Codex thread."""

from __future__ import annotations

import glob
import json
import math
import os
import sys
from pathlib import Path
from typing import TYPE_CHECKING

from .pricing import estimate

if TYPE_CHECKING:
    from .event_stream import StreamStatus


def counters(event: object) -> dict[str, int]:
    if not isinstance(event, dict) or event.get("type") != "turn.completed":
        return {}
    return _counts(event.get("usage"))


def _counts(raw: object) -> dict[str, int]:
    if not isinstance(raw, dict):
        return {}
    counts: dict[str, int] = {}
    for key in (
        "input_tokens",
        "cached_input_tokens",
        "output_tokens",
        "reasoning_output_tokens",
        "cache_write_input_tokens",
    ):
        if key == "cache_write_input_tokens" and key not in raw:
            continue
        value = raw.get(key)
        if type(value) is not int or not 0 <= value < 2**63:
            return {}
        counts[key] = value
    if (
        counts["cached_input_tokens"] > counts["input_tokens"]
        or counts["reasoning_output_tokens"] > counts["output_tokens"]
    ):
        return {}
    # Native input includes cached reads and output includes reasoning.
    counts["total_tokens"] = counts["input_tokens"] + counts["output_tokens"]
    return counts


def _requests(session: str) -> list[tuple[str, dict[str, int]]]:
    """Read the model and tokens of each request from the thread's session file.

    Return nothing if any of them cannot be read. Older Codex versions do not save them.
    """
    home = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")
    requests = []
    try:
        [path] = (home / "sessions").rglob(f"rollout-*{glob.escape(session)}.jsonl")
        with path.open(encoding="utf-8") as stream:
            for line in stream:
                if '"token_usage_record"' not in line:
                    continue
                record = json.loads(line)
                if record["type"] != "token_usage_record":
                    continue
                name, counts = record["payload"].get("model") or "", _counts(record["payload"]["usage"])
                if not counts or not isinstance(name, str):
                    return []
                requests.append((name, counts))
    except (AttributeError, KeyError, OSError, TypeError, ValueError):
        return []
    return requests


def _account(session: str, model: str, reported: dict[str, int]) -> tuple[dict[str, int], float | None, str | None]:
    """Add up the saved requests, or use the reported total if they do not cover it.

    The reported total leaves out requests that compact the context, and it cannot
    be priced once it passes the size at which a single request costs more.
    """
    requests = _requests(session)
    usage = {key: sum(counts.get(key, 0) for _, counts in requests) for key in reported}
    if not requests or any(usage[key] < reported[key] for key in reported):
        return reported, *estimate(model, reported)
    if not model:
        return usage, None, None
    prices = [estimate(name or model, counts) for name, counts in requests]
    costs = [cost for cost, _ in prices if cost is not None]
    versions = {version for _, version in prices}
    # The price table can be updated between two requests.
    version = versions.pop() if len(versions) == 1 else None
    return usage, math.fsum(costs) if version and len(costs) == len(prices) else None, version


def write_usage(path: Path, status: StreamStatus, model: str) -> None:
    session = status.session_id if status.resume_ok else None
    reported = counters(status.terminal_record) if session else {}
    usage, cost, version = _account(session, model, reported) if session and reported else (reported, None, None)
    if not session:
        print("codex adapter: usage unavailable: exact thread.started ID was not captured", file=sys.stderr)
    elif not usage:
        print(f"codex adapter: usage unavailable for session {session}", file=sys.stderr)
    payload = {
        "agent": "codex",
        "session_id": session,
        "session_file": None,
        "model": model or None,
        "usage": usage,
        "tokens_complete": bool(usage),
        "cost_complete": cost is not None,
        "total_cost_usd": cost,
        "cost_basis": "openai-standard-api" if cost is not None else None,
        "pricing_version": version,
    }
    path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
