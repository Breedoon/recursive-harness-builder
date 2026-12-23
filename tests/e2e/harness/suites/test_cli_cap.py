"""vault-s40i5 live check: the cap on working agents makes a new start wait, not fail.

Run with the ``cli-cap`` profile (kill-on-idle, cap 1). Topic A is given a long model
turn (6000 integers); topic B gets a message while A works. B must wait for A's turn to
end (OBS logs "[cli_cap] ... waits"), then answer normally. Daniel 2026-12-02: "20 agents
... at once", the limit counting active agents only.
"""

from __future__ import annotations

import uuid

import pytest

pytestmark = [pytest.mark.suite("cli-cap")]


async def test_start_waits_while_cap_is_full_then_runs(lane):
    if lane.profile.name != "cli-cap":
        pytest.skip("needs the cli-cap profile (cap 1)")
    nonce = uuid.uuid4().hex[:6].upper()
    topic_a = await lane.new_topic()
    topic_b = await lane.new_topic()
    sent_a = await lane.send(
        topic_a,
        "Write every integer from 1 through 6000, one number per line, with no other text. "
        "Do not abbreviate or omit numbers.",
    )
    start_a = await lane.wait("turn_start", match={"trigger_message_id": sent_a.message_id})
    sent_b = await lane.send(topic_b, f"Reply with exactly: B-{nonce}")
    end_a = await lane.wait("turn_end", match={"trigger_message_id": sent_a.message_id}, after=start_a, timeout=180)
    end_b = await lane.wait("turn_end", match={"trigger_message_id": sent_b.message_id}, after=start_a, timeout=180)
    assert end_b.get("failed") is False, end_b
    assert float(end_b["ts"]) > float(end_a["ts"]), "B finished before A: the cap did not hold"
    await lane.wait("telegram_send", match=lambda e: e.get("topic_id") == topic_b.topic_id
                    and f"B-{nonce}" in str(e.get("text_head") or ""), after=start_a, timeout=120)
    log = (lane.lane_dir / "logs" / "telegram-prod.log").read_text(encoding="utf-8", errors="replace")
    assert "[cli_cap]" in log and "waits" in log, "no cap wait was logged"
