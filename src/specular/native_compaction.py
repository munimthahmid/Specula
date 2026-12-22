"""Native compaction between CLI turns; never edit or replace session history."""

from __future__ import annotations

import asyncio
import base64
import contextlib
import importlib
import json
import os
import secrets
import shutil
import signal
import socket
import sys
import urllib.error
import urllib.request
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

from specular.adapters.utils.claude_command import claude_command
from specular.adapters.utils.claude_usage import restored_totals
from specular.adapters.utils.sandbox import runs_sandboxed
from specular.context_control import write_json

# Bound the wait for a no-op acknowledgment. Once Kiro starts summarizing,
# the normal compaction deadline applies instead.
KIRO_FIRST_EVENT_TIMEOUT = 15.0


@contextlib.asynccontextmanager
async def process(argv: list[str], log: Path, env: dict[str, str] | None = None) -> AsyncIterator[Any]:
    with log.open("ab") as errors:
        child = await asyncio.create_subprocess_exec(
            *argv,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=errors,
            env=env,
            limit=64 * 1024 * 1024,
        )
        try:
            yield child
        finally:
            if child.stdin:
                child.stdin.close()
            if child.returncode is None:
                with contextlib.suppress(ProcessLookupError):
                    child.terminate()
                try:
                    await asyncio.wait_for(child.wait(), 5)
                except asyncio.TimeoutError:
                    with contextlib.suppress(ProcessLookupError):
                        child.kill()
                    await child.wait()


class Lines:
    def __init__(self, child: Any, *, jsonrpc: bool = False) -> None:
        self.child = child
        self.jsonrpc = jsonrpc
        self.number = 0
        self.events: list[dict[str, Any]] = []

    async def send(self, value: dict[str, Any]) -> None:
        if self.jsonrpc:
            value = {"jsonrpc": "2.0", **value}
        self.child.stdin.write((json.dumps(value) + "\n").encode())
        await self.child.stdin.drain()

    async def receive(self) -> dict[str, Any]:
        while line := await self.child.stdout.readline():
            try:
                event = json.loads(line)
            except ValueError:
                continue
            if isinstance(event, dict):
                return event
        raise RuntimeError("Native compaction process exited before a completion response")

    async def call(
        self, method: str, params: dict[str, Any], *, pi: bool = False, collect_events: bool = True
    ) -> dict[str, Any]:
        self.number += 1
        key = str(self.number)
        await self.send(
            {"id": key, "type": method, **params} if pi else {"id": key, "method": method, "params": params}
        )
        while True:
            event = await self.receive()
            if event.get("id") == key and ("result" in event or "error" in event or pi):
                if event.get("error") or event.get("success") is False:
                    raise RuntimeError(str(event.get("error", "Native compaction request failed")))
                result = event.get("data", {}) if pi else event.get("result", {})
                if not isinstance(result, dict):
                    raise RuntimeError("Native control returned an invalid response")
                return result
            if "method" in event and "id" in event:
                # Compaction must not execute user tools or approve new work.
                await self.send({"id": event["id"], "error": {"code": -32601, "message": "No tools during compaction"}})
            elif collect_events:
                self.events.append(event)


async def codex(state: dict[str, Any], log: Path) -> dict[str, Any]:
    if state.get("codex_profile"):
        # `codex app-server` takes no --profile; the base config could select a
        # different provider than the one that owns this session.
        raise RuntimeError("Native compaction does not support Codex profiles")
    argv = ["codex", "app-server"]
    if state.get("effort"):
        argv += ["-c", "model_reasoning_effort=" + json.dumps(state["effort"])]
    async with process(argv, log) as child:
        rpc = Lines(child)
        await rpc.call("initialize", {"clientInfo": {"name": "specular", "version": "1"}})
        await rpc.send({"method": "initialized", "params": {}})
        params = {"threadId": state["session_id"], "cwd": state["cwd"]}
        if state.get("model"):
            params["model"] = state["model"]
        resumed = await rpc.call("thread/resume", params)
        if resumed.get("thread", {}).get("id") != state["session_id"]:
            raise RuntimeError("Codex resumed a different conversation")
        rpc.events.clear()
        await rpc.call("thread/compact/start", {"threadId": state["session_id"]})
        compacted = False
        while True:
            event = rpc.events.pop(0) if rpc.events else await rpc.receive()
            p = event.get("params", {})
            if p.get("threadId") != state["session_id"]:
                continue
            if event.get("method") == "item/completed" and p.get("item", {}).get("type") == "contextCompaction":
                compacted = True
            if event.get("method") == "turn/completed":
                if not compacted or p.get("turn", {}).get("status") != "completed":
                    raise RuntimeError("Codex compaction did not complete")
                return {
                    "status": "completed",
                    "evidence": event,
                    "usage_warning": "Codex compaction reports context size, not billable compaction usage.",
                }


async def claude(state: dict[str, Any], log: Path, alias: str) -> dict[str, Any]:
    env = os.environ.copy()
    for key in ("CLAUDECODE", "CLAUDE_CODE_SSE_PORT", "CLAUDE_CODE_ENTRYPOINT"):
        env.pop(key, None)
    env["CLAUDE_CONFIG_DIR"] = str(Path.home() / f".{alias or 'claude'}")
    # The resumed CLI reports session running totals; keep what it restores so
    # the receipt can be reduced to the compaction's own usage.
    restored = None
    with contextlib.suppress(Exception):
        restored = restored_totals(env["CLAUDE_CONFIG_DIR"], state["session_id"])
    argv = [claude_command(), "--print", "--resume", state["session_id"], "--output-format", "stream-json", "--verbose"]
    if state.get("model"):
        argv += ["--model", state["model"]]
    if state.get("effort"):
        argv += ["--effort", state["effort"]]
    async with process(argv, log, env) as child:
        child.stdin.write(b"/compact\n")
        await child.stdin.drain()
        child.stdin.close()
        rpc = Lines(child)
        boundary = None
        while True:
            event = await rpc.receive()
            if event.get("session_id") not in (None, state["session_id"]):
                raise RuntimeError("Claude compaction changed session identity")
            if event.get("type") == "system" and event.get("subtype") == "compact_boundary":
                boundary = event
            if event.get("type") == "result":
                if event.get("is_error") or event.get("subtype") != "success":
                    raise RuntimeError("Claude compaction failed: " + str(event.get("result", event.get("errors", ""))))
                return {
                    "status": "completed" if boundary else "skipped",
                    "evidence": boundary or event,
                    "usage_payload": event,
                    "restored_usage": restored,
                }


async def agy(state: dict[str, Any], log: Path) -> dict[str, Any]:
    # Adapter launches pass --disable-slash-commands; this one runs agy's own
    # /compact on the conversation, as a headless prompt.
    argv = ["agy", "-p", "/compact", "--conversation", state["session_id"], "--output-format", "stream-json"]
    argv += ["--dangerously-skip-permissions"]
    if state.get("model"):
        argv += ["--model", state["model"]]
    if state.get("effort"):
        argv += ["--effort", state["effort"]]
    async with process(argv, log) as child:
        child.stdin.close()
        rpc = Lines(child)
        checkpoint = None
        usage: list[dict[str, Any]] = []
        while True:
            event = await rpc.receive()
            body = event.get(str(event.get("event")))
            body = body if isinstance(body, dict) else {}
            if {event.get("conversation_id"), body.get("conversation_id")} - {None, state["session_id"]}:
                raise RuntimeError("agy compaction changed conversation identity")
            if event.get("event") == "step_update" and body.get("state") == "DONE":
                if isinstance(body.get("usage"), dict):
                    usage.append(event)
                if body.get("step_type") == "checkpoint":
                    checkpoint = event
            if event.get("event") == "result":
                if body.get("status") != "SUCCESS":
                    raise RuntimeError("agy compaction failed: " + str(body.get("error", body.get("status"))))
                return {
                    "status": "completed" if checkpoint else "skipped",
                    "evidence": checkpoint or event,
                    "agy_usage": usage,
                }


async def _kiro_summary_event(rpc: Lines, session_id: str) -> str:
    while True:
        event = rpc.events.pop(0) if rpc.events else await rpc.receive()
        params = event.get("params", {})
        if event.get("method") != "session/update" or params.get("sessionId") != session_id:
            continue
        update = params.get("update", {})
        meta = (update.get("_meta") or {}).get("kiro") or {}
        if update.get("sessionUpdate") != "session_info_update" or meta.get("replay"):
            continue
        kind = meta.get("kind")
        if kind in ("summarization_started", "summarization_completed", "summarization_failed"):
            return str(kind)


async def kiro(state: dict[str, Any], log: Path) -> dict[str, Any]:
    """Use Kiro V3's typed ACP command, never a chat prompt or a new session."""
    from specular.adapters.kiro_cli import supports_compaction

    if not await asyncio.to_thread(supports_compaction):
        return {"status": "skipped", "error": "Context compaction requires Kiro CLI 3.12.0 or later."}
    session_id = state["session_id"]
    method = "_kiro/session/compact"
    argv = ["kiro-cli", "acp", "--agent-engine", "v3", "--workspace-trust", "untrusted"]
    async with process(argv, log) as child:
        rpc = Lines(child, jsonrpc=True)
        init = await rpc.call("initialize", {"protocolVersion": 1, "clientCapabilities": {}})
        caps = init.get("agentCapabilities", {})
        features = (caps.get("_meta") or {}).get("kiro") or {}
        if not caps.get("loadSession") or method not in features.get("extensionMethods", []):
            return {"status": "skipped", "error": "Kiro did not advertise native session compaction."}
        # Without requireExisting, Kiro can create an empty session with the requested ID.
        if features.get("strictSessionLoad") is not True:
            return {"status": "skipped", "error": "Kiro cannot require an existing session."}
        # Loading replays the conversation. Do not retain it or count old compactions.
        params = {
            "sessionId": session_id,
            "cwd": state["cwd"],
            "mcpServers": [],
            "_meta": {"kiro": {"requireExisting": True}},
        }
        loaded = await rpc.call("session/load", params, collect_events=False)
        # A strict load need not echo the requested ID. Reject any explicit mismatch.
        metadata_id = (loaded.get("_meta") or {}).get("id", session_id)
        if metadata_id != session_id or loaded.get("sessionId", session_id) != session_id:
            raise RuntimeError("Kiro did not load the requested session")
        rpc.events.clear()
        result = await rpc.call(method, {"sessionId": session_id})
        if result.get("sessionId", session_id) != session_id or result.get("success") is not True:
            raise RuntimeError("Kiro did not confirm the compaction request for this session")
        # Kiro also acknowledges an empty session with success=true. Require a
        # live completion notification, which can arrive just after the reply.
        try:
            kind = await asyncio.wait_for(_kiro_summary_event(rpc, session_id), KIRO_FIRST_EVENT_TIMEOUT)
        except asyncio.TimeoutError:
            return {"status": "skipped", "error": "Kiro did not report a new summary."}
        while kind == "summarization_started":
            kind = await _kiro_summary_event(rpc, session_id)
        if kind != "summarization_completed":
            raise RuntimeError("Kiro could not summarize the session")
        return {"status": "completed", "evidence": {"sessionId": session_id, "kind": kind}}


async def pi(state: dict[str, Any], log: Path) -> dict[str, Any]:
    argv = ["pi", "--mode", "rpc", "--session", state["session_id"]]
    if state.get("model"):
        argv += ["--model", state["model"]]
    if state.get("effort"):
        argv += ["--thinking", state["effort"]]
    async with process(argv, log) as child:
        rpc = Lines(child)
        current = await rpc.call("get_state", {}, pi=True)
        if current.get("sessionId") != state["session_id"]:
            raise RuntimeError("Pi resumed a different conversation")
        result = await rpc.call("compact", {}, pi=True)
        if not result.get("summary") or not result.get("firstKeptEntryId"):
            raise RuntimeError("Pi returned no compaction result")
        return {"status": "completed", "evidence": result, "pi_usage": result.get("usage")}


async def copilot(state: dict[str, Any], log: Path) -> dict[str, Any]:
    # Installed by tools/context_control/requirements.txt, not needed by other paths.
    try:
        sdk = importlib.import_module("copilot")
    except ImportError as exc:
        raise RuntimeError(
            "Copilot compaction requires Python 3.11+ and the Copilot SDK. Run 'specular setup --tools-only'."
        ) from exc
    client: Any = sdk.CopilotClient(
        connection=sdk.RuntimeConnection.for_stdio(path=shutil.which("copilot") or "copilot"),
        working_directory=state["cwd"],
        log_level="error",
    )
    events: list[dict[str, Any]] = []
    try:
        await client.start()
        session = await client.resume_session(
            state["session_id"],
            model=state.get("model") or None,
            reasoning_effort=state.get("effort") or None,
            working_directory=state["cwd"],
        )
        session.on(lambda event: events.append(event.to_dict()) if "compaction" in str(event.type).lower() else None)
        try:
            result = await session.rpc.history.compact()
            evidence = result.to_dict()
        except Exception as exc:
            return {"status": "failed", "error": f"{type(exc).__name__}: {exc}", "events": events}
        return {
            "status": "completed" if evidence.get("success") is True else "failed",
            "evidence": evidence,
            "events": events,
        }
    finally:
        await client.force_stop()


async def opencode(state: dict[str, Any], log: Path) -> dict[str, Any]:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    password = secrets.token_urlsafe(24)
    env = {
        **os.environ,
        "OPENCODE_SERVER_PASSWORD": password,
        "OPENCODE_SERVER_USERNAME": "opencode",
        "OPENCODE_FAKE_VCS": "git",
    }
    auth = base64.b64encode(f"opencode:{password}".encode()).decode()
    base = f"http://127.0.0.1:{port}"

    def request(path: str, body: Any = None) -> Any:
        req = urllib.request.Request(
            base + path,
            headers={
                "Authorization": "Basic " + auth,
                "Content-Type": "application/json",
                "x-opencode-directory": state["cwd"],
            },
            data=json.dumps(body).encode() if body is not None else None,
        )
        with log.open("a") as stream:
            stream.write(f"OpenCode control: {path}\n")
        with urllib.request.urlopen(req, timeout=180 if path.endswith("/summarize") else 10) as response:
            return json.loads(response.read() or b"null")

    async with process(["opencode", "serve", "--hostname", "127.0.0.1", "--port", str(port)], log, env) as child:
        # Drain the server banner so its stdout can never fill while serving HTTP.
        drain = asyncio.create_task(child.stdout.read())
        try:
            for _ in range(100):
                try:
                    await asyncio.to_thread(request, "/global/health")
                    break
                except (OSError, urllib.error.URLError):
                    if child.returncode is not None:
                        raise RuntimeError("OpenCode server exited") from None
                    await asyncio.sleep(0.1)
            else:
                raise RuntimeError("OpenCode server did not become ready")
            prefix = "/session/" + state["session_id"]
            current = await asyncio.to_thread(request, prefix)
            if current.get("id") != state["session_id"]:
                raise RuntimeError("OpenCode resumed a different conversation")
            before = await asyncio.to_thread(request, prefix + "/message")
            model = state.get("model", "")
            if not model or "/" not in model:
                assistants = [m["info"] for m in before if m.get("info", {}).get("role") == "assistant"]
                if not assistants:
                    raise RuntimeError("OpenCode has no previous model to compact with")
                provider, model_id = assistants[-1]["providerID"], assistants[-1]["modelID"]
            else:
                provider, model_id = model.split("/", 1)
            known = {m["info"]["id"] for m in before}
            await asyncio.to_thread(request, prefix + "/summarize", {"providerID": provider, "modelID": model_id})
            after = await asyncio.to_thread(request, prefix + "/message")
            added = [m["info"] for m in after if m["info"]["id"] not in known and m["info"].get("role") == "assistant"]
            completed = [
                m for m in added if m.get("summary") and not m.get("error") and m.get("time", {}).get("completed")
            ]
            if not completed:
                raise RuntimeError("OpenCode produced no completed compaction checkpoint")
            return {"status": "completed", "evidence": completed, "opencode_usage": added}
        finally:
            drain.cancel()


async def compact(state: dict[str, Any], log: Path, alias: str = "") -> dict[str, Any]:
    if not state.get("session_id") or not state.get("cwd"):
        raise ValueError("An existing native session is required")
    agent = state["adapter"]
    functions = {"codex": codex, "pi": pi, "opencode": opencode, "copilot-cli": copilot, "agy": agy, "kiro-cli": kiro}
    if agent != "claude-code" and agent not in functions:
        raise ValueError(f"Native compaction is not available for {agent}")
    if runs_sandboxed(agent):
        return {
            "status": "skipped",
            "error": f"SPECULAR_SANDBOX=on, and compacting would start {agent} outside the sandbox",
        }
    if agent == "claude-code":
        return await claude(state, log, alias)
    return await functions[agent](state, log)


async def managed_compact(state: dict[str, Any], log: Path, alias: str) -> dict[str, Any]:
    task = asyncio.current_task()
    assert task is not None
    loop = asyncio.get_running_loop()
    loop.add_signal_handler(signal.SIGTERM, task.cancel)
    try:
        return await asyncio.wait_for(compact(state, log, alias), 300)
    except asyncio.CancelledError:
        return {"status": "failed", "error": "Compaction interrupted"}
    finally:
        loop.remove_signal_handler(signal.SIGTERM)


def main() -> int:
    state_file, receipt_file, alias = sys.argv[1:4]
    receipt = Path(receipt_file)
    try:
        state = json.loads(Path(state_file).read_text())
        result = asyncio.run(managed_compact(state, receipt.with_suffix(".log"), alias))
    except Exception as exc:
        result = {"status": "failed", "error": f"{type(exc).__name__}: {exc}"}
    write_json(receipt, result)
    return 0  # The caller continues the existing conversation even on failure.


if __name__ == "__main__":
    raise SystemExit(main())
