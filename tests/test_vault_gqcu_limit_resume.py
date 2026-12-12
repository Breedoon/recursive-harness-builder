"""vault-gqcu: an agent whose ordinary turn ended on a usage-limit message is resumed after the reset."""
from unittest.mock import MagicMock, AsyncMock, patch

from obs_agent.runner import DoneEvent, TextEvent, TurnEndEvent
from obs_agent.telegram import TelegramBot, TelegramRoute, _LIMIT_RESUME_PROMPT

_LIMIT = "You've hit your limit · resets 11am (UTC)"


async def _turn(bot, state, text, **kw):
    fake_bot = MagicMock()
    fake_bot.send_message = AsyncMock(return_value=MagicMock(message_id=5))
    with patch("obs_agent.telegram.ConversationRunner") as runner:
        inst = runner.return_value

        async def run(msg):
            yield TextEvent(text=text)
            yield TurnEndEvent()
            yield DoneEvent()

        inst.run = run
        inst.remaining_pending = []
        await bot._run_and_send(state=state, user_text="go", bot=fake_bot, **kw)


def _bot(config, thread):
    bot = TelegramBot(config, fragment_gap=0.05, enable_background_poller=False)
    route = TelegramRoute(chat_id=-100123, thread_id=thread)
    state = bot._get_state(route)
    return bot, route, state


async def test_limit_ended_turn_is_resumed_after_reset(config):
    bot, route, state = _bot(config, 501)
    await _turn(bot, state, _LIMIT)
    due = bot._route_limit_resume_at[route]
    bot._resume_limit_ended_routes_once(now=due - 60)
    assert state.hook_state.message_queue.qsize() == 0, "resumed before the reset"
    bot._resume_limit_ended_routes_once(now=due + 1)
    assert state.hook_state.message_queue.qsize() == 1
    assert state.hook_state.message_queue.get_nowait().text == _LIMIT_RESUME_PROMPT
    assert route not in bot._route_limit_resume_at
    await bot.shutdown()


async def test_other_input_first_cancels_the_resume(config):
    bot, route, state = _bot(config, 502)
    await _turn(bot, state, _LIMIT)
    assert route in bot._route_limit_resume_at
    await _turn(bot, state, "ordinary answer after new input")
    assert route not in bot._route_limit_resume_at
    await bot.shutdown()


async def test_schedule_fire_is_left_to_the_schedule_rearm(config):
    bot, route, state = _bot(config, 503)
    await _turn(bot, state, _LIMIT, triggered_schedule_id="sched-1")
    assert route not in bot._route_limit_resume_at
    await bot.shutdown()


async def test_stopped_agent_is_not_resumed(config):
    bot, route, state = _bot(config, 504)
    await _turn(bot, state, _LIMIT)
    due = bot._route_limit_resume_at[route]
    state.hook_state.stop_latched_at = 1.0
    bot._resume_limit_ended_routes_once(now=due + 1)
    assert state.hook_state.message_queue.qsize() == 0
    await bot.shutdown()


async def test_waiting_input_is_the_resume(config):
    bot, route, state = _bot(config, 505)
    await _turn(bot, state, _LIMIT)
    due = bot._route_limit_resume_at[route]
    from obs_agent.queueing import QueuedMessage
    state.hook_state.enqueue(QueuedMessage(text="teammate message"))
    bot._resume_limit_ended_routes_once(now=due + 1)
    assert state.hook_state.message_queue.qsize() == 1
    await bot.shutdown()
