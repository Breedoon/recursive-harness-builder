"""obs-126 probe, run inside a lane: OBS's own MCP tool server, listed and called as the CLI would.

Prints JSON ``{"schemas": {tool: inputSchema}, "antigravity": {tool: the schema Antigravity is offered}, "calls": [{tool, args, is_error, text}]}``. Calls go
through the MCP server's own handlers, so the server's input validation runs first, then OBS's.
The cases arrive as argv[1] (a JSON list of [tool, arguments]); no transport is attached, so a call
whose arguments are fine ends at "this transport does not provide task orchestration".
"""

from __future__ import annotations

import asyncio
import json
import sys

from mcp import types

from obs_agent.agy_mcp import tool_json_schema
from obs_agent.config import OBSConfig
from obs_agent.tools import create_obs_tools


async def main() -> None:
    cases = json.loads(sys.argv[1])
    instance = create_obs_tools(OBSConfig.from_env(), lambda: None)["instance"]
    listed = await instance.request_handlers[types.ListToolsRequest](types.ListToolsRequest(method="tools/list"))
    calls = []
    for tool, arguments in cases:
        request = types.CallToolRequest(
            method="tools/call", params=types.CallToolRequestParams(name=tool, arguments=arguments))
        result = (await instance.request_handlers[types.CallToolRequest](request)).root
        calls.append({"tool": tool, "args": arguments, "is_error": bool(result.isError),
                      "text": "".join(c.text for c in result.content if getattr(c, "type", "") == "text")})
    schemas = {t.name: t.inputSchema for t in listed.root.tools}
    print(json.dumps({"schemas": schemas, "antigravity": {name: tool_json_schema(schema) for name, schema in schemas.items()},
                      "calls": calls}))


asyncio.run(main())
