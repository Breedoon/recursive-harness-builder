"""obs-123: a child stopped because its Telegram topic is gone tells the agent that launched it."""

from unittest.mock import AsyncMock, MagicMock

from obs_agent.telegram import TelegramBot, TelegramRoute, _ForkTaskRecord

_CHAT = -1009871311


def _setup(config):
    bot = TelegramBot(config, fragment_gap=0.05, enable_background_poller=False)
    launcher = TelegramRoute(chat_id=_CHAT, thread_id=10)
    child = TelegramRoute(chat_id=_CHAT, thread_id=11)
    for route in (launcher, child):
        st = bot._get_state(route, topic_title="General - x")
        fake = MagicMock()
        fake.send_message = AsyncMock(return_value=MagicMock(message_id=5))
        st.last_bot = fake
    rec = _ForkTaskRecord(
        task_id="task-c",
        parent_route=launcher,
        parent_session_id_at_launch="sid-l",
        parent_source_uuid="u",
        child_route=child,
        child_session_id="sid-c",
        prompt="go",
        description="Worker",
        team_name="t",
        agent_name="worker",
        is_fork=False,
        status="launched",
    )
    bot._fork_tasks_by_id[rec.task_id] = rec
    bot._fork_task_by_child_route[child] = rec.task_id
    bot._task_launch_parent[rec.task_id] = launcher
    return bot, launcher, child, rec


def _queued(bot, route):
    return [str(getattr(m, "text", m)) for m in list(bot._get_state(route, create=False).hook_state.message_queue._queue)]


async def test_lost_topic_tells_the_launcher(config):
    bot, launcher, child, rec = _setup(config)
    waiting = bot._launchers_of_child_route(child)
    await bot._drop_route_state(child, terminal_status="failed")
    bot._tell_launchers_topic_lost(waiting)
    texts = _queued(bot, launcher)
    assert len(texts) == 1 and "task-c" in texts[0] and "topic was deleted" in texts[0]
    await bot.shutdown()


async def test_launcher_found_even_after_a_wake_repointed_the_record(config):
    bot, launcher, child, rec = _setup(config)
    rec.parent_route = child  # a non-owed inbox wake re-points it at the child
    assert bot._launchers_of_child_route(child) == [(rec, launcher)]
    await bot.shutdown()


async def test_stopped_launcher_is_not_told(config):
    bot, launcher, child, rec = _setup(config)
    waiting = bot._launchers_of_child_route(child)
    bot._get_state(launcher, create=False).hook_state.stop_requested_at = 1.0
    await bot._drop_route_state(child, terminal_status="failed")
    bot._tell_launchers_topic_lost(waiting)
    assert _queued(bot, launcher) == []
    await bot.shutdown()


async def test_a_launchers_own_topic_loss_tells_nobody_about_itself(config):
    bot, launcher, child, rec = _setup(config)
    assert bot._launchers_of_child_route(launcher) == []
    await bot.shutdown()


async def test_finished_run_is_not_reported_as_failed(config):
    bot, launcher, child, rec = _setup(config)
    rec.status = "completed"  # it already reported to its launcher
    assert bot._launchers_of_child_route(child) == []
    await bot.shutdown()


async def test_launcher_still_waiting_on_a_later_result_is_told(config):
    bot, launcher, child, rec = _setup(config)
    rec.status = "completed"
    bot._interim_launchers[child] = (rec.task_id, launcher)  # obs-121.5 wait
    assert bot._launchers_of_child_route(child) == [(rec, launcher)]
    await bot.shutdown()


async def test_one_notice_per_launcher_and_its_name_skips_the_bounce(config):
    bot, launcher, child, rec = _setup(config)
    old = _ForkTaskRecord(
        task_id="task-old", parent_route=launcher, parent_session_id_at_launch="s", parent_source_uuid="u",
        child_route=child, child_session_id="s2", prompt="go", description="Old", team_name="t",
        agent_name="worker", is_fork=False, status="launched",
    )
    bot._fork_tasks_by_id[old.task_id] = old
    bot._task_launch_parent[old.task_id] = launcher
    bot._route_inbox_target_keys_by_route[launcher] = ("t", "boss")
    waiting = bot._launchers_of_child_route(child)
    await bot._drop_route_state(child, terminal_status="failed")
    told = bot._tell_launchers_topic_lost(waiting)
    assert len(_queued(bot, launcher)) == 1
    assert told == {("t", "boss")}
    await bot.shutdown()


async def test_confirmed_loss_inside_the_childs_own_task_still_tells_the_launcher(config):
    """The send that finds the topic gone can run inside the child's own fork task,
    which the drop cancels; the notice and the drop must survive that."""
    import asyncio
    bot, launcher, child, rec = _setup(config)
    dropped = asyncio.Event()

    async def child_run():
        await bot._handle_confirmed_topic_loss(child)
        await asyncio.sleep(10)  # never reached when cancelled

    task = asyncio.ensure_future(child_run())
    bot._fork_task_tasks[rec.task_id] = task
    try:
        await task
    except asyncio.CancelledError:
        pass
    await asyncio.sleep(0)
    texts = _queued(bot, launcher)
    assert len(texts) == 1 and "topic was deleted" in texts[0]
    assert bot._get_state(child, create=False) is None, "route dropped despite the cancellation"
    await bot.shutdown()


async def test_bounce_skip_is_team_qualified(config):
    bot, launcher, child, rec = _setup(config)
    bot._route_inbox_target_keys_by_route[launcher] = ("other-team", "worker")
    told = bot._tell_launchers_topic_lost(bot._launchers_of_child_route(child))
    assert told == {("other-team", "worker")}  # never matches team t's sender 'worker'
    await bot.shutdown()


async def test_two_concurrent_confirmations_give_one_notice_and_one_teardown(config):
    import asyncio
    bot, launcher, child, rec = _setup(config)
    gate = asyncio.Event()
    drops = []
    real_drop = bot._drop_route_state

    async def held_drop(route, **kw):
        drops.append(route)
        await gate.wait()
        await real_drop(route, **kw)

    bot._drop_route_state = held_drop
    first = asyncio.ensure_future(bot._handle_confirmed_topic_loss(child))
    second = asyncio.ensure_future(bot._handle_confirmed_topic_loss(child))
    await asyncio.sleep(0.01)
    gate.set()
    await asyncio.gather(first, second, return_exceptions=True)
    assert len(_queued(bot, launcher)) == 1
    assert drops == [child]
    await bot.shutdown()
