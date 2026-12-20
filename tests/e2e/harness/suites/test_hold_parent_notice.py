"""obs-127: a child launched with hold_parent_notice does not wake its parent while it only waits
on its own helper; the parent is woken once, when the child has finished.

Live, on an isolated lane, through real model turns:
- a parent launches a child (AgentTask, from the model) that launches a slow helper and ends its
  turn waiting on it; the helper finishes; the helper's notice wakes the child, which finishes.
- With ``hold_parent_notice: true`` the parent has exactly one turn in between (the child's
  interim "went idle" notice is held and arrives with the final result in that one turn).
- Without it (control, today's behaviour) the parent is woken twice.
The run on code without obs-127 must fail the hold case (the flag is dropped by the MCP layer).
"""

from __future__ import annotations

import json
import uuid

import pytest

pytestmark = [pytest.mark.suite("hold-parent-notice")]

_TIMEOUT = 420


def _log(lane, since: int = 0) -> str:
    text = (lane.lane_dir / "logs" / "telegram-prod.log").read_text(encoding="utf-8", errors="replace")
    return text[since:]


def _slug(text: str) -> str:
    return "-".join(text.lower().split())


async def _run_case(lane, *, hold: bool) -> dict:
    nonce = uuid.uuid4().hex[:6].upper()
    child_name = f"Hold child {nonce}"
    helper_name = f"Slow helper {nonce}"
    log_start = len(_log(lane))
    topic = await lane.new_topic()
    ready = await lane.turn(topic, f"Reply with exactly READY-{nonce}; do not call tools.")
    assert ready.end.get("failed") is False, ready.end
    parent_topic = ready.start.get("topic_id")

    helper_launch = {
        "display_name": helper_name, "fork": False, "inherit_schedules": "false",
        # A long model turn without tools, so the helper is still working when the child's first turn ends.
        "prompt": "Write every integer from 1 through 2500, one number per line, with no other text. "
                  "Do not abbreviate or omit numbers. Do not call any tool.",
    }
    child_prompt = (
        "Isolated E2E fixture; no exploration, registration or other tools. First call "
        f"`mcp__obs-agent__AgentTask` exactly once with these exact arguments:\n{json.dumps(helper_launch)}\n"
        f"Then reply with exactly WAITING-{nonce} and end your turn at once: do not wait for the helper, "
        "do not call AgentTaskOutput or any other tool. Later a notice will tell you the helper finished; "
        f"when it arrives, reply with exactly DONE-{nonce} and end your turn without calling any tool."
    )
    child_launch = {"display_name": child_name, "fork": False, "inherit_schedules": "false", "prompt": child_prompt}
    if hold:
        child_launch["hold_parent_notice"] = True
    launched = await lane.turn(
        topic,
        "Call the `mcp__obs-agent__AgentTask` tool exactly once with these exact arguments, then reply "
        f"LAUNCHED and end your turn; do not use any other tool.\n{json.dumps(child_launch)}\n"
        "Whenever a notice about that child arrives later, reply with exactly NOTED and end your turn "
        "without calling any tool.",
        timeout=_TIMEOUT,
    )
    assert launched.end.get("failed") is False, launched.end

    child_slug, helper_slug = _slug(child_name), _slug(helper_name)
    child_first = await lane.wait("turn_end", match=lambda e: str(e.get("agent_name") or "").endswith(child_slug),
                                  after=launched.start, timeout=_TIMEOUT)
    helper_end = await lane.wait("turn_end", match=lambda e: str(e.get("agent_name") or "").endswith(helper_slug),
                                 after=launched.start, timeout=_TIMEOUT)
    assert float(helper_end["ts"]) > float(child_first["ts"]), "fixture: the helper must outlast the child's first turn"
    child_final = await lane.wait("turn_end", match=lambda e: str(e.get("agent_name") or "").endswith(child_slug),
                                  after=helper_end, timeout=_TIMEOUT)
    assert child_final.get("failed") is False, child_final
    # The parent is woken by the final result at the latest; let that turn finish.
    last_parent_start = await lane.wait("turn_start", match={"topic_id": parent_topic}, after=child_final,
                                        timeout=_TIMEOUT)
    await lane.wait("turn_end", match={"topic_id": parent_topic}, after=last_parent_start, timeout=_TIMEOUT)
    # A closing probe bounds the window: every parent turn between LAUNCHED and the probe is a wake.
    probe = await lane.turn(topic, f"Reply with exactly END-{nonce}; do not call tools.", timeout=_TIMEOUT)
    wakes = [e for e in lane.find("turn_start", match={"topic_id": parent_topic}, after=launched.end)
             if e["_index"] < probe.start["_index"]]
    log = _log(lane, log_start)
    return {"wakes": wakes, "log": log, "child_first": child_first, "child_final": child_final}


async def test_held_child_wakes_its_parent_once(lane):
    result = await _run_case(lane, hold=True)
    assert len(result["wakes"]) == 1, (
        f"the parent should be woken once (final result), was woken {len(result['wakes'])} times"
    )
    assert float(result["wakes"][0]["ts"]) > float(result["child_final"]["ts"]) - 1, (
        "the parent's only wake must come with the child's final result, not its interim idle notice"
    )
    assert "held idle notice while the child waits on its helpers" in result["log"], "the hold was not logged"


async def test_without_hold_the_parent_is_woken_by_the_interim_notice_too(lane):
    result = await _run_case(lane, hold=False)
    assert len(result["wakes"]) == 2, f"control: expected the interim and the final wake, saw {len(result['wakes'])}"
    assert "held idle notice" not in result["log"]
