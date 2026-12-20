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

    async def test_other_topic_send_in_flight_does_not_hold_idle_wake(self, config):
        """2026-12-20: a send pending on another topic of the shared chat must not hold the wake."""
        bot, parent_state, child_state, record = _setup(config, base_thread=105)
        other = TelegramRoute(chat_id=_CHAT_ID, thread_id=999)
        bot._chat_pending_ops[_CHAT_ID] = 300
        bot._route_pending_ops[other] = 300
        with patch.object(bot, "_start_idle_team_worker_wake", new_callable=AsyncMock) as wake:
            assert await _send(bot, sender="parent", sender_route=parent_state.route) == {"delivered": True}
        wake.assert_awaited_once()
        assert child_state.hook_state.message_queue.qsize() == 0
        await bot.shutdown()

    async def test_busy_chat_queues_as_before_and_owes_the_parent(self, config):
        bot, parent_state, child_state, record = _setup(config, base_thread=110)
        bot._chat_pending_ops[_CHAT_ID] = 1
        bot._route_pending_ops[child_state.route] = 1  # the child's own Telegram send is in flight
        with patch.object(bot, "_start_idle_team_worker_wake", new_callable=AsyncMock) as wake:
            assert await _send(bot, sender="parent", sender_route=parent_state.route) == {"delivered": True}
        wake.assert_not_awaited()
        assert child_state.hook_state.message_queue.qsize() == 1, "delivery path must stay the queued notice"
        assert not record.wake_requested
        # A turn that has not taken the notice yet does not call back.
        bot._fire_owed_route_callbacks(child_state, assistant_text="unrelated", failed=False, error_text=None)
        assert parent_state.hook_state.message_queue.qsize() == 0
        # The turn that takes it calls the parent back with that turn's answer.
        child_state.hook_state.message_queue.get_nowait()
        bot._fire_owed_route_callbacks(child_state, assistant_text="PASS: re-checked", failed=False, error_text=None)
        assert parent_state.hook_state.message_queue.qsize() == 1
        payload = parent_state.hook_state.message_queue.get_nowait()
        text = payload if isinstance(payload, str) else payload.text
        assert "PASS: re-checked" in text and "<task-notification>" in text
        assert child_state.route not in bot._owed_route_callbacks
        await bot.shutdown()

    async def test_busy_child_message_is_still_injected_mid_turn(self, config):
        """The parent's correction reaches a busy child's running turn as before."""
        bot, parent_state, child_state, record = _setup(config, base_thread=120)
        child_state.busy = True
        await _send(bot, sender="parent", sender_route=parent_state.route)
        assert child_state.hook_state.message_queue.qsize() == 1
        assert bot._owed_route_callbacks[child_state.route][0][2] == parent_state.route
        await bot.shutdown()

    async def test_running_peer_woken_run_owes_the_parent(self, config):
        """Residual case: a running fork-task turn that owes nobody now owes the messaging parent."""
        bot, parent_state, child_state, record = _setup(config, base_thread=125)
        import asyncio as _a
        blocker = _a.get_running_loop().create_future()
        bot._fork_task_tasks[record.task_id] = _a.ensure_future(blocker)
        record.parent_route = record.child_route  # peer-woken run
        record.emit_parent_callback = False
        await _send(bot, sender="parent", sender_route=parent_state.route)
        assert child_state.hook_state.message_queue.qsize() == 1
        assert bot._owed_route_callbacks[child_state.route][0][2] == parent_state.route
        blocker.cancel()
        await bot.shutdown()

    async def test_running_run_already_owing_the_parent_is_not_doubled(self, config):
        """The run that owes this parent and takes the notice leaves it to its finish callback."""
        bot, parent_state, child_state, record = _setup(config, base_thread=127)
        import asyncio as _a
        blocker = _a.get_running_loop().create_future()
        bot._fork_task_tasks[record.task_id] = _a.ensure_future(blocker)
        record.emit_parent_callback = True  # launched by this parent; its finish calls back
        await _send(bot, sender="parent", sender_route=parent_state.route)
        child_state.hook_state.message_queue.get_nowait()  # this run takes it
        bot._fire_owed_route_callbacks(
            child_state, assistant_text="x", failed=False, error_text=None, fork_turn_task_id=record.task_id
        )
        assert parent_state.hook_state.message_queue.qsize() == 0
        blocker.cancel()
        await bot.shutdown()

    async def test_ordinary_turn_while_fork_still_finishing_calls_back(self, config):
        """Review (Terra) blocking: the fork task still running (sending completion) is not this turn."""
        bot, parent_state, child_state, record = _setup(config, base_thread=129)
        import asyncio as _a
        blocker = _a.get_running_loop().create_future()
        bot._fork_task_tasks[record.task_id] = _a.ensure_future(blocker)
        record.emit_parent_callback = True
        await _send(bot, sender="parent", sender_route=parent_state.route)
        child_state.hook_state.message_queue.get_nowait()  # a queued ordinary turn takes it
        bot._fire_owed_route_callbacks(child_state, assistant_text="answer", failed=False, error_text=None)
        assert parent_state.hook_state.message_queue.qsize() == 1
        blocker.cancel()
        await bot.shutdown()

    async def test_notice_left_queued_past_the_owing_run_still_calls_back(self, config):
        """2026-12-12 07:41Z: the run ended before taking the notice; the next queued turn calls back."""
        bot, parent_state, child_state, record = _setup(config, base_thread=128)
        import asyncio as _a
        blocker = _a.get_running_loop().create_future()
        task = _a.ensure_future(blocker)
        bot._fork_task_tasks[record.task_id] = task
        record.emit_parent_callback = True
        await _send(bot, sender="parent", sender_route=parent_state.route)
        # the run ends without taking it
        bot._fire_owed_route_callbacks(child_state, assistant_text="first", failed=False, error_text=None)
        assert parent_state.hook_state.message_queue.qsize() == 0
        blocker.cancel()
        await _a.sleep(0)
        # the next (queued) ordinary turn takes it
        child_state.hook_state.message_queue.get_nowait()
        bot._fire_owed_route_callbacks(child_state, assistant_text="second answer", failed=False, error_text=None)
        assert parent_state.hook_state.message_queue.qsize() == 1
        await bot.shutdown()

    async def test_peer_message_keeps_queued_behaviour(self, config):
        """A non-parent sender keeps the old queued notice (no ping-pong callback)."""
        bot, parent_state, child_state, record = _setup(config, base_thread=130)
        bot._route_inbox_targets[("t", "peer")] = TelegramRoute(chat_id=_CHAT_ID, thread_id=139)
        bot._chat_pending_ops[_CHAT_ID] = 1
        bot._route_pending_ops[child_state.route] = 1
        await _send(bot, sender="peer", sender_route=TelegramRoute(chat_id=_CHAT_ID, thread_id=139))
        assert child_state.hook_state.message_queue.qsize() == 1
        assert not record.wake_requested
        assert child_state.route not in bot._owed_route_callbacks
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
    async def test_pending_parent_wake_is_kept_for_restart(self, config):
        """A record-level pending parent wake (running child with no route state) survives a restart as a notice."""
        bot, parent_state, child_state, record = _setup(config, base_thread=200)
        record.wake_requested = True
        record.wake_source_sender = "parent"
        record.wake_source_content = "please re-check"
        record.wake_source_route = parent_state.route
        kept = bot._collect_kept_entries([])
        entry = [e for e in kept if e.thread_id == child_state.route.thread_id]
        assert entry and any("please re-check" in q.text for q in entry[0].queued)
        assert record.wake_requested
        await bot.shutdown()

    async def test_peer_wake_keeps_pending_parent_callback(self, config):
        bot, parent_state, child_state, record = _setup(config, base_thread=210)
        bot._route_inbox_targets[("t", "peer")] = TelegramRoute(chat_id=_CHAT_ID, thread_id=219)
        record.wake_requested = True
        record.wake_source_route = parent_state.route
        with patch.object(bot, "_start_idle_team_worker_wake", new_callable=AsyncMock) as wake:
            await _send(bot, sender="peer", sender_route=TelegramRoute(chat_id=_CHAT_ID, thread_id=219))
        wake.assert_awaited_once()
        assert wake.call_args.kwargs["reply_route"] == parent_state.route
        await bot.shutdown()

    async def test_run_and_send_tail_fires_owed_callback(self, config):
        """End to end through the real _run_and_send: the turn that takes the notice calls back."""
        from obs_agent.runner import DoneEvent, TextEvent, TurnEndEvent
        bot, parent_state, child_state, record = _setup(config, base_thread=240)
        child_state.busy = True
        await _send(bot, sender="parent", sender_route=parent_state.route)
        child_state.busy = False
        fake_bot = MagicMock()
        fake_bot.send_message = AsyncMock(return_value=MagicMock(message_id=901))
        with patch("obs_agent.telegram.ConversationRunner") as mock_runner:
            instance = mock_runner.return_value

            async def mock_run(msg):
                child_state.hook_state.message_queue.get_nowait()  # the turn takes the notice
                yield TextEvent(text="PASS after re-check")
                yield TurnEndEvent()
                yield DoneEvent()

            instance.run = mock_run
            instance.remaining_pending = []
            await bot._run_and_send(state=child_state, user_text="(queued updates)", bot=fake_bot)
        assert parent_state.hook_state.message_queue.qsize() == 1
        payload = parent_state.hook_state.message_queue.get_nowait()
        text = payload if isinstance(payload, str) else payload.text
        assert "PASS after re-check" in text
        await bot.shutdown()

    async def test_launch_opt_out_does_not_silence_a_recheck(self, config):
        """Review nit 2: a run launched with notify opt-out still owes the parent its re-check answer."""
        bot, parent_state, child_state, record = _setup(config, base_thread=250)
        import asyncio as _a
        blocker = _a.get_running_loop().create_future()
        bot._fork_task_tasks[record.task_id] = _a.ensure_future(blocker)
        record.emit_parent_callback = True
        record.notify_parent_on_completion = False
        await _send(bot, sender="parent", sender_route=parent_state.route)
        assert bot._owed_route_callbacks[child_state.route][0][2] == parent_state.route
        blocker.cancel()
        await bot.shutdown()
