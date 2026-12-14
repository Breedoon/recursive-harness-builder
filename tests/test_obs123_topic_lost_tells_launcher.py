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
