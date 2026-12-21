"""Drive the public CLI over loopback. No Apalache installation is needed."""

from __future__ import annotations

import base64
import json
import subprocess
import sys
import threading
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[2]
EXAMPLE = ROOT / "examples/explore"
SPEC = EXAMPLE / "Transactions.tla"


def state(value: int, active: bool, write: int = 0) -> dict[str, Any]:
    return {"value": {"#bigint": str(value)}, "active": active, "input": {"#bigint": str(write)}}


class Explorer:
    def __init__(self) -> None:
        self.port = 0
        self.calls: list[dict[str, Any]] = []
        self.transitions = {
            "initTransitions": [{"index": 7, "labels": []}],
            "nextTransitions": [{"index": i, "labels": [s]} for i, s in enumerate(["Begin", "Write", "Rollback"])],
        }
        self.states = [state(0, False), state(0, True), state(5, True, 5), state(0, False, 5)]
        self.status = "ENABLED"
        self.error = ""

    def handle(self, request: dict[str, Any]) -> dict[str, Any]:
        self.calls.append(request)
        method = request["method"]
        result: dict[str, Any] = {"sessionId": "test"}
        response = {"jsonrpc": "2.0", "id": request["id"], "result": result}
        if method == self.error:
            del response["result"]
            response["error"] = {"code": -32000, "message": "fixture error"}
        elif method == "loadSpec":
            result["specParameters"] = self.transitions
        elif method == "assumeTransition":
            result.update(status=self.status, transitionId=request["params"]["transitionId"])
        elif method == "nextStep":
            result["newStepNo"] = sum(c["method"] == "nextStep" for c in self.calls)
        elif method == "query":
            result["trace"] = {"vars": ["value", "active", "input"], "states": self.states}
        return response

    def run(self, *actions: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [str(ROOT / "specular"), "explore", str(SPEC), "--port", str(self.port), *actions],
            capture_output=True,
            text=True,
            timeout=10,
        )

    @property
    def methods(self) -> list[str]:
        return [c["method"] for c in self.calls]


@pytest.fixture
def rpc() -> Iterator[Explorer]:
    explorer = Explorer()

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_POST(self) -> None:
            assert self.path == "/rpc"
            request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            body = json.dumps(explorer.handle(request)).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    with HTTPServer(("127.0.0.1", 0), Handler) as server:
        explorer.port = server.server_port
        worker = threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True)
        worker.start()
        try:
            yield explorer
        finally:
            server.shutdown()
            worker.join()


def test_list_only_loads_supplied_modules(rpc: Explorer, tmp_path: Path) -> None:
    other = tmp_path / "Helper.tla"
    other.write_text("---- MODULE Helper ----\n====")
    result = rpc.run("--list", "--module", str(other))
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout)["Next"] == rpc.transitions["nextTransitions"]
    assert rpc.methods == ["loadSpec", "disposeSpec"]
    sources = rpc.calls[0]["params"]["sources"]
    assert [base64.b64decode(src) for src in sources] == [SPEC.read_bytes(), other.read_bytes()]


def test_explore_then_replay_on_sqlite(rpc: Explorer) -> None:
    result = rpc.run("Begin", "Write", "Rollback")
    assert result.returncode == 0, result.stderr
    assert rpc.methods == ["loadSpec"] + ["assumeTransition", "nextStep"] * 4 + ["query", "disposeSpec"]
    assert all(c["params"]["sessionId"] == "test" for c in rpc.calls[1:])
    choices = [c["params"] for c in rpc.calls if c["method"] == "assumeTransition"]
    assert [c["transitionId"] for c in choices] == [7, 0, 1, 2]
    assert all(c["checkEnabled"] for c in choices)
    assert rpc.calls[-2]["params"]["kinds"] == ["TRACE"]

    def replay(path: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, str(EXAMPLE / "replay.py")], input=path, text=True, capture_output=True, timeout=10
        )

    run = replay(result.stdout)
    assert run.returncode == 0, run.stderr
    events = [json.loads(line)["event"] for line in run.stdout.splitlines()]
    assert [e["name"] for e in events] == ["Init", "Begin", "Write", "Rollback"]
    assert [e["state"]["value"] for e in events] == [0, 0, 5, 0]
    trace = json.loads(result.stdout)
    trace["states"][2]["input"]["#bigint"] = "7"
    mismatch = replay(json.dumps(trace))
    assert mismatch.returncode != 0
    assert "step 2 (Write)" in mismatch.stderr and "7" in mismatch.stderr


@pytest.mark.parametrize("status", ["DISABLED", "UNKNOWN"])
def test_stop_before_advancing(rpc: Explorer, status: str) -> None:
    rpc.status = status
    result = rpc.run("Begin")
    assert result.returncode and not result.stdout and status in result.stderr
    assert rpc.methods == ["loadSpec", "assumeTransition", "disposeSpec"]


@pytest.mark.parametrize("method", ["loadSpec", "assumeTransition", "nextStep", "query", "disposeSpec"])
def test_rpc_error_never_emits_partial_path(rpc: Explorer, method: str) -> None:
    rpc.error = method
    result = rpc.run("Begin", "Write", "Rollback")
    assert result.returncode and not result.stdout and "fixture error" in result.stderr
    assert rpc.methods.count("disposeSpec") == (0 if method == "loadSpec" else 1)


def test_ambiguous_label_needs_index(rpc: Explorer) -> None:
    rpc.transitions["nextTransitions"].append({"index": 5, "labels": ["Begin"]})
    result = rpc.run("Begin")
    assert result.returncode and "--list" in result.stderr
    assert rpc.methods == ["loadSpec", "disposeSpec"]


def test_select_initial_and_next_by_index(rpc: Explorer) -> None:
    rpc.transitions["initTransitions"].append({"index": 8, "labels": ["Other"]})
    result = rpc.run("--initial", "8", "0", "1", "2")
    assert result.returncode == 0, result.stderr
    assert rpc.calls[1]["params"]["transitionId"] == 8


def test_reject_incomplete_trace(rpc: Explorer) -> None:
    rpc.states.pop()
    result = rpc.run("Begin", "Write", "Rollback")
    assert result.returncode and not result.stdout and "trace length" in result.stderr
    assert rpc.methods[-1] == "disposeSpec"
