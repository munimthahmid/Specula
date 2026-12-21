"""Generate one concrete harness input with Apalache's local JSON-RPC explorer."""

import argparse
import base64
import json
import sys
from contextlib import closing
from http.client import HTTPConnection, HTTPException
from pathlib import Path

RPC_ERRORS = (OSError, HTTPException, ValueError, KeyError, TypeError, AttributeError)


def transition(options: list[dict], name: str | None, kind: str) -> dict:
    if name is None and len(options) == 1:
        return options[0]
    matches = [t for t in options if name == str(t["index"]) or name in t["labels"]]
    if len(matches) != 1:
        raise ValueError(f"select a unique {kind} transition (got {name!r}). Use --list to see indices and labels")
    return matches[0]


def explore(args: argparse.Namespace, connection: HTTPConnection) -> dict:
    request_id = 0
    session: str | None = None

    def call(method: str, **params: object) -> dict:
        nonlocal request_id
        request_id += 1
        if session is not None:
            params["sessionId"] = session
        body = {"jsonrpc": "2.0", "id": request_id, "method": method, "params": params}
        connection.request("POST", "/rpc", json.dumps(body), {"Content-Type": "application/json"})
        response = connection.getresponse()
        data = response.read()
        if response.status != 200:
            raise ValueError(f"{method} returned HTTP {response.status}")
        reply = json.loads(data)
        if reply.get("jsonrpc") != "2.0" or reply.get("id") != request_id:
            raise ValueError(f"unexpected response to {method}")
        if "error" in reply:
            raise ValueError(f"{method} failed ({reply['error']['message']})")
        result = reply["result"]
        if session is not None and result["sessionId"] != session:
            raise ValueError(f"unexpected session in {method} response")
        return result

    sources = [base64.b64encode(path.read_bytes()).decode("ascii") for path in [args.spec, *args.module]]
    loaded = call("loadSpec", sources=sources)
    session = loaded["sessionId"]
    if not session:
        raise ValueError("missing Apalache session ID")
    try:
        spec = loaded["specParameters"]
        if args.list:
            return {"Init": spec["initTransitions"], "Next": spec["nextTransitions"]}
        initial = transition(spec["initTransitions"], args.initial, "Init")
        steps = [initial] + [transition(spec["nextTransitions"], name, "Next") for name in args.actions]
        names = [args.initial or "Init", *args.actions]
        for i, (step, name) in enumerate(zip(steps, names, strict=True)):
            result = call("assumeTransition", transitionId=step["index"], checkEnabled=True, timeoutSec=args.timeout)
            if result["transitionId"] != step["index"]:
                raise ValueError(f"wrong transition at step {i} ({name})")
            if result["status"] != "ENABLED":
                raise ValueError(f"step {i} ({name}) is {result['status']}")
            if call("nextStep")["newStepNo"] != i + 1:
                raise ValueError(f"unexpected step number after {name}")
        # Query once. Separate state queries can return different models of the same prefix.
        trace = call("query", kinds=["TRACE"], timeoutSec=args.timeout)["trace"]
        states = trace["states"]
        if len(states) != len(names):
            raise ValueError("unexpected trace length")
        for i, (state, name) in enumerate(zip(states, names, strict=True)):
            meta = state.setdefault("#meta", {})
            if meta.get("index", i) != i or not set(trace["vars"]).issubset(state):
                raise ValueError(f"invalid trace state at step {i}")
            meta["action"] = name
        return trace
    finally:
        # Preserve the original failure if the server disconnected during exploration.
        failed = sys.exc_info()[0] is not None
        try:
            call("disposeSpec")
        except RPC_ERRORS:
            if not failed:
                raise


def main() -> int:
    parser = argparse.ArgumentParser(prog="specular explore", description=__doc__)
    parser.add_argument("spec", type=Path, help="typed TLA+ module defining Init and Next")
    parser.add_argument("actions", nargs="*", help="Next transition labels or indices, in order")
    parser.add_argument("--list", action="store_true", help="list Init and Next transitions")
    parser.add_argument("--initial", help="Init transition label or index if there are several")
    parser.add_argument("--module", action="append", type=Path, default=[], help="additional TLA+ module (repeatable)")
    parser.add_argument("--port", type=int, default=8822, help="local Apalache explorer port (default 8822)")
    parser.add_argument("--timeout", type=int, default=30, help="seconds per solver check (default 30)")
    args = parser.parse_intermixed_args()
    if args.list and (args.actions or args.initial):
        parser.error("--list cannot be combined with a path")
    if not 1 <= args.port <= 65535 or args.timeout <= 0:
        parser.error("expected a valid port and a positive timeout")
    try:
        with closing(HTTPConnection("127.0.0.1", args.port, timeout=args.timeout + 5)) as connection:
            result = explore(args, connection)
    except ConnectionRefusedError:
        print(f"specular explore: no Apalache explorer listening on localhost port {args.port}", file=sys.stderr)
        return 1
    except RPC_ERRORS as exc:
        print(f"specular explore: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(result))
    return 0


if __name__ == "__main__":
    sys.exit(main())
