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


async def _tick(bot, extra_seconds):
    """Let the detector's clock run on and give the poller's tick (every 3 s in production) one go."""
    real = bot._fleet_health._clock
    bot._fleet_health._clock = lambda: real() + extra_seconds
    bot._handle_fleet_transition(bot._fleet_health.tick())
    await asyncio.gather(*list(bot._fleet_notice_tasks))


async def test_five_routes_failing_post_one_fleet_down_line_and_recovery_unsuppresses(config, fleet_env):
    bot = TelegramBot(config, fragment_gap=_TEST_GAP, enable_background_poller=False)
    ctx = _make_context()
    primary = ctx  # handle_message makes the polling bot the primary bot, as in production
    for thread in range(101, 105):
        await _turn(bot, ctx, thread, fail=True)
    assert _dm_texts(primary) == []  # four routes: one flaky corner of the fleet, not a fleet-down
    await _turn(bot, ctx, 105, fail=True)
    dm = _dm_texts(primary)
    assert len(dm) == 1 and "Agents are failing across the board since" in dm[0] and "Checking." in dm[0]
    await _turn(bot, ctx, 106, fail=True)  # still down: no second line
    assert len(_dm_texts(primary)) == 1

    state = json.loads(fleet_env.read_text())
    assert state["state"] == "fleet_down" and state["error_class"] == "permission-denied"

    stuck = TelegramRoute(chat_id=-1001, thread_id=101)
    bot._auto_delivery_backoff[stuck] = (3, 1e12)  # a topic whose repeats are being suppressed
    await _turn(bot, ctx, 101, fail=False)
    await _turn(bot, ctx, 102, fail=False)
    assert len(_dm_texts(primary)) == 1  # not yet: "working again" waits for the fleet to stay ok
    assert bot._auto_delivery_backoff == {}  # but the next error in any topic is shown again now
    await _tick(bot, 60)
    assert len(_dm_texts(primary)) == 1
    await _tick(bot, 400)
    dm = _dm_texts(primary)
    assert len(dm) == 2 and "working again" in dm[1]
    written = json.loads(fleet_env.read_text())
    assert written["state"] == "ok" and written["owes_all_clear"] is False  # written with the line, not a minute later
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


async def test_the_detector_is_touched_only_on_the_loop_and_only_the_write_runs_in_a_thread(
    config, fleet_env, monkeypatch
):
    import threading

    from obs_agent import fleet_health as fh

    loop_thread = threading.get_ident()
    touched: list[str] = []
    real_snapshot = fh.FleetHealth.snapshot
    real_write = fh.atomic_write_json

    def snapshot(self):
        if threading.get_ident() != loop_thread:
            touched.append("snapshot off the loop")
        return real_snapshot(self)

    def write(path, data):
        touched.append("write thread" if threading.get_ident() != loop_thread else "write on the loop")
        return real_write(path, data)

    monkeypatch.setattr(fh.FleetHealth, "snapshot", snapshot)
    monkeypatch.setattr(fh, "atomic_write_json", write)
    bot = TelegramBot(config, fragment_gap=_TEST_GAP, enable_background_poller=False)
    bot._fleet_health.flush()  # settle the start-up write
    touched.clear()
    ctx = _make_context()
    bot._primary_bot = ctx.bot
    for thread in range(401, 406):
        await _turn(bot, ctx, thread, fail=True)
    assert bot._fleet_health.state == "fleet_down"
    assert "write thread" in touched and "snapshot off the loop" not in touched
    assert "write on the loop" not in touched
    assert json.loads(fleet_env.read_text())["state"] == "fleet_down"
    await bot.shutdown()


async def test_the_notice_goes_through_the_primary_bot_not_the_failing_routes_bot(config, fleet_env):
    bot = TelegramBot(config, fragment_gap=_TEST_GAP, enable_background_poller=False)
    primary, route_bot = _make_context(), _make_context()
    bot._primary_bot = primary.bot
    await bot._post_fleet_notice("Agents are failing across the board since 12:00. Checking.", route_bot.bot)
    assert len(_dm_texts(primary)) == 1 and _dm_texts(route_bot) == []
    bot._primary_bot = None  # only before the first inbound update after a start
    await bot._post_fleet_notice("again", route_bot.bot)
    assert len(_dm_texts(route_bot)) == 1
    await bot.shutdown()
