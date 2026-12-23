"""vault-s40i5 live check: a plain (non-AgentTask) route's CLI is killed as soon as the
route goes idle, and the next message resumes the same conversation from JSONL.

Run with the ``idle-reap`` profile (kill-on-idle, as in prod). Before vault-s40i5 a
trunk-like route kept its CLI forever; on 2026-12-02 158 such CLIs held 34 GiB before a
host OOM storm. Daniel 2026-12-02 13:12Z: kill on idle straight away, every agent kind.
"""

from __future__ import annotations

import asyncio
import time
import uuid

import pytest

pytestmark = [pytest.mark.suite("idle-reap")]


def _clis(procs: list[dict]) -> list[dict]:
    return [p for p in procs if p.get("args") and p["args"][0].endswith("/claude") and p.get("state") != "Z"]


async def test_idle_plain_route_cli_is_reaped_and_resumes(lane):
    if lane.profile.name != "idle-reap":
        pytest.skip("needs the idle-reap profile (kill on idle)")
    topic = await lane.new_topic()
    code = "C" + uuid.uuid4().hex[:6].upper()
    first = await lane.turn(topic, f"Remember the codeword {code}. Reply with exactly: NOTED")
    loop = asyncio.get_running_loop()
    deadline = loop.time() + max(0, 30 - (time.time() - first.end["ts"]))
    assert loop.time() < deadline, "first turn ended too long ago to verify the 30 s reap"
    while _clis(await lane.procs()):  # obs-e2e-lint: allow (process reaping emits no tap event)
        assert loop.time() < deadline, "idle route CLI was not killed within 30 s of its turn"
        await asyncio.sleep(1)  # obs-e2e-lint: allow (bounded reaping poll)
    assert loop.time() < deadline, "idle route CLI reap was observed after 30 s"
    await lane.wait("telegram_send", match=lambda e: e.get("topic_id") == topic.topic_id
                    and str(e.get("text_head") or "").strip().rstrip(".") == "NOTED", after=first.start, timeout=120)

    second = await lane.turn(topic, "What codeword did I ask you to remember? Reply with only the codeword.")
    await lane.wait("telegram_send", match=lambda e: e.get("topic_id") == topic.topic_id
                    and str(e.get("text_head") or "").strip().rstrip(".") == code, after=second.start, timeout=120)
    assert second.end.get("session_id") == first.end.get("session_id"), (first.end, second.end)
