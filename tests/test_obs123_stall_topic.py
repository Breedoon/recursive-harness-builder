import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from telegram.error import BadRequest

from obs_agent.telegram import TelegramBot, TelegramRoute


ROUTE = TelegramRoute(chat_id=67890, thread_id=1122)


def make_route(config, monkeypatch, mtime, *, working_id=123):
    monkeypatch.setenv("OBS_CLI_HANG_WATCHDOG_SECONDS", "900")
    monkeypatch.setenv("OBS_CLI_STALL_NOTIFY_SECONDS", "1800")
    bot = TelegramBot(config, fragment_gap=0.05, enable_background_poller=False)
    state = bot._get_state(ROUTE)
    state.session_manager.set_session_id("stall-test")
    state.busy = True
    state.last_bot = MagicMock()
    state.last_bot.edit_message_text = AsyncMock()
    state.working_status_message_id = working_id
    client = MagicMock()
    client._transport._process.pid = 265202
    client._transport._process.returncode = None
    state.session_manager._client = client
    monkeypatch.setattr(bot, "_session_jsonl_mtime", lambda sid: mtime[0])
    return bot, state


async def sweep(bot, now):
    await bot._cli_hang_sweep(now=now, read_cpu=lambda pid: 0.0)


@pytest.mark.asyncio
async def test_plain_route_stall_once_and_clear_on_progress(config, monkeypatch):
    mtime = [1.0]
    bot, state = make_route(config, monkeypatch, mtime)
    await sweep(bot, 1000)
    await sweep(bot, 2000)
    assert state.last_bot.edit_message_text.await_count == 0
    await sweep(bot, 2900)
    await sweep(bot, 3000)
    assert state.last_bot.edit_message_text.await_count == 1
    assert "stalled" in state.last_bot.edit_message_text.await_args.kwargs["text"]
    mtime[0] = 2.0
    await sweep(bot, 3100)
    assert state.last_bot.edit_message_text.await_count == 2
    assert "working" in state.last_bot.edit_message_text.await_args.kwargs["text"]
    state.busy = False
    await sweep(bot, 3200)
    assert state.last_bot.edit_message_text.await_count == 2


@pytest.mark.asyncio
async def test_restart_keeps_stall_marker_and_clears_same_message(config, monkeypatch):
    mtime = [1.0]
    first, state = make_route(config, monkeypatch, mtime)
    await sweep(first, 1000)
    await sweep(first, 2900)
    assert first._stall_marker(ROUTE)["message_id"] == 123
    first._state_store.close()

    restored, state = make_route(config, monkeypatch, mtime, working_id=None)
    send = AsyncMock(return_value=MagicMock(message_id=456))
    monkeypatch.setattr(restored, "_send_system_message", send)
    await sweep(restored, 3000)
    await sweep(restored, 4900)
    send.assert_not_awaited()
    state.last_bot.edit_message_text.assert_not_awaited()
    mtime[0] = 2.0
    await sweep(restored, 5000)
    assert state.last_bot.edit_message_text.await_args.kwargs["message_id"] == 123
    assert "working" in state.last_bot.edit_message_text.await_args.kwargs["text"]
    assert restored._stall_marker(ROUTE) is None


@pytest.mark.asyncio
async def test_failed_fallback_send_and_failed_clear_are_retried(config, monkeypatch):
    mtime = [1.0]
    bot, state = make_route(config, monkeypatch, mtime, working_id=None)
    send = AsyncMock(side_effect=[RuntimeError("offline"), MagicMock(message_id=456)])
    monkeypatch.setattr(bot, "_send_system_message", send)
    await sweep(bot, 1000)
    await sweep(bot, 2900)
    assert bot._stall_marker(ROUTE) is None
    await sweep(bot, 2960)
    assert send.await_count == 2
    assert bot._stall_marker(ROUTE)["message_id"] == 456
    state.last_bot.edit_message_text.side_effect = [RuntimeError("offline"), None]
    mtime[0] = 2.0
    await sweep(bot, 3020)
    assert bot._stall_marker(ROUTE)["clearing"] == 1
    await sweep(bot, 3080)
    assert bot._stall_marker(ROUTE) is None
    assert state.last_bot.edit_message_text.await_count == 2


@pytest.mark.asyncio
async def test_normal_turn_never_shows_stall(config, monkeypatch):
    bot, state = make_route(config, monkeypatch, [1.0])
    await sweep(bot, 1000)
    state.busy = False
    await sweep(bot, 1100)
    state.last_bot.edit_message_text.assert_not_awaited()
    assert bot._stall_marker(ROUTE) is None


@pytest.mark.asyncio
async def test_uneditable_working_message_falls_back_to_new_marker(config, monkeypatch):
    bot, state = make_route(config, monkeypatch, [1.0])
    state.last_bot.edit_message_text.side_effect = BadRequest("Message to edit not found")
    send = AsyncMock(return_value=MagicMock(message_id=456))
    monkeypatch.setattr(bot, "_send_system_message", send)
    await sweep(bot, 1000)
    await sweep(bot, 2900)
    assert send.await_count == 1
    assert bot._stall_marker(ROUTE)["message_id"] == 456


@pytest.mark.parametrize("error", ["Message is not modified", "Message to edit not found", "Message can't be edited"])
@pytest.mark.asyncio
async def test_terminal_clear_error_does_not_block_future_stalls(config, monkeypatch, error):
    mtime = [1.0]
    bot, state = make_route(config, monkeypatch, mtime)
    await sweep(bot, 1000)
    await sweep(bot, 2900)
    state.last_bot.edit_message_text.side_effect = BadRequest(error)
    state.last_bot.delete_message = AsyncMock()
    mtime[0] = 2.0
    await sweep(bot, 3000)
    assert bot._stall_marker(ROUTE) is None
    if "can't be edited" in error:
        state.last_bot.delete_message.assert_awaited_once()
    state.last_bot.edit_message_text.side_effect = None
    await sweep(bot, 4900)
    assert bot._stall_marker(ROUTE) is not None


@pytest.mark.asyncio
async def test_uneditable_marker_delete_retries_after_network_error(config, monkeypatch):
    mtime = [1.0]
    bot, state = make_route(config, monkeypatch, mtime)
    await sweep(bot, 1000)
    await sweep(bot, 2900)
    state.last_bot.edit_message_text.side_effect = BadRequest("Message can't be edited")
    state.last_bot.delete_message = AsyncMock(side_effect=[RuntimeError("offline"), None])
    mtime[0] = 2.0
    await sweep(bot, 3000)
    assert bot._stall_marker(ROUTE)["clearing"] == 1
    await sweep(bot, 3060)
    assert state.last_bot.delete_message.await_count == 2
    assert bot._stall_marker(ROUTE) is None


@pytest.mark.asyncio
async def test_real_restored_turn_keeps_existing_marker_until_it_ends(config, monkeypatch):
    mtime = [1.0]
    first, state = make_route(config, monkeypatch, mtime)
    first._persist_state_for_route(ROUTE)
    await sweep(first, 1000)
    await sweep(first, 2900)
    first._state_store.close()

    restored = TelegramBot(config, fragment_gap=0.05, enable_background_poller=False)
    await restored.initialize_runtime()
    state = restored._get_state(ROUTE, create=False)
    assert state is not None and state.session_id == "stall-test"
    telegram = MagicMock()
    telegram.edit_message_text = AsyncMock()
    state.last_bot = telegram
    monkeypatch.setattr(restored, "_session_jsonl_mtime", lambda sid: mtime[0])
    monkeypatch.setattr(restored, "_resolve_session_for_trigger", AsyncMock(return_value=(True, None)))
    monkeypatch.setattr(restored, "_recover_route_session_if_needed", AsyncMock())
    send = AsyncMock(return_value=MagicMock(message_id=456))
    monkeypatch.setattr(restored, "_send_system_message", send)
    started, release = asyncio.Event(), asyncio.Event()
    with patch("obs_agent.telegram.ConversationRunner") as runner:
        async def run(_):
            started.set()
            await release.wait()
            if False:
                yield None
        runner.return_value.run = run
        runner.return_value.remaining_pending = []
        task = asyncio.create_task(restored._run_and_send(
            state=state, user_text="resume", bot=telegram, suppress_completion_summary=True,
        ))
        try:
            await asyncio.wait_for(started.wait(), timeout=3)
            assert all(call.kwargs.get("text") != "working" for call in send.await_args_list)
            assert restored._stall_marker(ROUTE)["message_id"] == 123
        finally:
            release.set()
            await task
    assert restored._stall_marker(ROUTE) is None
    assert telegram.edit_message_text.await_args.kwargs["message_id"] == 123
    assert "turn ended" in telegram.edit_message_text.await_args.kwargs["text"]
    await restored.shutdown()
