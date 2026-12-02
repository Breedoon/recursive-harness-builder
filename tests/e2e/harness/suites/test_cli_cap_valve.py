"""vault-s40i5 live check of the over-cap valve, both branches.

Cap 1 working agent; a start that has waited 5 s may go over the cap only with enough
memory available (trunk 2026-12-02 14:07Z). Profile ``cli-cap-valve-open`` (floor 0 GiB):
B is admitted over the cap and finishes while A still works. Profile
``cli-cap-valve-shut`` (floor 99999 GiB): B keeps waiting until A's turn ends.
"""

from __future__ import annotations

import uuid

import pytest

pytestmark = [pytest.mark.suite("cli-cap-valve")]


async def test_over_cap_valve_follows_memory_floor(lane):
    name = lane.profile.name
    if name not in ("cli-cap-valve-open", "cli-cap-valve-shut"):
        pytest.skip("needs a cli-cap-valve-* profile")
    nonce = uuid.uuid4().hex[:6].upper()
    topic_a = await lane.new_topic()
    topic_b = await lane.new_topic()
    # A long model turn (no tool), as in the /stop smoke: integers stream for well over 30 s.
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
    log = (lane.lane_dir / "logs" / "telegram-prod.log").read_text(encoding="utf-8", errors="replace")
    if name == "cli-cap-valve-open":
        assert float(end_b["ts"]) < float(end_a["ts"]), "valve open: B should finish while A still works"
        assert "admitting route=" in log and "over the cap" in log, "over-cap admission not logged"
    else:
        assert float(end_b["ts"]) > float(end_a["ts"]), "valve shut: B must wait for A"
        assert "keeps waiting" in log, "refused over-cap admission not logged"
