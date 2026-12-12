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
    # kept (in flight) until the resumed turn settles, and not resumed twice meanwhile
    assert route in bot._route_limit_resume_at
    bot._resume_limit_ended_routes_once(now=due + 2)
    assert state.hook_state.message_queue.qsize() == 0
    await _turn(bot, state, "carried on")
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


async def test_repeated_stale_reset_backs_off_then_gives_up(config):
    from obs_agent.telegram import _LIMIT_RESUME_MAX_ATTEMPTS, _LIMIT_RESUME_BACKOFF_SECONDS
    bot, route, state = _bot(config, 506)
    await _turn(bot, state, _LIMIT)
    t = bot._route_limit_resume_at[route] + 1
    for attempt in range(1, _LIMIT_RESUME_MAX_ATTEMPTS + 1):
        bot._resume_limit_ended_routes_once(now=t)
        assert state.hook_state.message_queue.get_nowait().text == _LIMIT_RESUME_PROMPT
        bot._route_credit_limit_until.pop(route, None)
        # the resumed turn hits the same stated reset again
        with patch("obs_agent.telegram.time.time", return_value=t + 30):
            await _turn(bot, state, _LIMIT)
        if attempt < _LIMIT_RESUME_MAX_ATTEMPTS:
            due = bot._route_limit_resume_at[route]
            assert due >= t + 30 + _LIMIT_RESUME_BACKOFF_SECONDS * 3 ** (attempt - 1) - 1
            t = due + 1
    assert route not in bot._route_limit_resume_at
    await bot.shutdown()


async def test_stop_then_restart_does_not_resume(config):
    bot, route, state = _bot(config, 510)
    await _turn(bot, state, _LIMIT)
    due = bot._route_limit_resume_at[route]
    bot._latch_task_stop(state)
    assert route not in bot._route_limit_resume_at
    await bot.shutdown()
    bot2 = TelegramBot(config, fragment_gap=0.05, enable_background_poller=False)
    assert route not in bot2._route_limit_resume_at
    state2 = bot2._get_state(route)
    bot2._resume_limit_ended_routes_once(now=due + 1)
    assert state2.hook_state.message_queue.qsize() == 0
    await bot2.shutdown()


async def test_crash_after_resume_enqueued_resumes_again(config):
    bot, route, state = _bot(config, 511)
    await _turn(bot, state, _LIMIT)
    due = bot._route_limit_resume_at[route]
    bot._resume_limit_ended_routes_once(now=due + 1)
    assert state.hook_state.message_queue.qsize() == 1
    # crash before the resumed turn ran: the queued prompt is lost, the deadline is not
    bot2 = TelegramBot(config, fragment_gap=0.05, enable_background_poller=False)
    assert route in bot2._route_limit_resume_at
    state2 = bot2._get_state(route)
    bot2._resume_limit_ended_routes_once(now=due + 2)
    assert state2.hook_state.message_queue.qsize() == 1
    await bot2.shutdown()
    await bot.shutdown()


async def test_resume_file_is_per_state_db(config):
    bot, route, state = _bot(config, 512)
    assert bot._limit_resume_path.name.endswith(".limit-resume.json")
    assert bot._limit_resume_path.name != "limit-resume.json"
    await bot.shutdown()


async def test_schedule_turn_does_not_cancel_a_pending_resume(config):
    bot, route, state = _bot(config, 507)
    await _turn(bot, state, _LIMIT)
    await _turn(bot, state, "schedule ran fine", triggered_schedule_id="sched-x")
    assert route in bot._route_limit_resume_at
    await _turn(bot, state, _LIMIT, triggered_schedule_id="sched-y")
    assert route in bot._route_limit_resume_at
    await bot.shutdown()


async def test_held_notice_does_not_swallow_the_resume(config):
    bot, route, state = _bot(config, 508)
    await _turn(bot, state, _LIMIT)
    due = bot._route_limit_resume_at[route]
    from obs_agent.queueing import QueuedMessage
    held = QueuedMessage(text="held at a stop")
    state.hook_state.enqueue(held)
    state.held_notices.append(held)
    bot._resume_limit_ended_routes_once(now=due + 1)
    assert state.hook_state.message_queue.qsize() == 2
    await bot.shutdown()


async def test_pending_resume_survives_restart(config):
    bot, route, state = _bot(config, 509)
    await _turn(bot, state, _LIMIT)
    due = bot._route_limit_resume_at[route]
    await bot.shutdown()
    bot2 = TelegramBot(config, fragment_gap=0.05, enable_background_poller=False)
    assert bot2._route_limit_resume_at.get(route) == due
    state2 = bot2._get_state(route)
    bot2._resume_limit_ended_routes_once(now=due + 1)
    assert state2.hook_state.message_queue.qsize() == 1
    await bot2.shutdown()


_CODEX_LIMIT = (
    'API Error: 429 {"error":{"type":"usage_limit_reached","message":"The usage limit has been reached",'
    '"plan_type":"pro","resets_in_seconds":3600}}'
)


async def test_codex_limit_shape_is_resumed(config):
    # Shape of the Codex/ChatGPT usage-limit error as relayed by CLIProxyAPI (no live sample in logs).
    bot, route, state = _bot(config, 513)
    await _turn(bot, state, _CODEX_LIMIT)
    assert route in bot._route_limit_resume_at
    await bot.shutdown()


async def test_stop_withdraws_a_queued_resume_prompt(config):
    from obs_agent.queueing import QueuedMessage
    bot, route, state = _bot(config, 514)
    await _turn(bot, state, _LIMIT)
    due = bot._route_limit_resume_at[route]
    bot._resume_limit_ended_routes_once(now=due + 1)
    state.hook_state.enqueue(QueuedMessage(text="teammate message"))
    bot._mark_stop_requested(state)  # plain /stop of the idle route
    texts = [m.text for m in list(state.hook_state.message_queue._queue)] + [m.text for m in state.pending_messages]
    assert texts == ["teammate message"]
    assert route not in bot._route_limit_resume_at
    await bot.shutdown()


async def test_refused_resume_turn_is_retried_not_stranded(config):
    from obs_agent.telegram import _LIMIT_RESUME_STALE_SECONDS
    bot, route, state = _bot(config, 515)
    await _turn(bot, state, _LIMIT)
    due = bot._route_limit_resume_at[route]
    bot._resume_limit_ended_routes_once(now=due + 1)
    # the prompt was taken but its turn was refused at preflight: nothing settled
    state.hook_state.message_queue.get_nowait()
    bot._resume_limit_ended_routes_once(now=due + 2)
    assert state.hook_state.message_queue.qsize() == 0, "re-resumed before the reservation went stale"
    bot._resume_limit_ended_routes_once(now=due + 1 + _LIMIT_RESUME_STALE_SECONDS + 1)
    assert state.hook_state.message_queue.get_nowait().text == _LIMIT_RESUME_PROMPT
    assert bot._route_limit_resume_attempts[route] == 2
    await bot.shutdown()


async def test_giving_up_tells_the_topic(config):
    from obs_agent.telegram import _LIMIT_RESUME_MAX_ATTEMPTS
    bot, route, state = _bot(config, 516)
    await _turn(bot, state, _LIMIT)
    bot._route_limit_resume_attempts[route] = _LIMIT_RESUME_MAX_ATTEMPTS
    sent = []

    async def fake_send(**kw):
        sent.append(kw["text"])
        return MagicMock()

    with patch.object(bot, "_bot_for_state", return_value=MagicMock()), patch.object(
        bot, "_send_plain_with_retry", side_effect=fake_send
    ):
        with patch("obs_agent.telegram.time.time", return_value=bot._route_limit_resume_at[route] + 30):
            await _turn(bot, state, _LIMIT)
        import asyncio
        await asyncio.sleep(0)
    assert route not in bot._route_limit_resume_at
    assert any("hit the same limit again" in text for text in sent)
    assert route not in bot._route_limit_gave_up, "delivered notice is cleared"
    await bot.shutdown()


async def test_give_up_after_unsettled_turns_names_that_reason(config):
    import asyncio
    from obs_agent.telegram import _LIMIT_RESUME_MAX_ATTEMPTS, _LIMIT_RESUME_STALE_SECONDS
    bot, route, state = _bot(config, 517)
    await _turn(bot, state, _LIMIT)
    due = bot._route_limit_resume_at[route]
    bot._route_limit_resume_attempts[route] = _LIMIT_RESUME_MAX_ATTEMPTS
    bot._route_limit_resume_inflight[route] = due
    sent = []

    async def fake_send(**kw):
        sent.append(kw["text"])
        return MagicMock()

    with patch.object(bot, "_bot_for_state", return_value=MagicMock()), patch.object(
        bot, "_send_plain_with_retry", side_effect=fake_send
    ):
        bot._resume_limit_ended_routes_once(now=due + _LIMIT_RESUME_STALE_SECONDS + 1)
        await asyncio.sleep(0)
    assert route not in bot._route_limit_resume_at
    assert any("never ran to its end" in text for text in sent)
    assert not any("hit the same limit again" in text for text in sent)
    await bot.shutdown()


async def test_undelivered_give_up_notice_survives_restart_and_is_resent(config):
    import asyncio
    bot, route, state = _bot(config, 518)
    with patch.object(bot, "_bot_for_state", return_value=None):
        bot._give_up_limit_resume(route, state, 3, reason="same_limit")
    assert route in bot._route_limit_gave_up
    # send attempt that fails is kept too
    async def failing_send(**kw):
        raise RuntimeError("telegram down")

    with patch.object(bot, "_bot_for_state", return_value=MagicMock()), patch.object(
        bot, "_send_plain_with_retry", side_effect=failing_send
    ):
        bot._resume_limit_ended_routes_once(now=1.0)
        await asyncio.sleep(0)
        await asyncio.sleep(0)
    assert route in bot._route_limit_gave_up
    await bot.shutdown()
    bot2 = TelegramBot(config, fragment_gap=0.05, enable_background_poller=False)
    assert route in bot2._route_limit_gave_up
    bot2._get_state(route)
    sent = []

    async def fake_send(**kw):
        sent.append(kw["text"])
        return MagicMock()

    with patch.object(bot2, "_bot_for_state", return_value=MagicMock()), patch.object(
        bot2, "_send_plain_with_retry", side_effect=fake_send
    ):
        bot2._resume_limit_ended_routes_once(now=1.0)
        await asyncio.sleep(0)
        await asyncio.sleep(0)
    assert sent and route not in bot2._route_limit_gave_up
    await bot2.shutdown()
    bot3 = TelegramBot(config, fragment_gap=0.05, enable_background_poller=False)
    assert route not in bot3._route_limit_gave_up
    await bot3.shutdown()


async def test_give_up_replaces_the_resume_in_one_write(config):
    import json
    bot, route, state = _bot(config, 519)
    await _turn(bot, state, _LIMIT)
    writes = []
    real_save = bot._save_limit_resumes

    def spy():
        real_save()
        writes.append(json.loads(bot._limit_resume_path.read_text(encoding="utf-8")))

    with patch.object(bot, "_save_limit_resumes", side_effect=spy), patch.object(
        bot, "_bot_for_state", return_value=None
    ):
        bot._give_up_limit_resume(route, state, 3, reason="same_limit")
    # exactly one write, and it already holds the notice instead of the resume:
    # no moment on disk where both are gone
    assert len(writes) == 1
    assert [bool(item.get("gave_up")) for item in writes[0] if item["thread_id"] == 519] == [True]
    await bot.shutdown()


async def test_give_up_save_failure_keeps_the_notice_in_memory(config):
    import asyncio
    bot, route, state = _bot(config, 520)
    await _turn(bot, state, _LIMIT)
    sent = []

    async def fake_send(**kw):
        sent.append(kw["text"])
        return MagicMock()

    with patch("pathlib.Path.replace", side_effect=OSError("disk full")), patch.object(
        bot, "_bot_for_state", return_value=None
    ):
        bot._give_up_limit_resume(route, state, 3, reason="same_limit")
    assert route in bot._route_limit_gave_up
    with patch.object(bot, "_bot_for_state", return_value=MagicMock()), patch.object(
        bot, "_send_plain_with_retry", side_effect=fake_send
    ):
        bot._resume_limit_ended_routes_once(now=1.0)
        await asyncio.sleep(0)
        await asyncio.sleep(0)
    assert sent
    await bot.shutdown()
