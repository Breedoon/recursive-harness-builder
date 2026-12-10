"""ops-826.4.14: OBS tools reach Antigravity agents with full JSON Schema parameter lists."""
import json

from obs_agent.acp_client import ACP_OBS_TOOLS
from obs_agent.agy_mcp import tool_json_schema


def test_simplified_schema_converted_like_the_sdk():
    assert tool_json_schema({"id": str, "n": int, "x": float, "b": bool, "o": list}) == {
        "type": "object",
        "properties": {"id": {"type": "string"}, "n": {"type": "integer"}, "x": {"type": "number"},
                       "b": {"type": "boolean"}, "o": {"type": "string"}},
        "required": ["id", "n", "x", "b", "o"],
    }
    described = {"id": {"type": "string", "description": "schedule id"}, "n": {"type": "integer"}}
    assert tool_json_schema(described) == {"type": "object", "properties": described}
    full = {"type": "object", "properties": {"a": {"type": "string"}}, "required": []}
    assert tool_json_schema(full) is full
    assert tool_json_schema(None) == {"type": "object", "properties": {}}


def test_every_antigravity_tool_has_a_json_schema(config):
    from obs_agent.hooks import HookState
    from obs_agent.tools import create_obs_tools

    tools = {t.name: t for t in create_obs_tools(config, lambda: "sid", hook_state=HookState(), return_tools=True)}
    assert set(ACP_OBS_TOOLS) <= set(tools)
    for name in ACP_OBS_TOOLS:
        schema = tool_json_schema(tools[name].input_schema)
        wire = json.loads(json.dumps(schema))  # what crosses the control socket, with no default=str fallback
        assert wire["type"] == "object", name
        assert all(isinstance(p, dict) and "<class" not in json.dumps(p)
                   for p in wire["properties"].values()), name
    assert {"prompt", "schedule_mode", "cron", "interval_seconds", "max_runs"} <= set(
        tool_json_schema(tools["CronCreate"].input_schema)["properties"])
    assert {"agent_name", "team_name", "block"} <= set(tool_json_schema(tools["AgentTaskOutput"].input_schema)["properties"])
    assert "agent_name" in tool_json_schema(tools["AgentTaskStop"].input_schema)["properties"]
    assert "id" in tool_json_schema(tools["CronDelete"].input_schema)["properties"]
