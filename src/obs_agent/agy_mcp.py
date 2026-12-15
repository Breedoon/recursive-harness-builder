"""OBS tools for an Antigravity agent: a stdio MCP server Antigravity starts per session (ops-826.4).

Each tool call is passed over OBS's control socket (``agent_tool``) to the agent's own OBS tool
handlers, bound to that agent's route, so a message is sent from the agent itself and launches,
schedules and inbox reads behave as for a Claude agent. Identity comes from the environment OBS
sets for this process: ``OBS_AGY_TEAM``, ``OBS_AGY_AGENT`` and ``OBS_AGY_TOOL_TOKEN`` (a per-connect
secret the bot checks). Speaks MCP JSON-RPC over NDJSON stdio; no SDK.

Run: ``python -m obs_agent.agy_mcp`` (started by Antigravity, never by hand).
"""
from __future__ import annotations

import json
import os
import sys
from typing import Any

from obs_agent.control import send_request

PROTOCOL = "2025-06-18"
_TIMEOUT = 1800.0  # AgentTaskOutput may block for a long time


def _identity() -> dict[str, str]:
    return {"team_name": os.environ.get("OBS_AGY_TEAM", ""), "agent_name": os.environ.get("OBS_AGY_AGENT", ""),
            "agent_token": os.environ.get("OBS_AGY_TOOL_TOKEN", "")}


def _caller() -> str:
    return "antigravity-tools"


def _tools() -> list[dict[str, Any]]:
    code, response = send_request("agent_tools", _caller(), _identity(), timeout=60)
    if code != 0:
        raise RuntimeError(response.get("error") or "OBS refused the tool list")
    return response.get("tools") or []


def _single_typed_properties(schema: dict[str, Any]) -> dict[str, Any]:
    """obs-126: the Claude route accepts a flag or a count as its type or as text (``["boolean", "string"]``,
    ``["integer", "string"]``), so callers that always sent text keep working. Antigravity gets the plain
    ``boolean``/``integer`` the tool offered it before, and OBS's handlers still accept text from it."""
    properties = schema.get("properties")
    if not isinstance(properties, dict):
        return schema
    changed: dict[str, Any] = {}
    for name, prop in properties.items():
        kind = prop.get("type") if isinstance(prop, dict) else None
        if isinstance(kind, list) and len(kind) == 2 and "string" in kind and ({"boolean", "integer"} & set(kind)):
            changed[name] = {**prop, "type": next(k for k in kind if k != "string")}
    if not changed:
        return schema
    return {**schema, "properties": {**properties, **changed}}


def tool_json_schema(input_schema: Any) -> dict[str, Any]:
    """An OBS tool's input schema as JSON Schema (ops-826.4.14). Several OBS tools declare a bare
    ``{param: {"type": ..., "description": ...}}`` mapping or the SDK's ``{param: python_type}`` form
    instead of an object schema; sent verbatim, Antigravity dropped CronCreate and stripped the other
    tools' parameters. Per-parameter schemas are kept as written (types and descriptions intact); a
    Python type maps as ``claude_agent_sdk`` maps it, and those parameters are required, as there."""
    if not isinstance(input_schema, dict):
        return {"type": "object", "properties": {}}
    if "type" in input_schema and "properties" in input_schema:
        return _single_typed_properties(input_schema)
    types = {str: "string", int: "integer", float: "number", bool: "boolean"}
    properties: dict[str, Any] = {}
    required = []
    for name, kind in input_schema.items():
        if isinstance(kind, dict):
            properties[name] = kind
        else:
            properties[name] = {"type": types.get(kind, "string") if isinstance(kind, type) else "string"}
            required.append(name)
    schema: dict[str, Any] = {"type": "object", "properties": properties}
    if required:
        schema["required"] = required
    return schema


def _call(name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    code, response = send_request("agent_tool", _caller(), {**_identity(), "tool": name, "input": arguments},
                                  timeout=_TIMEOUT)
    if code == 2 or ("content" not in response and not response.get("ok")):
        text = response.get("error") or "OBS could not run the tool"
        return {"content": [{"type": "text", "text": text}], "isError": True}
    content = [c for c in response.get("content") or [] if isinstance(c, dict)]
    return {"content": content or [{"type": "text", "text": ""}], "isError": not response.get("ok")}


def _reply(message_id: Any, result: Any = None, error: dict[str, Any] | None = None) -> None:
    out: dict[str, Any] = {"jsonrpc": "2.0", "id": message_id}
    if error is not None:
        out["error"] = error
    else:
        out["result"] = result
    sys.stdout.write(json.dumps(out) + "\n")
    sys.stdout.flush()


def handle(message: dict[str, Any]) -> None:
    method = message.get("method")
    message_id = message.get("id")
    if message_id is None:  # notifications (initialized, cancelled) need no answer
        return
    try:
        if method == "initialize":
            _reply(message_id, {"protocolVersion": (message.get("params") or {}).get("protocolVersion") or PROTOCOL,
                                "capabilities": {"tools": {"listChanged": False}},
                                "serverInfo": {"name": "obs", "version": "1"}})
        elif method == "tools/list":
            _reply(message_id, {"tools": _tools()})
        elif method == "tools/call":
            params = message.get("params") or {}
            _reply(message_id, _call(str(params.get("name") or ""), params.get("arguments") or {}))
        elif method == "ping":
            _reply(message_id, {})
        else:
            _reply(message_id, error={"code": -32601, "message": f"method {method} not offered"})
    except Exception as exc:
        _reply(message_id, error={"code": -32603, "message": f"{type(exc).__name__}: {exc}"})


def main() -> int:
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            message = json.loads(line)
        except ValueError:
            continue
        if isinstance(message, dict):
            handle(message)
    return 0


if __name__ == "__main__":
    sys.exit(main())
