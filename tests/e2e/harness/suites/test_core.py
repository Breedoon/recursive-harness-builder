"""The new core (obs-137.4) inside OBS: talking, OBS's own tools, stop, a restart mid-turn, a fork and a child.

Answers are awaited in Telegram itself: OBS delivers them through its outbox, after ``turn_end``.
"""

from __future__ import annotations

import asyncio
import uuid

import pytest

pytestmark = [pytest.mark.suite("core"), pytest.mark.needs(all_lanes=True)]


def _nonce() -> str:
    return uuid.uuid4().hex[:8].upper()


async def _seen(lane, topic, wanted: str, since, seconds: float = 90) -> str:
    text = ""
    for _ in range(int(seconds)):
        messages = await lane.telegram.messages(topic, since=since, from_bot=True)
        text = "\n".join(m.get("text") or "" for m in messages)
        if wanted in text:
            return text
        await asyncio.sleep(1)  # obs-e2e-lint: allow (Telegram readback has no event)
    raise AssertionError(f"{wanted!r} never arrived; last: {text[-600:]!r}")


async def _say(lane, topic, text: str, wanted: str, seconds: float = 90):
    turn = await lane.turn(topic, text)
    await _seen(lane, topic, wanted, turn.sent, seconds)
    return turn


async def _until_tool(lane, session_id: str, after, name: str = "Bash"):
    async with asyncio.timeout(90):
        while True:
            row = await lane.wait("jsonl_append", match={"session_id": session_id, "type": "assistant"}, after=after)
            blocks = (row["row"].get("message") or {}).get("content") or []
            if any(isinstance(b, dict) and b.get("type") == "tool_use" and b.get("name") == name for b in blocks):
                return row
            after = row


def _core_ran(lane, turn) -> None:
    assert "core" in (turn.end.get("cli_path") or ""), turn.end


async def test_talk_and_tools(lane):
    topic, n = await lane.new_topic(), _nonce()
    first = await _say(lane, topic, f"Reply with exactly: PONG-{n}", f"PONG-{n}")
    _core_ran(lane, first)
    second = await _say(lane, topic, f"Run `echo {n} | rev` in Bash and reply with exactly what it printed.", n[::-1])
    assert second.end.get("session_id") == first.end.get("session_id")
    lineage = await _say(lane, topic, "Call the session_lineage tool of obs-agent. Reply with the agent_name it gives, and then the word LINEAGE.", "LINEAGE")
    _core_ran(lane, lineage)


async def test_stop(lane):
    topic, n = await lane.new_topic(), _nonce()
    first = await _say(lane, topic, f"Reply with exactly: READY-{n}", f"READY-{n}")
    sent = await lane.send(topic, "Run `sleep 300` in Bash with a timeout of 400000. Then reply DONE.")
    start = await lane.wait("turn_start", match={"trigger_message_id": sent.message_id})
    row = await _until_tool(lane, first.end["session_id"], float(start["ts"]))
    await lane.command(topic, "/stop")
    end = await lane.wait("turn_end", match={"trigger_message_id": sent.message_id}, after=start)
    cleanup = await lane.wait("stop_cleanup", agent=topic, after=start)
    assert float(end["ts"]) - float(row["ts"]) < 15, (row["ts"], end)
    assert not [p for p in await lane.procs() if "sleep 300" in str(p.get("cmd") or p.get("argv") or p)], cleanup
    await _say(lane, topic, f"What command did I ask you to run just now? Reply with the command, then AFTER-{n}.", f"AFTER-{n}")


async def test_restart_mid_turn(lane):
    topic, n = await lane.new_topic(), _nonce()
    first = await _say(lane, topic, f"Remember the word {n}. Reply with exactly: NOTED-{n}", f"NOTED-{n}")
    sent = await lane.send(topic, f"Run `sleep 45; echo over` in Bash. When you know how it ended, reply with the word I told you to remember, written twice with a plus between.")
    start = await lane.wait("turn_start", match={"trigger_message_id": sent.message_id})
    await _until_tool(lane, first.end["session_id"], float(start["ts"]))
    await lane.restart_obs("maintenance")
    await _seen(lane, topic, f"{n}+{n}", sent, 180)
    await _say(lane, topic, f"Reply with exactly: STILL-{n}", f"STILL-{n}", 120)


async def test_fork_and_child(lane):
    topic, n = await lane.new_topic(), _nonce()
    first = await _say(lane, topic, f"Remember this codeword for later: K{n}. Reply with exactly: NOTED", "NOTED")
    mark = lane.events.mark()
    await lane.command(topic, "/fork")
    child = await lane.wait("telegram_send", after=mark,
                            match=lambda e: e.get("chat_id") == topic.chat_id and e.get("topic_id") not in (None, topic.topic_id))
    answer = await _say(lane, int(child["topic_id"]), "What is the codeword? Reply with only the codeword.", f"K{n}")
    assert answer.end.get("session_id") not in (None, first.end.get("session_id"))
    _core_ran(lane, answer)
    await _say(lane, topic, f"Use the AgentTask tool of obs-agent with fork=true, display_name 'helper' and the prompt "
               f"'Reply with only the codeword, backwards'. After that reply LAUNCHED-{n} and end your turn.", f"LAUNCHED-{n}", 120)
    done = await lane.wait("telegram_send", after=mark, timeout=150,
                           match=lambda e: e.get("chat_id") == topic.chat_id
                           and e.get("topic_id") not in (None, topic.topic_id, int(child["topic_id"])))
    await _seen(lane, int(done["topic_id"]), n[::-1], 0, 150)
    # A fork taken mid-turn must not do its parent's work again.
    lane.assert_none("telegram_send", after=done, match=lambda e: e.get("chat_id") == topic.chat_id
                     and e.get("topic_id") not in (None, topic.topic_id, int(child["topic_id"]), int(done["topic_id"])))
