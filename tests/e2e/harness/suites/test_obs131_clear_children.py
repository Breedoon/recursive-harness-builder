"""obs-131: /clear resets only its own topic, including across restart."""

import json
import uuid

import pytest

pytestmark = [pytest.mark.suite("obs131-clear")]


@pytest.mark.parametrize("restart", [False, True])
async def test_clear_preserves_child_and_queued_message(lane, restart):
    nonce = uuid.uuid4().hex[:8].upper()
    topic = await lane.new_topic()
    parent_turn = await lane.turn(topic, f"Reply exactly PARENT-{nonce}; do not call tools.")
    team, parent = parent_turn.end["team"], parent_turn.end["agent_name"]
    mark = lane.events.mark()
    launched = await lane.control(
        "--json", "--as", "obs131-test", "launch", "--parent-team", team, "--parent", parent,
        "--name", f"Clear child {nonce}", "--fresh", "--prompt",
        "Write every integer from 1 through 6000, one number per line, with no other text. "
        "Do not abbreviate or omit numbers. If you receive a later message, follow it.",
    )
    assert launched["rc"] == 0, launched
    data = json.loads(launched["stdout"])
    assert data["ok"], data
    fields = {k.strip(): v.strip() for line in data["text"].splitlines()
              for k, sep, v in [line.partition(":")] if sep}
    child = fields["agent_name"]
    start = await lane.wait("turn_start", agent=child, after=mark, timeout=180)
    queued = await lane.control(
        "--json", "--as", "obs131-test", "message", "--team", team, "--to", child,
        "--text", f"Reply exactly CHILD-QUEUED-{nonce}, then end your turn.",
    )
    assert queued["rc"] == 0 and json.loads(queued["stdout"]).get("ok"), queued
    await lane.wait("inbox_delivered", agent=child, match={"mode": "queued"}, after=start, timeout=120)
    await lane.command(topic, "/clear")
    cleared = await lane.wait(
        "telegram_send", agent=parent,
        match=lambda e: "session cleared" in str(e.get("text_head") or ""), after=start, timeout=120,
    )
    if restart:
        await lane.restart_obs("maintenance")
    end = await lane.wait("turn_end", agent=child, after=cleared, timeout=360)
    assert not end.get("failed"), end
    reply = await lane.wait(
        "telegram_send", agent=child,
        match=lambda e: str(e.get("text_head") or "").strip() == f"CHILD-QUEUED-{nonce}",
        after=cleared, timeout=360,
    )
    assert reply
    lane.assert_none("turn_start", agent=parent, after=cleared, before=reply)
