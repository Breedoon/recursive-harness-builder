"""obs-89: the Telegram bot posts one fleet-down line and one recovery line, and un-suppresses on recovery.

Real ``handle_message`` -> ``_run_and_send`` with a runner that raises; mock Telegram bot, no network.
"""
import asyncio
import itertools
import json
from unittest.mock import patch

import pytest

from obs_agent.runner import DoneEvent, TextEvent, TurnEndEvent
from obs_agent.telegram import TelegramBot, TelegramRoute

from tests.test_telegram import _TEST_GAP, _make_context, _make_update

PRINCIPAL = 227177188
_message_ids = itertools.count(1000)  # Telegram messages are de-duplicated by (chat, message id)


@pytest.fixture
def fleet_env(monkeypatch, tmp_path):
    monkeypatch.setenv("OBS_FLEET_HEALTH_FILE", str(tmp_path / "fleet-health.json"))
    monkeypatch.delenv("OBS_FLEET_DOWN_CHAT_ID")
    return tmp_path / "fleet-health.json"


def _runner(fail: bool):
    async def run(msg):
        if fail:
            raise PermissionError(13, "Permission denied", "/workspace/runtime")
        yield TextEvent(text="ok")
        yield TurnEndEvent()
        yield DoneEvent()

    return run


async def _turn(bot, ctx, thread_id, *, fail):
    with patch("obs_agent.telegram.ConversationRunner") as mock_runner:
        instance = mock_runner.return_value
        instance.run = _runner(fail)
        instance.remaining_pending = []
        await bot.handle_message(_make_update("hi", user_id=12345, chat_id=-1001, message_id=next(_message_ids), thread_id=thread_id), ctx)
    await asyncio.gather(*list(bot._fleet_notice_tasks))


def _dm_texts(ctx):
    return [
        c.kwargs.get("text", "")
        for c in ctx.bot.send_message.call_args_list
        if c.kwargs.get("chat_id") == PRINCIPAL
    ]


async def test_five_routes_failing_post_one_fleet_down_line_and_recovery_unsuppresses(config, fleet_env):
    bot = TelegramBot(config, fragment_gap=_TEST_GAP, enable_background_poller=False)
    ctx = _make_context()
    for thread in range(101, 105):
        await _turn(bot, ctx, thread, fail=True)
    assert _dm_texts(ctx) == []  # four routes: one flaky corner of the fleet, not a fleet-down
    await _turn(bot, ctx, 105, fail=True)
    dm = _dm_texts(ctx)
    assert len(dm) == 1 and "Agents are failing across the board since" in dm[0] and "Checking." in dm[0]
    await _turn(bot, ctx, 106, fail=True)  # still down: no second line
    assert len(_dm_texts(ctx)) == 1

    state = json.loads(fleet_env.read_text())
    assert state["state"] == "fleet_down" and state["error_class"] == "permission-denied"

    stuck = TelegramRoute(chat_id=-1001, thread_id=101)
    bot._auto_delivery_backoff[stuck] = (3, 1e12)  # a topic whose repeats are being suppressed
    await _turn(bot, ctx, 101, fail=False)
    await _turn(bot, ctx, 102, fail=False)
    dm = _dm_texts(ctx)
    assert len(dm) == 2 and "working again" in dm[1]
    assert bot._auto_delivery_backoff == {}  # the next error in any topic is shown again
    assert json.loads(fleet_env.read_text())["state"] == "ok"
    await bot.shutdown()


async def test_a_stopped_turn_is_not_a_failure(config, fleet_env):
    bot = TelegramBot(config, fragment_gap=_TEST_GAP, enable_background_poller=False)
    bot._maintenance_restart_requested = True  # CLIs killed by an intentional restart
    ctx = _make_context()
    for thread in range(201, 209):
        await _turn(bot, ctx, thread, fail=True)
    assert _dm_texts(ctx) == []
    assert bot._fleet_health.state == "ok"
    await bot.shutdown()


async def test_no_destination_means_no_message_but_the_state_still_moves(config, fleet_env, monkeypatch):
    monkeypatch.setenv("OBS_FLEET_DOWN_CHAT_ID", "")
    bot = TelegramBot(config, fragment_gap=_TEST_GAP, enable_background_poller=False)
    ctx = _make_context()
    for thread in range(301, 306):
        await _turn(bot, ctx, thread, fail=True)
    assert _dm_texts(ctx) == []
    assert bot._fleet_health.state == "fleet_down"
    await bot.shutdown()
