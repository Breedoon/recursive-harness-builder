"""Live check that the CLI cap is a ceiling (ops-1028.3, replacing the vault-s40i5 valve check).

Cap 1 working agent; the valve wait is 5 s. Nothing but a direct human message and a child
whose parent waits on it goes over the cap, and that child only with enough memory
(Daniel 2026-12-09 00:18Z: "20 is a conservative limit"). Profile ``cli-cap-valve-open``
(floor 0 GiB): a plain start still waits for the slot, while a child its parent is blocked
on goes over the cap and finishes inside the parent's turn. Profile ``cli-cap-valve-shut``
(floor 99999 GiB): both wait for the slot.
"""

from __future__ import annotations

import json
import uuid

import pytest

pytestmark = [pytest.mark.suite("cli-cap-valve")]

_PROFILES = ("cli-cap-valve-open", "cli-cap-valve-shut")


def _log(lane, since: int = 0) -> str:
    """The lane log from character ``since`` on, so each case reads only its own lines."""
    text = (lane.lane_dir / "logs" / "telegram-prod.log").read_text(encoding="utf-8", errors="replace")
    return text[since:]


async def test_plain_start_never_goes_over_the_cap(lane):
    if lane.profile.name not in _PROFILES:
        pytest.skip("needs a cli-cap-valve-* profile")
    nonce = uuid.uuid4().hex[:6].upper()
    log_start = len(_log(lane))
    topic_a = await lane.new_topic()
    topic_b = await lane.new_topic()
    # A long model turn (no tool): integers stream for well over 30 s, far past the 5 s valve.
    sent_a = await lane.send(
        topic_a,
        "Write every integer from 1 through 6000, one number per line, with no other text. "
        "Do not abbreviate or omit numbers.",
    )
    start_a = await lane.wait("turn_start", match={"trigger_message_id": sent_a.message_id})
    sent_b = await lane.send(topic_b, f"Reply with exactly: B-{nonce}")
    end_a = await lane.wait("turn_end", match={"trigger_message_id": sent_a.message_id}, after=start_a, timeout=240)
    end_b = await lane.wait("turn_end", match={"trigger_message_id": sent_b.message_id}, after=start_a, timeout=240)
    assert end_b.get("failed") is False, end_b
    assert float(end_b["ts"]) > float(end_a["ts"]), "a plain start must wait for the slot, whatever the memory floor"
    log = _log(lane, log_start)
    assert "waits" in log, "the wait at the cap was not logged"
    assert "over the cap" not in log, "nothing in this case may be admitted over the cap"


async def test_child_of_a_blocked_parent_goes_over_the_cap_only_with_memory(lane):
    name = lane.profile.name
    if name not in _PROFILES:
        pytest.skip("needs a cli-cap-valve-* profile")
    nonce = uuid.uuid4().hex[:6].upper()
    log_start = len(_log(lane))
    topic = await lane.new_topic()
    ready = await lane.turn(topic, f"Reply with exactly READY-{nonce}; do not call tools.")
    assert ready.end.get("failed") is False, ready.end
    slug = f"cap-child-{nonce.lower()}"
    # No explicit agent_name: OBS derives it from the lineage, ending in this slug.
    launch = {"display_name": f"Cap child {nonce}", "fork": False, "inherit_schedules": "false",
              "prompt": f"Reply with exactly C-{nonce}; do not call tools."}
    output = {"task_id": "", "team_name": "", "agent_name": "<the agent_name AgentTask returned>",
              "block": "true", "timeout": "60000"}
    sent = await lane.send(
        topic,
        "Do exactly two tool calls and nothing else. First call `mcp__obs-agent__AgentTask` with these "
        f"exact arguments:\n{json.dumps(launch)}\nThen call `mcp__obs-agent__AgentTaskOutput` with these "
        f"arguments, putting in the agent_name that AgentTask returned:\n{json.dumps(output)}\nThen reply with DONE.",
    )
    start_p = await lane.wait("turn_start", match={"trigger_message_id": sent.message_id})
    end_p = await lane.wait("turn_end", match={"trigger_message_id": sent.message_id}, after=start_p, timeout=300)
    end_c = await lane.wait("turn_end", match=lambda e: str(e.get("agent_name") or "").endswith(slug),
                           after=start_p, timeout=300)
    assert end_p.get("failed") is False, end_p
    assert end_c.get("failed") is False, end_c
    log = _log(lane, log_start)
    if name == "cli-cap-valve-open":
        assert float(end_c["ts"]) < float(end_p["ts"]), "the waited-on child should run inside its parent's turn"
        assert "its parent waits on it" in log and "over the cap" in log, "over-cap admission not logged"
    else:
        assert float(end_c["ts"]) > float(end_p["ts"]), "memory floor not met: the child must wait for the slot"
        assert "memory is short" in log, "refused over-cap admission not logged"
