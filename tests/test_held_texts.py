"""What the vault's try-first check holds back stays unsent, and nothing else does (vault-2792)."""
import asyncio
import hashlib
import json
import os
import re
import time
from unittest.mock import patch

import pytest

from obs_agent import held_texts
from obs_agent.runner import DoneEvent, StatusEvent, TextEvent, TurnEndEvent
from obs_agent.telegram import TelegramBot
from tests.test_telegram import _TEST_GAP, _make_context, _make_update, _state

ASK = "Please open\nhttps://g.co/verify/x on your iPhone."


@pytest.fixture
def drop(tmp_path, monkeypatch):
    (tmp_path / "drop").mkdir()
    monkeypatch.setattr(held_texts, "STATE", tmp_path)
    monkeypatch.setattr(held_texts, "_used", {})
    return tmp_path / "drop"


def refuse(folder, text, session="sid-1"):
    path = folder / hashlib.sha256(re.sub(r"\s+", "", text).encode()).hexdigest()
    path.write_text(json.dumps({"at": 1, "session": session}))
    return path


async def sent_for(config, events):
    bot = TelegramBot(config, fragment_gap=_TEST_GAP, enable_background_poller=False)
    out = []

    async def flush(*, turn_items, **kwargs):   # what goes to the outbox
        out.append(bot._render_turn_html(turn_items))
    bot._flush_turn = flush

    with patch("obs_agent.telegram.ConversationRunner") as runner:
        async def run(msg):
            _state(bot).session_manager.set_session_id("sid-1")
            for event in events:
                yield event
        runner.return_value.run = run
        runner.return_value.remaining_pending = []
        await bot.handle_message(_make_update("test"), _make_context())
        last = [e.text for e in events if isinstance(e, TextEvent)][-1].split("\n")[0]
        for _ in range(100):            # the run may outlive the handler
            if out and last in out[-1]:
                break
            await asyncio.sleep(0.05)
    return "\n".join(out)


def says(text, uuid, *more):
    return [TextEvent(text=text, role="assistant"), *more, TurnEndEvent(jsonl_uuid=uuid, message_role="assistant", has_text=True)]


def tool(uuid):
    """The CLI sends a reply's text and its tool call as two messages."""
    return [StatusEvent(type="tool_use", summary="Bash: do it"), TurnEndEvent(jsonl_uuid=uuid, message_role="assistant", has_text=False)]


@pytest.mark.asyncio
async def test_a_text_the_stop_hook_refused_is_not_sent(config, drop):
    refuse(drop, ASK)
    sent = await sent_for(config, [*says(ASK, "u1"), *tool("u2"), *says("Done it myself.", "u3"), DoneEvent()])
    assert "g.co" not in sent and "Done it myself." in sent and "Bash" in sent


@pytest.mark.asyncio
async def test_the_same_words_after_a_try_are_sent(config, drop):
    refuse(drop, ASK)
    sent = await sent_for(config, [*says(ASK, "u1"), *tool("u2"), *says(ASK, "u3"), *tool("u4"), *says("Rest.", "u5"), DoneEvent()])
    assert sent.count("g.co") == 1 and "Rest." in sent


@pytest.mark.asyncio
async def test_what_came_beside_a_refused_text_is_sent(config, drop):
    refuse(drop, ASK)
    note = StatusEvent(type="notification", summary="notification: X", messages=["DISK FULL"])
    sent = await sent_for(config, [*says(ASK, "u1", note), *says("Rest.", "u2"), DoneEvent()])
    assert "g.co" not in sent and "DISK FULL" in sent and "Rest." in sent


@pytest.mark.asyncio
async def test_other_intermediate_texts_are_sent(config, drop):
    sent = await sent_for(config, [*says("First part.", "u1"), *tool("u2"), *says("Second part.", "u3"), DoneEvent()])
    assert "First part." in sent and "Second part." in sent


@pytest.mark.asyncio
async def test_the_last_text_is_always_sent(config, drop):
    refuse(drop, ASK)
    assert "g.co" in await sent_for(config, [*says(ASK, "u1"), DoneEvent()])


def test_one_refusal_one_text(drop):
    path = refuse(drop, ASK)
    assert held_texts.refused(ASK + " ", "sid-1") and not held_texts.refused(ASK, "sid-1")
    os.utime(path, ns=(time.time_ns(), time.time_ns()))      # refused again
    assert held_texts.refused(ASK, None)


def test_not_another_sessions_nor_an_old_one(drop):
    path = refuse(drop, ASK)
    assert not held_texts.refused(ASK, "sid-2")
    os.utime(path, (time.time() - 3600,) * 2)
    assert not held_texts.refused(ASK, "sid-1")


@pytest.mark.parametrize("content", ["", "1", "{", "[]"])
def test_anything_unexpected_sends(drop, content):
    refuse(drop, ASK).write_text(content)
    assert not held_texts.refused(ASK, "sid-1") and not held_texts.refused("broken \ud83d emoji", "sid-1") and not held_texts.refused("", None)
