"""vault-s40i5 live check: a plain (non-AgentTask) route's idle CLI is reaped, and the
next message resumes the same conversation.

Run with the ``idle-reap`` profile (60 s idle eviction). Before vault-s40i5 a trunk-like
route kept its CLI forever; on 2026-12-02 158 such CLIs held 34 GiB before a host OOM storm.
"""

from __future__ import annotations

import asyncio
import uuid

import pytest

pytestmark = [pytest.mark.suite("idle-reap")]


def _clis(procs: list[dict]) -> list[dict]:
    return [p for p in procs if p.get("args") and p["args"][0].endswith("/claude") and p.get("state") != "Z"]


async def test_idle_plain_route_cli_is_reaped_and_resumes(lane):
    if lane.profile.name != "idle-reap":
        pytest.skip("needs the idle-reap profile (60 s eviction)")
    topic = await lane.new_topic()
    code = "C" + uuid.uuid4().hex[:6].upper()
    first = await lane.turn(topic, f"Remember the codeword {code}. Reply with exactly: NOTED")
    assert "NOTED" in first.text, first.messages
    assert _clis(await lane.procs()), "no CLI alive right after the turn"

    loop = asyncio.get_running_loop()
    deadline = loop.time() + 240  # 60 s threshold + 60 s sweep interval + slack
    while _clis(await lane.procs()):  # obs-e2e-lint: allow (process reaping emits no tap event)
        assert loop.time() < deadline, "idle route CLI was never reaped"
        await asyncio.sleep(5)  # obs-e2e-lint: allow (bounded reaping poll)

    second = await lane.turn(topic, "What codeword did I ask you to remember? Reply with only the codeword.")
    assert code in second.text, second.messages
    assert second.end.get("session_id") == first.end.get("session_id"), (first.end, second.end)
