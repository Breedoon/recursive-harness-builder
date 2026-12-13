"""obs-121.5: a child whose run ends "started, waiting on my helper" and finishes in a
later turn woken by that helper sends the finished result to its launcher.

Production 2026-12-13: the Record Opus launched a lane-run Sonnet; its run ended at
05:09:33Z waiting on its Haiku pin reviewer (the Opus heard only that), then finished
at 06:15:37Z in a helper-woken turn that called nobody back.
"""

from unittest.mock import AsyncMock, MagicMock, patch

from obs_agent.runner import DoneEvent, TextEvent, TurnEndEvent
from obs_agent.telegram import TelegramBot, TelegramRoute, _ForkTaskRecord

_CHAT_ID = -1009871299


def _record(task_id, parent, child, *, status="completed", agent="worker"):
    return _ForkTaskRecord(
        task_id=task_id,
        parent_route=parent,
        parent_session_id_at_launch="sid",
        parent_source_uuid="uuid",
        child_route=child,
        child_session_id="sid-" + task_id,
        prompt="go",
        description=task_id,
        team_name="t",
        agent_name=agent,
        is_fork=False,
        status=status,
        idle_ready=True,
    )


def _setup(config, base):
    bot = TelegramBot(config, fragment_gap=0.05, enable_background_poller=False)
    launcher = TelegramRoute(chat_id=_CHAT_ID, thread_id=base)
    child = TelegramRoute(chat_id=_CHAT_ID, thread_id=base + 1)
    helper = TelegramRoute(chat_id=_CHAT_ID, thread_id=base + 2)
    states = {}
    for route, title in ((launcher, "Launcher"), (child, "Child"), (helper, "Helper")):
        st = bot._get_state(route, topic_title=f"General - {title}")
        fake = MagicMock()
        fake.send_message = AsyncMock(return_value=MagicMock(message_id=5))
        st.last_bot = fake
        states[route] = st
    task = _record("task-child", launcher, child, agent="child")
    helper_task = _record("task-helper", child, helper, status="launched", agent="helper")
    for rec in (task, helper_task):
        bot._fork_tasks_by_id[rec.task_id] = rec
        bot._fork_task_by_child_route[rec.child_route] = rec.task_id
        bot._task_launch_parent[rec.task_id] = rec.parent_route
    return bot, states[launcher], states[child], task, helper_task


async def _turn(bot, state, text, **kw):
    fake_bot = MagicMock()
    fake_bot.send_message = AsyncMock(return_value=MagicMock(message_id=6))
    with patch("obs_agent.telegram.ConversationRunner") as runner:
        inst = runner.return_value

        async def run(msg):
            yield TextEvent(text=text)
            yield TurnEndEvent()
            yield DoneEvent()

        inst.run = run
        inst.remaining_pending = []
        await bot._run_and_send(state=state, user_text="wake", bot=fake_bot, **kw)


def _callbacks(state):
    return [m for m in list(state.hook_state.message_queue._queue) if "task-notification" in str(getattr(m, "text", m))]


async def test_later_turn_that_finishes_calls_back_the_launcher(config):
    bot, launcher_state, child_state, task, helper_task = _setup(config, 100)
    bot._note_interim_launcher(task)  # the run ended while the helper still works
    assert child_state.route in bot._interim_launchers
    # a helper-woken turn while the helper is still working: no callback yet
    await _turn(bot, child_state, "still waiting on the pin reviewer")
    assert _callbacks(launcher_state) == []
    # the helper finished; the turn it wakes finishes the work
    helper_task.status = "completed"
    await _turn(bot, child_state, "lane run passed: scanner retired")
    cbs = _callbacks(launcher_state)
    assert len(cbs) == 1 and "lane run passed" in str(getattr(cbs[0], "text", cbs[0]))
    assert child_state.route not in bot._interim_launchers
    # nothing more after that
    await _turn(bot, child_state, "extra turn")
    assert len(_callbacks(launcher_state)) == 1
    await bot.shutdown()


async def test_run_without_unfinished_helpers_owes_nothing_later(config):
    bot, launcher_state, child_state, task, helper_task = _setup(config, 200)
    helper_task.status = "completed"
    bot._note_interim_launcher(task)
    assert child_state.route not in bot._interim_launchers
    await _turn(bot, child_state, "unrelated later turn")
    assert _callbacks(launcher_state) == []
    await bot.shutdown()


async def test_launcher_already_called_back_this_turn_gets_one(config):
    bot, launcher_state, child_state, task, helper_task = _setup(config, 300)
    bot._note_interim_launcher(task)
    helper_task.status = "completed"
    bot._fire_interim_launcher_callback(
        child_state,
        assistant_text="done",
        failed=False,
        error_text=None,
        fork_turn_task_id=None,
        schedule_turn=False,
        already_called={launcher_state.route},
    )
    assert _callbacks(launcher_state) == []
    assert child_state.route not in bot._interim_launchers
    await bot.shutdown()


async def test_schedule_turn_and_stop_do_not_call_back(config):
    bot, launcher_state, child_state, task, helper_task = _setup(config, 400)
    bot._note_interim_launcher(task)
    helper_task.status = "completed"
    await _turn(bot, child_state, "schedule fired", triggered_schedule_id="s-1")
    assert _callbacks(launcher_state) == []
    assert child_state.route in bot._interim_launchers
    bot._mark_stop_requested(child_state)
    assert child_state.route not in bot._interim_launchers
    await bot.shutdown()


async def test_stall_after_self_parenting_wake_tells_the_waiting_launcher(config):
    bot, launcher_state, child_state, task, helper_task = _setup(config, 500)
    bot._note_interim_launcher(task)
    task.parent_route = task.child_route  # a non-owed wake re-pointed it (vault-kng7c)
    with patch.object(bot, "_send_system_html_message", new_callable=AsyncMock):
        await bot._notify_parent_of_stall(task, stalled=1900.0, busy=0.9)
    queued = [str(getattr(m, "text", m)) for m in list(launcher_state.hook_state.message_queue._queue)]
    assert any("stalled" in q for q in queued)
    await bot.shutdown()


async def test_stall_after_self_parenting_wake_without_waiting_launcher_tells_nobody(config):
    bot, launcher_state, child_state, task, helper_task = _setup(config, 600)
    task.parent_route = task.child_route
    with patch.object(bot, "_send_system_html_message", new_callable=AsyncMock):
        await bot._notify_parent_of_stall(task, stalled=1900.0, busy=0.9)
    assert list(launcher_state.hook_state.message_queue._queue) == []
    assert list(child_state.hook_state.message_queue._queue) == []
    await bot.shutdown()


async def test_wake_run_that_finishes_calls_the_launcher_once(config):
    """The real 13 Dec flow: the finishing turn is the task's own wake run, re-pointed at itself."""
    bot, launcher_state, child_state, task, helper_task = _setup(config, 700)
    bot._note_interim_launcher(task)
    task.parent_route = task.child_route  # _start_idle_team_worker_wake's else branch
    helper_task.status = "completed"
    task.result_text = "lane run passed: scanner retired"
    bot._note_interim_launcher(task)
    cbs = _callbacks(launcher_state)
    assert len(cbs) == 1 and "lane run passed" in str(getattr(cbs[0], "text", cbs[0]))
    assert child_state.route not in bot._interim_launchers
    await bot.shutdown()


async def test_wake_run_with_another_helper_still_working_keeps_the_wait(config):
    bot, launcher_state, child_state, task, helper_task = _setup(config, 800)
    other = _record("task-helper-2", child_state.route, TelegramRoute(chat_id=_CHAT_ID, thread_id=803), status="launched", agent="helper2")
    bot._fork_tasks_by_id[other.task_id] = other
    bot._task_launch_parent[other.task_id] = child_state.route
    bot._note_interim_launcher(task)
    task.parent_route = task.child_route
    helper_task.status = "completed"
    bot._note_interim_launcher(task)  # first helper's wake ends; the second still works
    assert _callbacks(launcher_state) == []
    assert bot._interim_launchers[child_state.route] == ("task-child", launcher_state.route)
    other.status = "completed"
    task.result_text = "all done"
    bot._note_interim_launcher(task)
    assert len(_callbacks(launcher_state)) == 1
    await bot.shutdown()


async def test_reply_state_wake_keeps_the_original_launcher(config):
    bot, launcher_state, child_state, task, helper_task = _setup(config, 900)
    other_parent = TelegramRoute(chat_id=_CHAT_ID, thread_id=909)
    bot._get_state(other_parent, topic_title="General - Other").last_bot = MagicMock()
    bot._note_interim_launcher(task)
    task.parent_route = other_parent  # a lineage parent re-checked; it gets the normal callback
    helper_task.status = "completed"
    task.result_text = "answer"
    bot._note_interim_launcher(task)
    assert len(_callbacks(launcher_state)) == 1
    await bot.shutdown()


async def test_owed_callback_to_the_launcher_in_the_same_turn_is_not_doubled(config):
    from obs_agent.queueing import QueuedMessage
    bot, launcher_state, child_state, task, helper_task = _setup(config, 1000)
    bot._note_interim_launcher(task)
    helper_task.status = "completed"
    notice = QueuedMessage(text="launcher re-check")
    bot._owed_route_callbacks[child_state.route] = [(notice, "task-child", launcher_state.route)]
    await _turn(bot, child_state, "final answer")
    assert len(_callbacks(launcher_state)) == 1
    assert child_state.route not in bot._interim_launchers
    await bot.shutdown()


async def test_stopped_run_does_not_rearm_the_wait(config):
    bot, launcher_state, child_state, task, helper_task = _setup(config, 1100)
    bot._note_interim_launcher(task)
    bot._mark_stop_requested(child_state)
    task.status = "stopped"
    task.terminal_request = "stopped"
    bot._note_interim_launcher(task)
    assert child_state.route not in bot._interim_launchers
    helper_task.status = "completed"
    await _turn(bot, child_state, "later turn")
    assert _callbacks(launcher_state) == []
    await bot.shutdown()


async def test_failed_run_does_not_arm_the_wait(config):
    bot, launcher_state, child_state, task, helper_task = _setup(config, 1200)
    task.status = "failed"
    bot._note_interim_launcher(task)
    assert child_state.route not in bot._interim_launchers
    await bot.shutdown()
