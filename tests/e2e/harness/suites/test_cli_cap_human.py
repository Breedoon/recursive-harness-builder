"""P0 2026-12-03 live check: a direct human message never waits on the full live-CLI cap.

Run with the ``cli-cap-human`` profile (kill-on-idle, cap 1, the lane's test user listed in
OBS_DIRECT_HUMAN_USER_IDS, as Daniel is in production). Topic A is given a long model turn
(6000 integers); topic B gets a message while A works. With the cap full, B must start and
answer before A's turn ends, and OBS must log the bypass. Daniel 2026-12-03 14:36Z: "you were
not responding to me at all even though you were idle".
"""

from __future__ import annotations

import uuid

import pytest

pytestmark = [pytest.mark.suite("cli-cap-human")]


async def test_direct_human_message_bypasses_full_cap(lane):
    if lane.profile.name != "cli-cap-human":
        pytest.skip("needs the cli-cap-human profile (cap 1, test user is a direct human)")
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
    end_b = await lane.wait("turn_end", match={"trigger_message_id": sent_b.message_id}, after=start_a, timeout=180)
    end_a = await lane.wait("turn_end", match={"trigger_message_id": sent_a.message_id}, after=start_a, timeout=240)
    assert end_b.get("failed") is False, end_b
    assert float(end_b["ts"]) < float(end_a["ts"]), "B waited for A: the human message did not bypass the cap"
    replies = await lane.telegram.messages(topic_b, since=sent_b, from_bot=True)
    assert any(f"B-{nonce}" in (m.get("text") or "") for m in replies), replies
    log = (lane.lane_dir / "logs" / "telegram-prod.log").read_text(encoding="utf-8", errors="replace")
    assert "bypasses the cap" in log, "no cap bypass was logged"
