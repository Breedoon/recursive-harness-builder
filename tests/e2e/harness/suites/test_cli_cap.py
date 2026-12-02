"""vault-s40i5 live check: the live-CLI cap holds and a capped-out route still resumes.

Run with the ``cli-cap`` profile (cap 2, no age eviction). Three topics each take a turn;
at no point after a turn are more than two CLIs alive, and the first topic, whose CLI
the cap closed, still answers from the same session.
"""

from __future__ import annotations

import uuid

import pytest

pytestmark = [pytest.mark.suite("cli-cap")]


def _clis(procs: list[dict]) -> list[dict]:
    return [p for p in procs if p.get("args") and p["args"][0].endswith("/claude") and p.get("state") != "Z"]


async def test_live_cli_cap_holds_and_closed_route_resumes(lane):
    if lane.profile.name != "cli-cap":
        pytest.skip("needs the cli-cap profile (cap 2)")
    code = "K" + uuid.uuid4().hex[:6].upper()
    topics, firsts = [], []
    for index in range(3):
        topic = await lane.new_topic()
        text = f"Remember the codeword {code}. Reply with exactly: NOTED" if index == 0 else "Reply with exactly: NOTED"
        turn = await lane.turn(topic, text)
        assert "NOTED" in turn.text, turn.messages
        topics.append(topic)
        firsts.append(turn)
        alive = _clis(await lane.procs())
        assert len(alive) <= 2, [p["args"][:1] for p in alive]

    again = await lane.turn(topics[0], "What codeword did I ask you to remember? Reply with only the codeword.")
    assert code in again.text, again.messages
    assert again.end.get("session_id") == firsts[0].end.get("session_id"), (firsts[0].end, again.end)
    assert len(_clis(await lane.procs())) <= 2
