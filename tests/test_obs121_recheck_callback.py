"""obs-121: a lineage parent's re-check to an idle child whose route or chat is
momentarily busy must still call the parent back when the child answers.

Production 2026-12-11: twelve parents (e.g. the bare-denial owner at 10:08:35Z)
sent an idle child a re-check while the shared chat had Telegram sends pending.
The message went to the queued-notice path, which later ran as an ordinary
route turn owing nobody, so the parent waiting on the answer never woke.
"""

from unittest.mock import AsyncMock, MagicMock, patch

from obs_agent.telegram import TelegramBot, TelegramRoute, _ForkTaskRecord

_CHAT_ID = -1009871210


def _make_bot(config) -> TelegramBot:
    return TelegramBot(config, fragment_gap=0.05, enable_background_poller=False)


def _setup(config, *, base_thread: int):
    bot = _make_bot(config)
    parent_route = TelegramRoute(chat_id=_CHAT_ID, thread_id=base_thread)
    parent_state = bot._get_state(parent_route, topic_title="General - Parent")
    parent_state.last_bot = MagicMock()
    parent_state.session_manager.set_session_id("sid-parent")
    bot._route_inbox_targets[("t", "parent")] = parent_route

    child_route = TelegramRoute(chat_id=_CHAT_ID, thread_id=base_thread + 1)
    child_state = bot._get_state(child_route, topic_title="General - Reviewer")
    fake_bot = MagicMock()
    fake_bot.send_message = AsyncMock(return_value=MagicMock(message_id=77))
    child_state.last_bot = fake_bot
    child_state.session_manager.set_session_id("sid-reviewer")
    record = _ForkTaskRecord(
        task_id="task-r",
        parent_route=parent_route,
        parent_session_id_at_launch="sid-parent",
        parent_source_uuid="parent-uuid",
        child_route=child_route,
        child_session_id="sid-reviewer",
        prompt="review",
        description="Reviewer",
        team_name="t",
        agent_name="reviewer",
        is_fork=False,
        status="completed",
        idle_ready=True,
    )
    bot._fork_tasks_by_id["task-r"] = record
    bot._fork_task_by_child_route[child_route] = "task-r"
    bot._team_worker_records[("t", "reviewer")] = "task-r"
    bot._load_team_projection_metadata = lambda team: {"reviewer": {"parent_agent_name": "parent"}}
    return bot, parent_state, child_state, record


async def _send(bot, *, sender: str, sender_route: TelegramRoute):
    return await bot._handle_inbox_message_notification(
        sender_route=sender_route,
        payload={
            "team_name": "t",
            "recipient": "reviewer",
            "sender": sender,
            "summary": "re-check",
            "content": "fixed all findings; please re-check",
            "_direct_send": True,
        },
    )


class TestParentRecheckWhileChatBusy:
    async def test_idle_child_with_free_route_wakes_with_callback(self, config):
        """Positive control: with nothing pending, the ops-1100 path calls the parent back."""
        bot, parent_state, child_state, record = _setup(config, base_thread=100)
        with patch.object(bot, "_start_idle_team_worker_wake", new_callable=AsyncMock) as wake:
            assert await _send(bot, sender="parent", sender_route=parent_state.route) == {"delivered": True}
        wake.assert_awaited_once()
        assert wake.call_args.kwargs["reply_route"] == parent_state.route
        await bot.shutdown()

    async def test_busy_chat_keeps_parent_recheck_as_owed_wake(self, config):
        bot, parent_state, child_state, record = _setup(config, base_thread=110)
        bot._chat_pending_ops[_CHAT_ID] = 1  # another topic's Telegram send is in flight
        with patch.object(bot, "_start_idle_team_worker_wake", new_callable=AsyncMock) as wake:
            assert await _send(bot, sender="parent", sender_route=parent_state.route) == {"delivered": True}
            wake.assert_not_awaited()
            assert child_state.hook_state.message_queue.qsize() == 0, "re-check fell into the owe-nobody queue"
            assert record.wake_requested and record.wake_source_route == parent_state.route

            bot._replay_parent_owed_wakes_once()  # still busy: nothing starts
            await _drain(bot)
            wake.assert_not_awaited()

            bot._chat_pending_ops[_CHAT_ID] = 0
            bot._replay_parent_owed_wakes_once()
            await _drain(bot)
        wake.assert_awaited_once()
        assert wake.call_args.kwargs["reply_route"] == parent_state.route
        assert "please re-check" in wake.call_args.kwargs["content"]
        await bot.shutdown()

    async def test_replayed_wake_points_completion_at_parent(self, config):
        """Through the real wake: the run's completion is owed to the waiting parent."""
        bot, parent_state, child_state, record = _setup(config, base_thread=120)
        child_state.busy = True
        await _send(bot, sender="parent", sender_route=parent_state.route)
        child_state.busy = False
        with patch.object(bot, "_schedule_fork_task", new_callable=AsyncMock) as sched:
            bot._replay_parent_owed_wakes_once()
            await _drain(bot)
        sched.assert_awaited_once()
        assert record.parent_route == parent_state.route
        assert record.emit_parent_callback is True
        assert record.notify_parent_on_completion is True
        assert record.wake_requested is False and record.wake_source_route is None
        await bot.shutdown()

    async def test_peer_message_keeps_queued_behaviour(self, config):
        """A non-parent sender keeps the old queued notice (no ping-pong callback)."""
        bot, parent_state, child_state, record = _setup(config, base_thread=130)
        bot._route_inbox_targets[("t", "peer")] = TelegramRoute(chat_id=_CHAT_ID, thread_id=139)
        bot._chat_pending_ops[_CHAT_ID] = 1
        await _send(bot, sender="peer", sender_route=TelegramRoute(chat_id=_CHAT_ID, thread_id=139))
        assert child_state.hook_state.message_queue.qsize() == 1
        assert not record.wake_requested
        await bot.shutdown()

    async def test_replay_keeps_parent_owed_wake_pending_when_child_busy(self, config):
        bot, parent_state, child_state, record = _setup(config, base_thread=140)
        record.wake_requested = True
        record.wake_source_sender = "parent"
        record.wake_source_content = "re-check"
        record.wake_source_route = parent_state.route
        child_state.busy = True
        with patch.object(bot, "_start_idle_team_worker_wake", new_callable=AsyncMock) as wake:
            await bot._replay_pending_team_worker_wake(record)
        wake.assert_not_awaited()
        assert record.wake_requested and child_state.hook_state.message_queue.qsize() == 0
        await bot.shutdown()

    async def test_failed_replay_is_not_retried_forever(self, config):
        bot, parent_state, child_state, record = _setup(config, base_thread=150)
        record.wake_requested = True
        record.wake_source_route = parent_state.route
        with patch.object(bot, "_start_idle_team_worker_wake", AsyncMock(side_effect=RuntimeError("no bot"))), \
             patch.object(bot, "_send_bounce_backs_for_dead_agent", new_callable=AsyncMock) as bounce:
            bot._replay_parent_owed_wakes_once()
            await _drain(bot)
        bounce.assert_awaited_once()
        assert record.wake_requested is False and record.wake_source_route is None
        await bot.shutdown()


async def _drain(bot, timeout: float = 2.0):
    import asyncio
    deadline = asyncio.get_running_loop().time() + timeout
    await asyncio.sleep(0)
    while bot._detached_wake_tasks and asyncio.get_running_loop().time() < deadline:
        await asyncio.sleep(0.01)


class TestReviewFollowUps:
    async def test_pending_parent_wake_survives_restart_as_queued_notice(self, config):
        """Review item 1: the restart marker keeps the message (callback lost, message not)."""
        bot, parent_state, child_state, record = _setup(config, base_thread=200)
        bot._chat_pending_ops[_CHAT_ID] = 1
        await _send(bot, sender="parent", sender_route=parent_state.route)
        assert record.wake_requested
        kept = bot._collect_kept_entries([])
        entry = [e for e in kept if e.thread_id == child_state.route.thread_id]
        assert entry, "pending parent re-check not kept for the restart"
        assert any("please re-check" in q.text for q in entry[0].queued)
        assert record.wake_requested, "collecting for the marker must not consume the live wake"
        await bot.shutdown()

    async def test_peer_wake_keeps_pending_parent_callback(self, config):
        """Review item 2: a peer message that wakes the child first keeps the parent's callback."""
        bot, parent_state, child_state, record = _setup(config, base_thread=210)
        bot._route_inbox_targets[("t", "peer")] = TelegramRoute(chat_id=_CHAT_ID, thread_id=219)
        bot._chat_pending_ops[_CHAT_ID] = 1
        await _send(bot, sender="parent", sender_route=parent_state.route)
        bot._chat_pending_ops[_CHAT_ID] = 0
        with patch.object(bot, "_start_idle_team_worker_wake", new_callable=AsyncMock) as wake:
            await _send(bot, sender="peer", sender_route=TelegramRoute(chat_id=_CHAT_ID, thread_id=219))
        wake.assert_awaited_once()
        assert wake.call_args.kwargs["reply_route"] == parent_state.route
        await bot.shutdown()

    async def test_stop_requested_busy_child_keeps_old_queue(self, config):
        bot, parent_state, child_state, record = _setup(config, base_thread=220)
        child_state.busy = True
        child_state.hook_state.stop_requested_at = 1.0
        await _send(bot, sender="parent", sender_route=parent_state.route)
        assert not record.wake_requested
        assert child_state.hook_state.post_stop_messages or child_state.hook_state.message_queue.qsize() == 1
        await bot.shutdown()

    async def test_busy_child_pending_parent_wake_kept_in_resume_entry(self, config):
        """Review-2 item 1: a busy (mid-turn) child's pending parent re-check rides its resume entry."""
        bot, parent_state, child_state, record = _setup(config, base_thread=230)
        child_state.busy = True
        await _send(bot, sender="parent", sender_route=parent_state.route)
        assert record.wake_requested
        entries = bot._collect_maintenance_entries()
        mine = [e for e in entries if e.thread_id == child_state.route.thread_id]
        assert mine, "busy child not in the resume entries"
        assert sum("please re-check" in q.text for q in mine[0].queued) == 1
        kept = bot._collect_kept_entries(entries)
        assert not [e for e in kept if e.thread_id == child_state.route.thread_id]
        await bot.shutdown()
