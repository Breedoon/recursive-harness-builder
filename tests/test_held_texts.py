"""What the vault's try-first check holds back stays unsent, and nothing else does (vault-2792)."""
import asyncio
import hashlib
import re
from unittest.mock import patch

import pytest

from obs_agent import held_texts
from obs_agent.runner import DoneEvent, StatusEvent, TextEvent, TurnEndEvent
from obs_agent.telegram import TelegramBot
from tests.test_telegram import _TEST_GAP, _make_context, _make_update, _state

ASK = "Please open\nhttps://g.co/verify/x on your iPhone."


@pytest.fixture
def check(tmp_path, monkeypatch):
    (tmp_path / "drop").mkdir()
    script = tmp_path / "try-first"
    monkeypatch.setattr(held_texts, "STATE", tmp_path)
    monkeypatch.setattr(held_texts, "CHECK", str(script))

    def answers(body):
        script.write_text(f"#!/bin/sh\ncat > {tmp_path}/got; echo \"$@ $CLAUDE_CODE_AGENT_NAME\" > {tmp_path}/args; {body}\n")
        script.chmod(0o755)
    answers("exit 0")
    return tmp_path, answers


def refuse(folder, text):
    (folder / "drop" / hashlib.sha256(re.sub(r"\s+", "", text).encode()).hexdigest()).write_text("1")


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


def tool():
    return StatusEvent(type="tool_use", summary="Bash: do it")


@pytest.mark.asyncio
async def test_a_text_the_stop_hook_refused_is_not_sent(config, check):
    refuse(check[0], ASK)
    sent = await sent_for(config, [*says(ASK, "u1"), *says("Done it myself.", "u2"), DoneEvent()])
    assert "g.co" not in sent and "Done it myself." in sent


@pytest.mark.asyncio
async def test_other_intermediate_texts_are_sent(config, check):
    sent = await sent_for(config, [*says("First part.", "u1"), *says("Second part.", "u2"), DoneEvent()])
    assert "First part." in sent and "Second part." in sent


@pytest.mark.asyncio
async def test_the_last_text_is_always_sent(config, check):
    refuse(check[0], ASK)
    assert "g.co" in await sent_for(config, [*says(ASK, "u1"), DoneEvent()])


@pytest.mark.asyncio
@pytest.mark.parametrize("answer,goes", [("exit 3", False), ("exit 0", True), ("exit 1", True), ("sleep 5", True)])
async def test_a_text_with_a_tool_call_is_asked_about(config, check, monkeypatch, answer, goes):
    monkeypatch.setattr(held_texts, "WAIT_SECONDS", 0.5)
    check[1](answer)
    sent = await sent_for(config, [*says(ASK, "u1", tool()), *says("Done.", "u2"), DoneEvent()])
    assert ("g.co" in sent) is goes and "Done." in sent and "Bash" in sent
    assert (check[0] / "got").read_text() == ASK and "--session sid-1" in (check[0] / "args").read_text()


@pytest.mark.asyncio
async def test_a_local_agents_text_is_not_asked_about(config, check, monkeypatch):
    check[1]("exit 3")
    monkeypatch.setattr(TelegramBot, "_r38_route_is_local", lambda self, route: True)
    assert "g.co" in await sent_for(config, [*says(ASK, "u1", tool()), DoneEvent()])


@pytest.mark.asyncio
async def test_without_the_check_everything_is_sent(config, check, monkeypatch):
    monkeypatch.setattr(held_texts, "CHECK", "/nowhere/try-first")
    assert "g.co" in await sent_for(config, [*says(ASK, "u1", tool()), DoneEvent()])
