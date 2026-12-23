"""Consecutive tool calls in one run share a Telegram message (Daniel 2026-12-22 21:45Z:
"consequtive only when they're in same actual turn, differnt turns stay differnt")."""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import obs_agent.telegram as tg
from obs_agent.events import StatusEvent
from obs_agent.runner import DoneEvent, TextEvent, TurnEndEvent
from obs_agent.telegram import TelegramBot, TelegramRoute

from tests.test_telegram import _TEST_GAP, _make_context, _make_update


def _tool(summary):
    return StatusEvent(type="tool_use", summary=summary)


def _end(uuid):
    return TurnEndEvent(jsonl_uuid=uuid, message_role="assistant", has_text=False)


async def _run(config, runs, *, pause=None):
    """Drive handle_message once per list in `runs`; return the texts sent, in order."""
    bot = TelegramBot(config, fragment_gap=_TEST_GAP, enable_background_poller=False)
    sent = []

    async def flush(*, turn_items, **kwargs):
        sent.append(" | ".join(getattr(i, "summary", None) or getattr(i, "text", "") for i in turn_items))

    bot._flush_turn = flush

    with patch("obs_agent.telegram.ConversationRunner") as runner:
        inst = runner.return_value
        inst.remaining_pending = []
        for n, events in enumerate(runs, start=1):
            async def mock_run(msg, events=events):
                bot._get_state(TelegramRoute(chat_id=67890, thread_id=None)).session_manager.set_session_id("sid-1")
                for e in events:
                    if e == "PAUSE":
                        await asyncio.sleep(pause)
                        continue
                    yield e

            inst.run = mock_run
            ctx = _make_context()
            await bot.handle_message(_make_update(f"go {n}", message_id=n), ctx)
            await asyncio.sleep(0.3)
    return sent


async def test_consecutive_tool_turns_in_one_run_share_one_message(config):
    sent = await _run(config, [[
        _tool("Bash: ls"), _end("u1"),
        _tool("Read: a.md"), _end("u2"),
        _tool("Bash: pwd"), _end("u3"),
        TextEvent(text="the answer"), TurnEndEvent(jsonl_uuid="u4", message_role="assistant", has_text=True),
        DoneEvent(),
    ]])
    tools = [s for s in sent if "Bash" in s or "Read" in s]
    assert len(tools) == 1, sent
    assert "ls" in tools[0] and "a.md" in tools[0] and "pwd" in tools[0]
    assert sent.index(tools[0]) < next(i for i, s in enumerate(sent) if "the answer" in s)


async def test_interim_text_opens_a_new_group(config):
    sent = await _run(config, [[
        _tool("Bash: ls"), _end("u1"),
        TextEvent(text="Looking at the logs next."), _tool("Read: log"), _end("u2"),
        _tool("Bash: tail"), _end("u3"),
        TextEvent(text="the answer"), TurnEndEvent(jsonl_uuid="u4", message_role="assistant", has_text=True),
        DoneEvent(),
    ]])
    tools = [s for s in sent if "Bash" in s or "Read" in s]
    assert len(tools) == 2, sent
    assert "ls" in tools[0] and "Looking" not in tools[0]
    assert "Looking" in tools[1] and "log" in tools[1] and "tail" in tools[1]


async def test_different_runs_stay_different(config):
    sent = await _run(config, [
        [_tool("Bash: one"), _end("u1"), TextEvent(text="answer 1"),
         TurnEndEvent(jsonl_uuid="u2", message_role="assistant", has_text=True), DoneEvent()],
        [_tool("Bash: two"), _end("u3"), TextEvent(text="answer 2"),
         TurnEndEvent(jsonl_uuid="u4", message_role="assistant", has_text=True), DoneEvent()],
    ])
    tools = [s for s in sent if "Bash" in s]
    assert len(tools) == 2 and "one" in tools[0] and "two" in tools[1], sent


async def test_run_ending_on_tools_still_sends_them(config):
    sent = await _run(config, [[_tool("Bash: ls"), _end("u1"), _tool("Bash: pwd"), _end("u2"), DoneEvent()]])
    tools = [s for s in sent if "Bash" in s]
    assert len(tools) == 1 and "ls" in tools[0] and "pwd" in tools[0], sent


async def test_a_long_quiet_stretch_shows_progress(config, monkeypatch):
    monkeypatch.setattr(tg, "_TOOL_GROUP_HOLD_SECONDS", 0.2)
    sent = await _run(config, [[
        _tool("Bash: ls"), _end("u1"), "PAUSE",
        _tool("Bash: pwd"), _end("u2"),
        TextEvent(text="the answer"), TurnEndEvent(jsonl_uuid="u3", message_role="assistant", has_text=True),
        DoneEvent(),
    ]], pause=0.6)
    tools = [s for s in sent if "Bash" in s]
    assert len(tools) == 2 and "ls" in tools[0] and "pwd" in tools[1], sent


async def test_thinking_lines_between_tool_calls_join_the_group(config):
    think = StatusEvent(type="thinking", summary="thinking...")
    sent = await _run(config, [[
        think, _end("u0"), _tool("Bash: ls"), _end("u1"),
        think, _end("u2"), _tool("Bash: pwd"), _end("u3"),
        think, _end("u4"),
        TextEvent(text="the answer"), TurnEndEvent(jsonl_uuid="u5", message_role="assistant", has_text=True),
        DoneEvent(),
    ]])
    tools = [s for s in sent if "Bash" in s]
    assert len(tools) == 1 and "ls" in tools[0] and "pwd" in tools[0], sent
    assert sent[-1] == "the answer" and len(sent) == 2, sent
