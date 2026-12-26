"""Offline checks for native Codex counters and the two pricing update paths."""

from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path
from typing import Any
from unittest.mock import Mock, patch

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

from scripts import update_pricing
from scripts.update_pricing import check_change, generate
from specular.adapters.utils import pricing
from specular.adapters.utils.codex_usage import counters, write_usage

PAGE = """For requests with up to 272,000 input tokens, including cached input.
Prices per 1M tokens.
### Standard pricing data

| Model | Short context input | Short context output | Short context cached input | Short context 30m write | Short context 12h write | Long context input | Long context output | Long context cached input | Long context 30m write | Long context 12h write |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| gpt-example (<272K context length) | $2 | $5 | $0.20 | - | - | $4 | $10 | $0.40 | - | - |

| Model | Input | Output | Cached input |
| --- | --- | --- | --- |
| gpt-flat | $1 | $4 | - |

### Fast pricing data

| Model | Input | Output | Cached input |
| --- | --- | --- | --- |
| gpt-flat | $2 | $8 | - |
"""
COUNTS = {"input_tokens": 120, "cached_input_tokens": 30, "output_tokens": 20, "reasoning_output_tokens": 8}


@pytest.fixture
def offline(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    bundled = tmp_path / "bundled.json"
    bundled.write_bytes(generate(PAGE, "2026-01-01"))
    monkeypatch.setattr(pricing, "BUNDLED", bundled)
    monkeypatch.setattr(pricing, "ROOT", tmp_path / "specular_cli" / "_runtime")
    monkeypatch.setenv("SPECULAR_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("SPECULAR_PRICING_AUTO_UPDATE", "on")
    return tmp_path / "home/pricing/pricing.json"


def test_reject_incomplete_or_inconsistent_usage() -> None:
    for key in COUNTS:
        for bad in (-1, True, 2.5, "12", None, 2**64):
            assert not counters({"type": "turn.completed", "usage": {**COUNTS, key: bad}})
    for raw in ({}, dict(COUNTS, cached_input_tokens=121), dict(COUNTS, reasoning_output_tokens=21)):
        assert not counters({"type": "turn.completed", "usage": raw})
    assert not counters({"type": "turn.failed", "usage": COUNTS})


def test_price_requires_an_unambiguous_rate(offline: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SPECULAR_PRICING_AUTO_UPDATE", "off")
    with patch.object(pricing, "_download") as fetch:
        price, version = pricing.estimate("gpt-example", COUNTS)
        assert price == pytest.approx((90 * 2 + 30 * 0.2 + 20 * 5) / 1e6)
        assert version and version.startswith("2026-01-01:")
        assert pricing.estimate("gpt-example", dict(COUNTS, input_tokens=272000))[0] is not None
        assert pricing.estimate("gpt-example", dict(COUNTS, input_tokens=272001))[0] is None
        assert pricing.estimate("gpt-example", dict(COUNTS, cache_write_input_tokens=1))[0] is None
        assert pricing.estimate("gpt-example-unknown", COUNTS)[0] is None
        assert pricing.estimate("", COUNTS)[0] is None
        assert pricing.estimate("gpt-flat", COUNTS)[0] is None
        assert pricing.estimate("gpt-flat", dict(COUNTS, cached_input_tokens=0, input_tokens=300000))[0] == 0.30008
        fetch.assert_not_called()
        assert not offline.parent.exists()


def test_cache_lives_in_the_data_directory(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(pricing, "ROOT", tmp_path / "checkout")
    monkeypatch.setenv("SPECULAR_HOME", str(tmp_path / "home"))
    assert pricing.cache_dir() == tmp_path / "checkout" / "pricing"
    monkeypatch.setattr(pricing, "ROOT", tmp_path / "specular_cli" / "_runtime")
    assert pricing.cache_dir() == (tmp_path / "home").resolve() / "pricing"
    monkeypatch.delenv("SPECULAR_HOME")
    assert pricing.cache_dir() == Path("~/.specular").expanduser().resolve() / "pricing"
    monkeypatch.setenv("SPECULAR_HOME", "relative")
    assert pricing.cache_dir() is None
    with patch.object(pricing, "_download") as fetch:
        assert pricing.load_prices() == pricing.parse_table(pricing.BUNDLED.read_bytes())
        fetch.assert_not_called()


def test_daily_refresh_new_model_and_error_fallback(offline: Path) -> None:
    page = PAGE.replace("| gpt-flat |", "| gpt-new | $3 | $6 | $1 |\n| gpt-flat |", 1)
    updated = generate(page, "2026-01-02")
    with patch.object(pricing, "_download", side_effect=[updated, TimeoutError(), b"broken"]) as fetch:
        with patch.object(time, "time", return_value=100):
            cost, version = pricing.estimate("gpt-new", COUNTS)
            assert cost == pytest.approx((90 * 3 + 30 + 20 * 6) / 1e6)
            assert offline.read_bytes() == updated
        for elapsed, calls in ((86399, 1), (86400, 2), (86401, 2), (172800, 3)):
            with patch.object(time, "time", return_value=100 + elapsed):
                assert pricing.estimate("gpt-new", COUNTS) == (cost, version)
            assert fetch.call_count == calls
            assert offline.read_bytes() == updated


def test_parallel_worker_uses_fallback_without_waiting(offline: Path) -> None:
    def fetch() -> bytes:
        assert pricing.estimate("gpt-example", COUNTS)[0] is not None
        return pricing.BUNDLED.read_bytes()

    with patch.object(pricing, "_download", side_effect=fetch) as download:
        assert pricing.load_prices()
        download.assert_called_once()
    assert offline.is_file()


def test_bad_cache_or_unwritable_home_does_not_break_accounting(offline: Path) -> None:
    offline.parent.mkdir(parents=True)
    offline.write_bytes(b"not json")
    with patch.object(pricing, "_download", side_effect=OSError("offline")):
        assert pricing.estimate("gpt-example", COUNTS)[0] is not None
    with patch.object(Path, "mkdir", side_effect=PermissionError()):
        assert pricing.estimate("gpt-example", COUNTS)[0] is not None


def test_invalid_snapshots_are_not_published(offline: Path) -> None:
    data = pricing.BUNDLED.read_bytes()
    for raw in (
        data.replace(b"2.0", b"NaN"),
        data.replace(b"0.2", b"-1"),
        data.replace(b"standard-usd", b"unknown"),
        b"[]",
        b"x" * (pricing.MAX_SIZE + 1),
    ):
        with pytest.raises(ValueError):
            pricing.parse_table(raw)
    with patch.object(pricing, "_download", return_value=data.replace(b"2026-01-01", b"2025-01-01")):
        assert pricing.load_prices() == json.loads(data)
        assert not offline.exists()


def test_publisher_requires_review_for_layout_changes_and_anomalies() -> None:
    for page in (
        PAGE.replace("Short context input", "Other"),
        PAGE.replace("### Standard", "### Other"),
        PAGE.replace("$0.20", "0.20"),
        PAGE.replace("gpt-flat", "gpt-example"),
    ):
        with pytest.raises(ValueError):
            generate(page, "2026-01-01")
    old = pricing.parse_table(generate(PAGE, "2026-01-01"))
    for page in (PAGE.replace("$0.20", "$1"), PAGE.replace("272,000", "400,000")):
        with pytest.raises(ValueError):
            check_change(old, pricing.parse_table(generate(page, "2026-01-02")))


def _update(tmp_path: Path, page: str, *flags: str) -> tuple[int, Path]:
    source = tmp_path / "pricing.md"
    source.write_text(page, encoding="utf-8")
    output = tmp_path / "published.json"
    argv = ["update_pricing.py", "--source-file", str(source), *flags, str(output)]
    with patch.object(sys, "argv", argv):
        return update_pricing.main(), output


def test_publisher_keeps_removed_models_and_waits_for_review(tmp_path: Path) -> None:
    published = generate(PAGE, "2026-01-01")
    (tmp_path / "published.json").write_bytes(published)

    assert _update(tmp_path, PAGE) == (0, tmp_path / "published.json")
    assert (tmp_path / "published.json").read_bytes() == published

    older = generate(PAGE.replace("| gpt-flat |", "| gpt-old | $3 | $6 | $1 |\n| gpt-flat |", 1), "2026-01-01")
    (tmp_path / "published.json").write_bytes(older)
    status, output = _update(tmp_path, PAGE)
    assert status == 0
    assert output.read_bytes() == older

    for page in (PAGE.replace("$0.20", "$1"), PAGE.replace("### Standard", "### Other")):
        output.write_bytes(published)
        assert _update(tmp_path, page)[0] == update_pricing.NEEDS_REVIEW
        assert output.read_bytes() == published

    assert _update(tmp_path, PAGE.replace("$0.20", "$1"), "--accept")[0] == 0
    assert json.loads(output.read_bytes())["models"]["gpt-example"]["cached"] == 1
    assert _update(tmp_path, PAGE.replace("### Standard", "### Other"), "--accept")[0] == update_pricing.NEEDS_REVIEW


def test_publisher_reports_an_unreachable_page(tmp_path: Path) -> None:
    output = tmp_path / "published.json"
    with (
        patch.object(sys, "argv", ["update_pricing.py", str(output)]),
        patch("urllib.request.urlopen", side_effect=OSError("offline")),
    ):
        assert update_pricing.main() == update_pricing.SOURCE_UNAVAILABLE
    assert not output.exists()


def test_standard_codex_category_is_separate_from_faster_rates() -> None:
    header = """### Grouped Pricing Table data

| Category | Model | Input | Output | Cached input | 30m write | 12h write |
| --- | --- | --- | --- | --- | --- | --- |
| Codex | gpt-example-codex | $1.75 | $14 | $0.175 | - | - |
"""
    page = PAGE + "\nStandard\n\n" + header + "\nFast\n\n" + header.replace("$14", "$28")
    table = pricing.parse_table(generate(page, "2026-01-02"))
    assert table["models"]["gpt-example-codex"]["output"] == 14


def test_download_is_a_fixed_data_request(offline: Path) -> None:
    with patch("http.client.HTTPSConnection") as https:
        conn = https.return_value
        response = conn.getresponse.return_value
        response.status = 200
        response.read.return_value = pricing.BUNDLED.read_bytes()
        assert pricing.estimate("gpt-example", COUNTS)[0] is not None
        https.assert_called_once_with("raw.githubusercontent.com", timeout=2)
        conn.request.assert_called_once_with("GET", "/specular-org/Specular/codex-pricing/pricing.json")
        response.read.assert_called_once_with(pricing.MAX_SIZE + 1)
        assert offline.read_bytes() == pricing.BUNDLED.read_bytes()


SESSION = "019f0000-0000-7000-8000-000000000001"
LARGE = {"input_tokens": 200_000, "cached_input_tokens": 100_000, "output_tokens": 1000, "reasoning_output_tokens": 500}
LARGE_COST = 0.2 + 0.02 + 0.005


def saved(usage: object = LARGE, **payload: object) -> str:
    return json.dumps({"type": "token_usage_record", "payload": {"model": "gpt-example", "usage": usage, **payload}})


def times(count: int) -> dict[str, int]:
    return {key: count * value for key, value in LARGE.items()}


@pytest.fixture
def sessions(offline: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("SPECULAR_PRICING_AUTO_UPDATE", "off")
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex"))
    folder = tmp_path / "codex/sessions/2026/01/01"
    folder.mkdir(parents=True)
    return folder


def account(tmp_path: Path, reported: dict[str, int], model: str = "gpt-example") -> tuple[Any, Any, Any]:
    status = Mock(session_id=SESSION, resume_ok=True, terminal_record={"type": "turn.completed", "usage": reported})
    write_usage(tmp_path / "out.usage.json", status, model)
    payload = json.loads((tmp_path / "out.usage.json").read_text())
    assert payload["cost_complete"] is (payload["total_cost_usd"] is not None)
    assert payload["tokens_complete"] is True
    usage = payload["usage"]
    assert usage["total_tokens"] == usage["input_tokens"] + usage["output_tokens"]
    return usage["input_tokens"], payload["total_cost_usd"], payload["pricing_version"]


def rollout(folder: Path, *lines: str, name: str = f"rollout-2026-01-01T00-00-00-{SESSION}.jsonl") -> None:
    (folder / name).write_text("".join(line + "\n" for line in lines), encoding="utf-8")


def test_saved_requests_include_compaction_and_have_a_price(sessions: Path, tmp_path: Path) -> None:
    rollout(sessions, '{"type": "session_meta", "payload": {}}', saved(), saved(), saved())
    rollout(sessions, saved(), name="rollout-2026-01-01T00-00-00-019f0000-0000-7000-8000-000000000002.jsonl")
    tokens, cost, version = account(tmp_path, times(2))
    assert (tokens, cost) == (600_000, pytest.approx(3 * LARGE_COST))
    assert version and version.startswith("2026-01-01:")


def test_the_reported_total_is_used_without_matching_requests(sessions: Path, tmp_path: Path) -> None:
    good = saved()
    for lines in (
        [],
        ['{"type": "event_msg", "payload": {"text": "a \\"token_usage_record\\""}}'],
        [json.dumps({"type": "event_msg", "payload": {"type": "token_usage_record", "usage": LARGE}})] * 3,
        [good],
        [good, good, good[:-20]],
        [good, good, saved(dict(LARGE, input_tokens=-1))],
        [good, good, saved(None)],
        [good, good, saved(model=5)],
        [good, good, '["token_usage_record"]'],
        [good, good, '{"type": "token_usage_record", "payload": null}'],
    ):
        rollout(sessions, *lines)
        assert account(tmp_path, times(2))[:2] == (400_000, None)
        assert account(tmp_path, COUNTS)[0] == (200_000 if lines == [good] else 120)


def test_the_reported_total_is_used_without_one_session_file(sessions: Path, tmp_path: Path) -> None:
    assert account(tmp_path, COUNTS)[0] == 120
    for name in ("a", "b"):
        rollout(sessions, saved(), name=f"rollout-{name}-{SESSION}.jsonl")
    assert account(tmp_path, COUNTS)[0] == 120
    (sessions / f"rollout-a-{SESSION}.jsonl").unlink()
    assert account(tmp_path, COUNTS)[0] == 200_000
    (sessions / f"rollout-b-{SESSION}.jsonl").chmod(0)
    if not os.access(sessions / f"rollout-b-{SESSION}.jsonl", os.R_OK):
        assert account(tmp_path, COUNTS)[0] == 120


def test_requests_without_a_price_keep_their_tokens(sessions: Path, tmp_path: Path) -> None:
    for request in (
        saved(model="gpt-unknown"),
        saved(dict(LARGE, input_tokens=272_001)),
        saved(dict(LARGE, cache_write_input_tokens=1)),
    ):
        rollout(sessions, saved(), request)
        tokens, cost, version = account(tmp_path, LARGE)
        assert tokens in (400_000, 472_001)
        assert cost is None and version
    rollout(sessions, saved(), saved())
    assert account(tmp_path, LARGE, model="") == (400_000, None, None)


def test_a_request_is_priced_by_its_own_model(sessions: Path, tmp_path: Path) -> None:
    flat = {"input_tokens": 300_000, "cached_input_tokens": 0, "output_tokens": 0, "reasoning_output_tokens": 0}
    rollout(sessions, saved(), saved(flat, model="gpt-flat"), saved(model=None))
    assert account(tmp_path, LARGE)[:2] == (700_000, pytest.approx(2 * LARGE_COST + 0.3))


def test_a_price_update_between_two_requests_leaves_no_cost(sessions: Path, tmp_path: Path) -> None:
    rollout(sessions, saved(), saved())
    tables = [pricing.parse_table(generate(PAGE, day)) for day in ("2026-01-01", "2026-01-02")]
    with patch.object(pricing, "load_prices", side_effect=tables):
        assert account(tmp_path, LARGE) == (400_000, None, None)
