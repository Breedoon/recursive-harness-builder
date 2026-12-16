"""obs-126: OBS's own MCP tools have real types, optional fields and errors that name the argument.

Two live checks on an isolated lane:
1. the tool server inside the lane, listed and called the way the CLI does (``tool_schema_probe.py``):
   the five tools that declared every field as required text now list as JSON Schema with real types;
   the shapes agents sent before (empty strings, numbers and flags as text) still reach the handler,
   typed values and omitted fields do too, and a bad value is refused with the argument's name;
2. a real model turn that issues those calls through the CLI and the MCP wire, with a schedule created
   and deleted on the way.
"""

from __future__ import annotations

import json
import uuid

import pytest

pytestmark = [pytest.mark.suite("tool-types")]

PYTHON = "/workspace/obs/.venv/bin/python"
TEAM = "2026-12-15-00-00-obs126-e2e"
AGENT = "0123456789-obs126-e2e"
UNAVAILABLE = "this transport does not provide task orchestration"  # reached the handler with good arguments
NOTEAM = "caller team context is unavailable"  # good arguments, but no team to infer in a bare tool server

# (tool, arguments, expected): "ok" reaches the handler; a string must appear in the refusal text.
CASES = [
    # What agents sent before: every field present, empty strings for the unused ones, text numbers and flags.
    ("AgentTaskOutput", {"task_id": "", "team_name": TEAM, "agent_name": AGENT, "block": "true", "timeout": "1000"}, "ok"),
    ("AgentTaskOutput", {"task_id": "", "team_name": "", "agent_name": AGENT, "block": "false", "timeout": "0"}, NOTEAM),
    ("AgentTaskStop", {"task_id": "", "team_name": TEAM, "agent_name": AGENT, "shell_id": ""}, "ok"),
    ("CronCreate", {"schedule_mode": "interval", "cron": "", "prompt": "e2e", "prompt_file": "", "interval_seconds": "3600",
                    "reset_session": "false", "description": "", "max_runs": "1", "from": "", "until": "", "inherit": "",
                    "run_mode": ""}, "ok"),
    ("CronCreate", {"schedule_mode": "cron", "cron": "0 9 * * *", "prompt": "e2e", "prompt_file": "", "interval_seconds": "",
                    "reset_session": "", "description": "", "max_runs": "", "from": "", "until": "", "inherit": "none",
                    "run_mode": ""}, "ok"),
    ("CronDelete", {"id": "abc123"}, "ok"),
    ("session_lineage", {"include_xml": "false"}, "no OBS bootstrap"),
    ("session_lineage", {"include_xml": ""}, "no OBS bootstrap"),
    # Typed values and omitted fields.
    ("AgentTaskOutput", {"agent_name": AGENT}, NOTEAM),
    ("AgentTaskOutput", {"agent_name": AGENT, "block": False, "timeout": 0}, NOTEAM),
    ("AgentTaskStop", {"agent_name": AGENT}, NOTEAM),
    ("CronCreate", {"prompt": "e2e", "interval_seconds": 3600}, "ok"),
    ("CronCreate", {"prompt": "e2e", "cron": "0 9 * * *", "reset_session": True, "max_runs": 3}, "ok"),
    ("session_lineage", {}, "no OBS bootstrap"),
    ("session_lineage", {"include_xml": True}, "no OBS bootstrap"),
    # Refusals name the argument.
    ("AgentTaskOutput", {}, "agent_name is required"),
    ("AgentTaskOutput", {"agent_name": AGENT, "timeout": "soon"}, "timeout must be a whole number"),
    ("AgentTaskOutput", {"agent_name": AGENT, "timeout": -5}, "timeout must be 0 or more"),
    ("AgentTaskOutput", {"agent_name": AGENT, "block": "maybe"}, "block must be true or false"),
    ("AgentTaskOutput", {"task_id": "x", "agent_name": AGENT}, "task_id cannot be combined"),
    ("AgentTaskStop", {"team_name": TEAM}, "agent_name is required"),
    ("AgentTaskStop", {"agent_name": "not-hashed"}, "agent_name must be a hash-prefixed"),
    ("CronCreate", {"prompt": "e2e"}, "schedule_mode"),
    ("CronCreate", {"prompt": "e2e", "interval_seconds": "soon"}, "interval_seconds must be a whole number"),
    ("CronCreate", {"prompt": "e2e", "interval_seconds": 60, "max_runs": 0}, "max_runs must be 1 or more"),
    ("CronCreate", {"prompt": "e2e", "cron": "0 9 * * *", "reset_session": "maybe"}, "reset_session must be true or false"),
    ("CronCreate", {"schedule_mode": "cron", "prompt": "e2e"}, "cron is required"),
    ("CronDelete", {"id": ""}, "id is required"),
    ("session_lineage", {"include_xml": "maybe"}, "include_xml must be true or false"),
    # The server's own type check still refuses a value of the wrong kind (a list is neither a number nor text).
    ("AgentTaskOutput", {"agent_name": AGENT, "timeout": [1]}, "validation"),
]

REQUIRED = {"AgentTaskOutput": [], "AgentTaskStop": [], "CronCreate": [], "CronDelete": ["id"], "session_lineage": []}
TYPES = {
    "AgentTaskOutput": {"block": ["boolean", "string"], "timeout": ["integer", "string"], "agent_name": "string"},
    "AgentTaskStop": {"agent_name": "string", "shell_id": "string"},
    "CronCreate": {"interval_seconds": ["integer", "string"], "max_runs": ["integer", "string"],
                   "reset_session": ["boolean", "string"], "prompt": "string"},
    "CronDelete": {"id": "string"},
    "session_lineage": {"include_xml": ["boolean", "string"]},
}


async def test_tool_server_lists_real_types_and_keeps_old_callers(lane):
    result = await lane.exec(PYTHON, "-m", "tests.e2e.harness.tool_schema_probe",
                             json.dumps([[tool, args] for tool, args, _ in CASES]),
                             env={"PYTHONPATH": f"{lane.info['code_dir']}/src"}, cwd=lane.info["code_dir"], timeout=120)
    assert result["rc"] == 0, {"rc": result["rc"], "stderr": (result.get("stderr") or "")[-1500:]}
    report = json.loads(result["stdout"].strip().splitlines()[-1])
    (lane.run_dir / "tests" / lane.name).mkdir(parents=True, exist_ok=True)
    (lane.run_dir / "tests" / lane.name / "tool-types.json").write_text(json.dumps(report, indent=2) + "\n")

    for tool, expected_required in REQUIRED.items():
        schema = report["schemas"][tool]
        assert schema["type"] == "object" and sorted(schema.get("required") or []) == expected_required, (tool, schema)
        for name, kind in TYPES[tool].items():
            assert schema["properties"][name]["type"] == kind, (tool, name, schema["properties"][name])

    # Antigravity is offered plain boolean and integer, as before this change, and nothing it lost in ops-826.4.14.
    for tool, kinds in TYPES.items():
        offered = report["antigravity"][tool]["properties"]
        for name, kind in kinds.items():
            plain = [k for k in kind if k != "string"][0] if isinstance(kind, list) else kind
            assert offered[name]["type"] == plain, (tool, name, offered[name])

    failures = []
    for (tool, args, expected), call in zip(CASES, report["calls"]):
        text = call["text"]
        if expected == "ok":
            good = UNAVAILABLE in text
        elif expected == "validation":
            good = call["is_error"] and "validation" in text.lower()
        else:
            good = expected in text
        if not good:
            failures.append({"tool": tool, "args": args, "expected": expected, "is_error": call["is_error"], "text": text[:300]})
    assert not failures, json.dumps(failures, indent=2)


def _tool_calls(lane, nonce: str) -> list[dict]:
    """Every obs-agent tool call in the lane's session files, with its result, in file order."""
    directory = lane.lane_dir / "home/.claude/projects/-workspace-runtime-git-obs-vault-active"
    calls: dict[str, dict] = {}
    for path in sorted(directory.glob("*.jsonl")):
        for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
            try:
                row = json.loads(line)
            except json.JSONDecodeError:
                continue
            content = (row.get("message") or {}).get("content")
            if not isinstance(content, list):
                continue
            for block in content:
                if not isinstance(block, dict):
                    continue
                if block.get("type") == "tool_use" and str(block.get("name", "")).startswith("mcp__obs-agent__"):
                    calls[block["id"]] = {"tool": block["name"].split("__", 2)[2], "input": block.get("input") or {}}
                elif block.get("type") == "tool_result" and block.get("tool_use_id") in calls:
                    body = block.get("content")
                    text = body if isinstance(body, str) else "".join(
                        part.get("text", "") for part in body or [] if isinstance(part, dict))
                    calls[block["tool_use_id"]].update(is_error=bool(block.get("is_error")), text=text)
    return list(calls.values())


async def test_model_issues_old_and_new_shapes_through_the_cli(lane):
    nonce = uuid.uuid4().hex[:6]
    topic = await lane.new_topic()
    ready = await lane.turn(topic, "Reply with exactly READY; do not call tools.")
    team = ready.end["team"]
    absent = f"{'0123456789'}-obs126-absent-{nonce}"
    steps = [
        ("CronCreate", {"schedule_mode": "interval", "cron": "", "prompt": f"e2e126 {nonce}", "prompt_file": "",
                        "interval_seconds": "86400", "reset_session": "false", "description": f"e2e126-{nonce}",
                        "max_runs": "1", "from": "", "until": "", "inherit": "", "run_mode": ""}),
        ("CronList", {}),
        ("AgentTaskOutput", {"agent_name": absent, "team_name": team, "block": False, "timeout": 0}),
        ("AgentTaskOutput", {"task_id": "", "team_name": "", "agent_name": absent, "block": "false", "timeout": "0"}),
        ("AgentTaskStop", {"agent_name": absent}),
        ("session_lineage", {"include_xml": "false"}),
        ("CronCreate", {"prompt": "e2e126 refused", "interval_seconds": "soon"}),
    ]
    listing = "\n".join(f"{i}. mcp__obs-agent__{tool} with exactly {json.dumps(args)}" for i, (tool, args) in enumerate(steps, 1))
    await lane.turn(topic, (
        "Isolated E2E fixture; no exploration. Make these tool calls one after another, in this order, each with exactly "
        "the JSON arguments shown (empty strings stay empty strings, text stays text, true/false stay JSON booleans). "
        "A failing call is expected for some; carry on regardless. After the last, call mcp__obs-agent__CronDelete with "
        f"the id that call 1 returned. Then reply DONE-{nonce}.\n{listing}"), timeout=300)

    calls = _tool_calls(lane, nonce)
    (lane.run_dir / "tests" / lane.name).mkdir(parents=True, exist_ok=True)
    (lane.run_dir / "tests" / lane.name / "tool-types-model.json").write_text(json.dumps(calls, indent=2) + "\n")

    def find(tool, **match):
        hits = [c for c in calls if c["tool"] == tool and all(c["input"].get(k) == v for k, v in match.items())]
        assert hits, (tool, match, [c for c in calls if c["tool"] == tool])
        return hits[-1]

    # A model may write a flag or a count as text where the schema also allows it, so the typed forms are
    # proved by the probe above; here only that each call reached its handler and the refusal names its argument.
    assert '"schedule"' in find("CronCreate", interval_seconds="86400")["text"]
    assert '"schedules"' in find("CronList")["text"]
    outputs = [c for c in calls if c["tool"] == "AgentTaskOutput"]
    assert len(outputs) == 2, outputs
    for call in outputs + [find("AgentTaskStop", agent_name=absent)]:
        assert "Cannot use" not in call["text"] and "validation" not in call["text"].lower(), call
        assert "No task found" in call["text"], call
    assert '"lineage"' in find("session_lineage", include_xml="false")["text"]
    refused = find("CronCreate", interval_seconds="soon")
    assert "Cannot use CronCreate: interval_seconds must be a whole number" in refused["text"], refused
    assert '"deleted": true' in find("CronDelete")["text"]
