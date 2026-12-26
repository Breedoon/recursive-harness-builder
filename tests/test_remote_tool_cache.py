"""Targeted wire and tool-call checks for the legacy CLI's MCP snapshot."""

import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from copy import deepcopy
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import socket
import sqlite3
import subprocess
import sys
from threading import Lock, Thread
import time
from types import SimpleNamespace
import urllib.request
import uuid

import pytest


def test_spark_proxy_and_daemon_use_one_tool_store_without_merging_logs(tmp_path, monkeypatch):
    from obs_agent import remote_tool_snapshot as snapshots

    monkeypatch.setattr(snapshots, "_DEFAULT_LOG_DIR", tmp_path / "daemon")
    spark = Path("/workspace/runtime/logs/spark-cache-proxy")
    private = tmp_path / "spark-cache-proxy"
    monkeypatch.setenv("SUPERVISOR_PROCESS_NAME", "spark-cache-proxy")
    monkeypatch.setenv("CACHE_PROXY_LOG_DIR", str(spark))
    assert snapshots._db_path(private).is_relative_to(private)
    assert snapshots._db_path(spark).is_relative_to(tmp_path / "daemon")
    sid = str(uuid.uuid4())
    tool = "mcp__test__weather"
    for arg in ("string", "integer"):
        snapshots.pin_external_tools({"messages": [{}], "tools": [
            {"name": tool, "input_schema": {"type": arg}},
        ]}, sid, log_dir=spark)
    assert os.environ["CACHE_PROXY_LOG_DIR"] == str(spark)
    monkeypatch.delenv("SUPERVISOR_PROCESS_NAME")
    monkeypatch.delenv("CACHE_PROXY_LOG_DIR")
    assert snapshots._db_path(spark).is_relative_to(spark)
    assert "changed the arguments" in snapshots.external_tool_error(sid, tool)


ROOT = Path(__file__).resolve().parents[1]
PREFIX = "mcp__cache_fixture__"
MODEL = "gpt-6.2-sol"


def _mcp_tool(name, description, *, required=(), properties=None):
    return {"name": name, "description": description, "inputSchema": {
        "type": "object", "properties": properties or {key: {"type": "string"} for key in required},
        "required": list(required), "additionalProperties": False}}


@contextmanager
def _fixture_service():
    state = SimpleNamespace(cache=set(), wire={}, calls=[], results={}, listing=[], resources=False,
                            lock=Lock(), lock_snapshot_db=None)

    class Fixture(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def _reply(self, payload, kind="application/json", status=200):
            data = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
            self.send_response(status)
            self.send_header("Content-Type", kind)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self):
            self.send_error(405)

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            if self.path.startswith("/mcp"):
                self._mcp(body)
            elif self.path.startswith("/v1/messages"):
                self._messages(body)
            else:
                self.send_error(404)

        def _mcp(self, body):
            if "id" not in body:
                self._reply(b"", status=202)
                return
            method = body["method"]
            result = {}
            if method == "initialize":
                capabilities = {"tools": {}}
                if state.resources:
                    capabilities["resources"] = {}
                result = {"protocolVersion": body["params"]["protocolVersion"], "capabilities": capabilities,
                          "serverInfo": {"name": "fixture", "version": "1"}}
            elif method == "tools/list":
                result = {"tools": state.listing}
            elif method == "resources/list":
                result = {"resources": []}
            elif method == "tools/call":
                state.calls.append(body["params"])
                result = {"content": [{"type": "text", "text": "remote call succeeded"}]}
            self._reply({"jsonrpc": "2.0", "id": body["id"], "result": result})

        def _messages(self, body):
            messages = body["messages"]
            first = [{k: v for k, v in block.items() if k != "cache_control"} for block in messages[0]["content"]]
            tools = json.dumps(body.get("tools"), separators=(",", ":"))
            prefix = (tools, json.dumps(body.get("system")), json.dumps(first))
            latest = messages[-1]["content"]
            if isinstance(latest, str):
                latest = [{"type": "text", "text": latest}]
            label = "".join(b["text"] for b in latest if b.get("type") == "text")
            with state.lock:
                cached = 100 if prefix in state.cache else 0
                state.cache.add(prefix)
                state.wire[label] = tools
                state.results.update({b["tool_use_id"]: b for b in latest if b.get("type") == "tool_result"})
            usage = {"input_tokens": 1, "cache_read_input_tokens": cached,
                     "cache_creation_input_tokens": 100 - cached, "output_tokens": 1}
            blocks = [{"type": "text", "text": "continued"}]
            if label == "Exercise the stale tools.":
                calls = [(PREFIX + "removed", {}), (PREFIX + "changed", {"q": "example"}),
                         (PREFIX + "compatible", {}), ("ListMcpResourcesTool", {}),
                         ("ReadMcpResourceTool", {"server": "cache_fixture", "uri": "fixture://resource"})]
                blocks = [{"type": "tool_use", "name": name, "input": args,
                           "id": f"toolu_fixture_{name.removeprefix(PREFIX)}"} for name, args in calls]
            lock_path = state.lock_snapshot_db if label == "Check the stale tool under contention." else None
            if lock_path:
                state.lock_snapshot_db = None  # one tool response, then the fixture lets the turn continue
                blocks = [{"type": "tool_use", "name": PREFIX + "changed",
                           "input": {"q": "example"}, "id": "toolu_fixture_locked"}]
            stop = "tool_use" if blocks[0]["type"] == "tool_use" else "end_turn"
            reply = {"id": "msg_fixture_" + uuid.uuid4().hex, "type": "message", "role": "assistant", "model": body["model"],
                     "content": blocks, "stop_reason": stop, "stop_sequence": None, "usage": usage}
            if not body.get("stream"):
                self._reply(reply)
                return
            events = [{"type": "message_start", "message": {**reply, "content": [], "stop_reason": None}}]
            for i, block in enumerate(blocks):
                start = {**block, "input": {}} if block["type"] == "tool_use" else {**block, "text": ""}
                delta = ({"type": "input_json_delta", "partial_json": json.dumps(block["input"])}
                         if block["type"] == "tool_use" else {"type": "text_delta", "text": block["text"]})
                events.extend([{"type": "content_block_start", "index": i, "content_block": start},
                               {"type": "content_block_delta", "index": i, "delta": delta},
                               {"type": "content_block_stop", "index": i}])
            events += [{"type": "message_delta", "delta": {"stop_reason": stop, "stop_sequence": None},
                        "usage": {"output_tokens": 1}}, {"type": "message_stop"}]
            wire = "".join(f"event: {e['type']}\ndata: {json.dumps(e)}\n\n" for e in events).encode()
            if lock_path:
                # The proxy already compared the schemas. Hide that known
                # incompatible state only while the real SDK hook reads it.
                with closing(sqlite3.connect(lock_path, timeout=1)) as db:
                    db.execute("BEGIN EXCLUSIVE")
                    self._reply(wire, "text/event-stream")
                    time.sleep(3.1)  # longer than the hook's two-second read timeout
            else:
                self._reply(wire, "text/event-stream")

    with ThreadingHTTPServer(("127.0.0.1", 0), Fixture) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}", state
        finally:
            server.shutdown()
            thread.join()


@contextmanager
def _proxy(upstream, tmp_path, log_dir, label, request_log_dir=None):
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    url = f"http://127.0.0.1:{port}"
    env = {**os.environ, "CLI_PROXY_BASE_URL": upstream, "CACHE_PROXY_LOG_DIR": str(log_dir),
           "OBS_SHUTDOWN_SENTINEL": str(tmp_path / f"{label}.shutdown"), "CACHE_PROXY_SAVE_BODIES": "0",
           "CACHE_PROXY_REQUEST_LOG": "1", "CACHE_PROXY_REQUEST_LOG_DIR": str(request_log_dir or log_dir / "requests"),
           "PYTHONPATH": str(ROOT / "src")}
    script = Path(os.environ.get("OBS_TEST_MCP_PROXY_SOURCE", ROOT / "src" / "cache_proxy.py"))
    with (tmp_path / f"{label}.log").open("w") as log:
        with subprocess.Popen([sys.executable, str(script), str(port)], env=env, stdout=log, stderr=log) as proc:
            try:
                deadline = time.monotonic() + 10
                while time.monotonic() < deadline and proc.poll() is None:
                    try:
                        urllib.request.urlopen(url + "/health", timeout=1).close()
                        break
                    except OSError:
                        time.sleep(0.03)
                else:
                    pytest.fail(f"scratch proxy did not start: {log.name}")
                yield url
            finally:
                proc.terminate()
                proc.wait(timeout=10)


def _send(url, sid, label, tools, *, first=False, system=None):
    # Deliberately identical first messages even across independent sessions.
    cc = {"type": "ephemeral"}
    initial = {"role": "user", "content": [{"type": "text", "text": "shared first message"}]}
    if first:
        initial["content"][0]["cache_control"] = cc
    else:
        initial = [initial, {"role": "assistant", "content": [{"type": "text", "text": "continued"}]},
                   {"role": "user", "content": [{"type": "text", "text": label, "cache_control": cc}]}]
    request = {"model": MODEL, "max_tokens": 8, "metadata": {"user_id": f"user_fixture_account__session_{sid}"},
               "messages": [initial] if first else initial, "tools": tools}
    if system is not None:
        request["system"] = [{"type": "text", "text": system}]
    req = urllib.request.Request(url + "/v1/messages", json.dumps(request).encode(),
                                 {"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=20) as response:
        return json.load(response)["usage"]["cache_read_input_tokens"]


def _wire_tools(name, native_marker=False):
    native = {"name": "Read", "description": "local", "input_schema": {"type": "object"}}
    external = {"name": PREFIX + name, "description": name, "input_schema": {"type": "object"}}
    (native if native_marker else external)["cache_control"] = {"type": "ephemeral"}
    return [native, external]


def test_ten_sessions_keep_distinct_bytes_through_drift_and_proxy_restart(tmp_path):
    ids = [str(uuid.uuid4()) for _ in range(10)]
    log_dir = tmp_path / "proxy"
    with _fixture_service() as (upstream, state), ThreadPoolExecutor(max_workers=10) as pool:
        with _proxy(upstream, tmp_path, log_dir, "original") as url:
            first = list(pool.map(lambda s: _send(url, s, "", _wire_tools(s), first=True), ids))
            live = list(pool.map(lambda s: _send(url, s, s, _wire_tools("later-" + s, native_marker=True)), ids))
        # A new OS process with the same snapshot store, not merely a new client.
        with _proxy(upstream, tmp_path, log_dir, "restart") as url:
            resumed = list(pool.map(lambda s: _send(url, s, "resumed-" + s, _wire_tools("renamed-" + s)), ids))
            reset = str(uuid.uuid4())
            assert _send(url, reset, "reset", _wire_tools("new"), first=True) == 0
            assert _send(url, reset, "reset-continues", _wire_tools("new")) == 100
        assert first == [0] * 10
        assert live == resumed == [100] * 10
        for s in ids:
            assert state.wire[s] == state.wire["resumed-" + s]
            assert PREFIX + s in state.wire[s]
        assert PREFIX + "new" in state.wire["reset-continues"]


def test_upgrade_reuses_recent_wire_without_requiring_old_snapshot(tmp_path):
    reports = tmp_path / "requests"
    sid, missing = str(uuid.uuid4()), str(uuid.uuid4())
    with _fixture_service() as (upstream, state):
        with _proxy(upstream, tmp_path, tmp_path / "previous", "previous", reports) as url:
            assert _send(url, sid, "", _wire_tools("old"), first=True) == 0
            assert _send(url, sid, "side call without tools", []) == 0
            compaction_prompt = "You are a helpful AI assistant tasked with summarizing conversations."
            assert _send(url, sid, "compaction", _wire_tools("summary"), system=compaction_prompt) == 0
            deadline = time.monotonic() + 5
            while sum(p.read_text().count(sid) for p in reports.glob("*/index.jsonl")) < 3:
                assert time.monotonic() < deadline, "scratch request logger did not flush its index"
                time.sleep(0.03)
        with _proxy(upstream, tmp_path, tmp_path / "empty-store", "upgrade", reports) as url:
            assert _send(url, sid, "first after upgrade", _wire_tools("new")) == 100
            assert _send(url, missing, "no surviving capture", _wire_tools("new")) == 0
            assert _send(url, missing, "still usable", _wire_tools("next")) == 100
        assert PREFIX + "old" in state.wire["first after upgrade"]
        assert PREFIX + "new" in state.wire["still usable"]


def test_real_cli_gets_tool_errors_and_continues(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(ROOT / "scripts"))
    import prefix_repro as driver
    from obs_agent.config import OBSConfig
    from obs_agent.hooks import HookState, create_hook_matchers

    monkeypatch.setattr(driver, "WORK_ROOT", tmp_path / "cli")
    log_dir = tmp_path / "proxy"
    monkeypatch.setenv("CACHE_PROXY_LOG_DIR", str(log_dir))
    monkeypatch.setenv("ANTHROPIC_API_KEY", "fixture")
    monkeypatch.delenv("ANTHROPIC_AUTH_TOKEN", raising=False)
    sid = str(uuid.uuid4())
    initial = [_mcp_tool("removed", "initial"), _mcp_tool("changed", "initial"),
               _mcp_tool("compatible", "initial")]
    current = [_mcp_tool("renamed", "current"), _mcp_tool("changed", "current", required=("q",)),
               _mcp_tool("compatible", "current", properties={"q": {"type": "string"}})]

    async def drive(url, upstream, state):
        args = SimpleNamespace(base_url=url, model=MODEL, cli_path=None)
        servers = {"cache_fixture": {"type": "http", "url": upstream + "/mcp"}}
        config = OBSConfig(vault_path=tmp_path / "cli" / "cwd")
        state.listing, state.resources = deepcopy(initial), True
        await driver._session(args, ["Start with the original list."], session_id=sid, mcp_servers=servers)
        state.listing, state.resources = deepcopy(current), False
        async with driver.ClaudeSDKClient(options=driver._options(
            args, resume=sid, mcp_servers=servers, hooks=create_hook_matchers(config, HookState()),
        )) as client:
            assert await driver._turn(client, "Exercise the stale tools.") == "done"
            state.lock_snapshot_db = log_dir / "remote-tools" / "snapshots.sqlite3"
            assert await driver._turn(client, "Check the stale tool under contention.") == "done"
            assert await driver._turn(client, "Continue after errors.") == "done"

    with _fixture_service() as (upstream, state), _proxy(upstream, tmp_path, log_dir, "cli") as url:
        asyncio.run(asyncio.wait_for(drive(url, upstream, state), 40))
    assert [r["name"] for r in state.calls] == ["compatible"]
    removed = state.results["toolu_fixture_removed"]
    changed = state.results["toolu_fixture_changed"]
    assert removed["is_error"] and PREFIX + "removed" in str(removed["content"])
    assert changed["is_error"] and "changed the arguments it accepts" in str(changed["content"])
    assert not state.results["toolu_fixture_compatible"].get("is_error")
    locked = state.results["toolu_fixture_locked"]
    assert locked["is_error"] and "Retry the call or use another tool" in str(locked["content"])
    opening = next(v for k, v in state.wire.items() if k.startswith("Start with the original list."))
    for name in ("ListMcpResourcesTool", "ReadMcpResourceTool"):
        result = state.results[f"toolu_fixture_{name}"]
        assert name in opening and result["is_error"] and "No such tool available" in str(result["content"])
    continued = next(v for k, v in state.wire.items() if k.endswith("Continue after errors."))
    assert state.wire["Exercise the stale tools."] == continued == opening
