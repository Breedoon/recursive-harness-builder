"""vault-b22t: queued input reaches a busy agent at its next tool boundary.

Model-free checks of the three pieces: the PostToolUse hook ends the CLI turn
(continue: false) while plain queued input waits, the runner then submits that
input as an ordinary query and carries on, and a stop keeps queued input.
"""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from claude_agent_sdk import TextBlock

from obs_agent.hooks import HookState, create_hook_matchers
from obs_agent.queueing import QueuedMessage
from obs_agent.runner import ConversationRunner, StatusEvent


def _hooks(config, state):
    matchers = create_hook_matchers(config, state)
    pre = matchers["PreToolUse"][0].hooks[0]
    post = matchers["PostToolUse"][0].hooks[0]
    failure = matchers["PostToolUseFailure"][0].hooks[0]
    return pre, post, failure


def _tool(event: str, tool_use_id: str) -> dict:
    return {
        "hook_event_name": event,
        "tool_name": "Bash",
        "tool_input": {"command": "true"},
        "tool_use_id": tool_use_id,
        "session_id": "s",
        "transcript_path": "/dev/null",
        "cwd": "/",
    }


@pytest.fixture
def soft_state():
    return HookState(soft_queue_delivery=True)


class TestSoftBoundaryHook:
    async def test_plain_queued_message_ends_the_turn_after_the_tool(self, config, soft_state):
        pre, post, _ = _hooks(config, soft_state)
        await pre(_tool("PreToolUse", "t1"), "t1", None)
        soft_state.enqueue(QueuedMessage("hi", 10))
        result = await post(_tool("PostToolUse", "t1"), "t1", None)
        assert result.get("continue_") is False
        assert soft_state.soft_queue_boundary is True
        # The input stays queued: the runner, not the hook, hands it over.
        assert soft_state.message_queue.qsize() == 1

    async def test_no_boundary_without_queued_input(self, config, soft_state):
        pre, post, _ = _hooks(config, soft_state)
        await pre(_tool("PreToolUse", "t1"), "t1", None)
        result = await post(_tool("PostToolUse", "t1"), "t1", None)
        assert result.get("continue_") is not False
        assert soft_state.soft_queue_boundary is False

    async def test_tool_denied_outside_obs_does_not_switch_the_boundary_off(self, config, soft_state):
        """review-1 B1: a settings hook can deny a tool; the CLI then fires no PostToolUse for it."""
        pre, post, _ = _hooks(config, soft_state)
        await pre(_tool("PreToolUse", "denied"), "denied", None)  # no PostToolUse follows
        await pre(_tool("PreToolUse", "t2"), "t2", None)
        soft_state.enqueue(QueuedMessage("hi", 10))
        result = await post(_tool("PostToolUse", "t2"), "t2", None)
        assert result.get("continue_") is False

    async def test_failed_tool_ends_the_turn_too(self, config, soft_state):
        _, _, failure = _hooks(config, soft_state)
        soft_state.enqueue(QueuedMessage("hi", 10))
        result = await failure(_tool("PostToolUseFailure", "a"), "a", None)
        assert result.get("continue_") is False

    async def test_reply_to_a_message_waits_for_the_turn_end(self, config, soft_state):
        pre, post, _ = _hooks(config, soft_state)
        await pre(_tool("PreToolUse", "t1"), "t1", None)
        soft_state.enqueue(QueuedMessage("reply", 11, 5))
        result = await post(_tool("PostToolUse", "t1"), "t1", None)
        assert result.get("continue_") is not False

    async def test_stopped_turn_gets_no_boundary(self, config, soft_state):
        pre, post, _ = _hooks(config, soft_state)
        await pre(_tool("PreToolUse", "t1"), "t1", None)
        soft_state.enqueue(QueuedMessage("hi", 10))
        soft_state.stop_requested_at = 1.0
        result = await post(_tool("PostToolUse", "t1"), "t1", None)
        assert result.get("continue_") is not False

    async def test_off_without_soft_delivery(self, config):
        state = HookState()
        matchers = create_hook_matchers(config, state)
        assert "PostToolUseFailure" not in matchers
        post = matchers["PostToolUse"][0].hooks[0]
        state.enqueue(QueuedMessage("hi", 10))
        result = await post(_tool("PostToolUse", "t1"), "t1", None)
        assert result.get("continue_") is not False


def _result(subtype="success"):
    message = MagicMock()
    message.content = []
    message.session_id = "sess-1"
    message.num_turns = 1
    message.total_cost_usd = 0.01
    message.duration_ms = 1
    message.usage = {}
    message.subtype = subtype
    message.is_error = False
    return message


def _text(text):
    return MagicMock(content=[TextBlock(text=text)], session_id="sess-1")


def _runner(config, state, client):
    from obs_agent.session import SessionManager

    manager = SessionManager(config=config, hook_state=state)
    manager.get_client = AsyncMock(return_value=client)
    manager.recover_poisoned_session_if_needed = AsyncMock(return_value=None)
    return ConversationRunner(manager, state, config)


class TestSoftBoundaryRunner:
    async def test_queued_input_is_submitted_and_the_task_continues(self, config, monkeypatch):
        recorded = []
        monkeypatch.setattr(
            "obs_agent.jsonl_replay.record_terminal_completion",
            lambda **kwargs: recorded.append(kwargs),
        )
        config.max_queue_continuations = 0  # soft continuations are not capped
        state = HookState(soft_queue_delivery=True)
        prompts: list[str] = []
        streams = [
            [_result()],  # turn ended by the hook at a tool boundary (no text)
            [_text("got it, carrying on"), _result()],
        ]
        client = AsyncMock()
        client.interrupt = AsyncMock()

        async def query(prompt):
            prompts.append(prompt)
            if len(prompts) == 1:
                state.enqueue(QueuedMessage("please also check X", 42))
                state.soft_queue_boundary = True  # what the PostToolUse hook does

        async def receive():
            for message in streams[len(prompts) - 1]:
                yield message

        client.query = AsyncMock(side_effect=query)
        client.receive_response = receive
        runner = _runner(config, state, client)
        events = [event async for event in runner.run("start the task")]

        assert len(prompts) == 2
        assert "please also check X" in prompts[1]
        assert "continue your task" in prompts[1]
        assert any(isinstance(e, StatusEvent) and e.type == "queue_delivered" for e in events)
        assert runner.remaining_pending == []
        assert state.soft_queue_boundary is False
        # Only the real end of the work is recorded as a completed answer.
        assert len(recorded) == 1

    async def test_soft_boundary_turn_is_not_a_silent_response(self, config):
        state = HookState(soft_queue_delivery=True)
        prompts: list[str] = []
        client = AsyncMock()

        async def query(prompt):
            prompts.append(prompt)
            if len(prompts) == 1:
                state.enqueue(QueuedMessage("more", 7))
                state.soft_queue_boundary = True

        async def receive():
            if len(prompts) == 1:
                yield _result()
            else:
                yield _text("done")
                yield _result()

        client.query = AsyncMock(side_effect=query)
        client.receive_response = receive
        runner = _runner(config, state, client)
        [event async for event in runner.run("go")]
        # No recovery prompt between the soft boundary and the queued input.
        assert len(prompts) == 2 and "[Queued message from user]: more" in prompts[1]

    async def test_stop_after_the_boundary_keeps_the_input(self, config):
        state = HookState(soft_queue_delivery=True)
        prompts: list[str] = []
        client = AsyncMock()

        async def query(prompt):
            prompts.append(prompt)
            state.enqueue(QueuedMessage("keep me", 8))
            state.soft_queue_boundary = True
            state.interrupt_requested = True  # /stop lands before the runner continues

        async def receive():
            yield _result()

        client.query = AsyncMock(side_effect=query)
        client.receive_response = receive
        runner = _runner(config, state, client)
        [event async for event in runner.run("go")]
        assert len(prompts) == 1
        assert [m.text for m in runner.remaining_pending] == ["keep me"]

    async def test_background_wait_wakes_on_queued_input(self, config):
        state = HookState(soft_queue_delivery=True)
        config.max_queue_continuations = 0
        config.bg_fork_timeout = 30
        never = asyncio.get_running_loop().create_future()
        state.background_tasks.add(never)
        prompts: list[str] = []
        client = AsyncMock()

        async def query(prompt):
            prompts.append(prompt)
            if len(prompts) == 2:
                state.background_tasks.discard(never)

        async def receive():
            yield _text("ok")
            yield _result()

        client.query = AsyncMock(side_effect=query)
        client.receive_response = receive
        runner = _runner(config, state, client)

        async def later():
            await asyncio.sleep(0.05)
            state.enqueue(QueuedMessage("while waiting", 9))

        feeder = asyncio.create_task(later())
        await asyncio.wait_for(_drain(runner.run("go")), 5)
        await feeder
        never.cancel()
        assert len(prompts) == 2 and "while waiting" in prompts[1]


async def _drain(generator):
    return [event async for event in generator]


# --- Telegram adapter -------------------------------------------------------

from obs_agent.telegram import TelegramBot, TelegramRoute, _ForkTaskRecord  # noqa: E402

_PARENT = TelegramRoute(chat_id=67890, thread_id=None)


def _bot(config) -> TelegramBot:
    return TelegramBot(config, fragment_gap=0.05, enable_background_poller=False)


def _child_record(route: TelegramRoute, task_id: str) -> _ForkTaskRecord:
    return _ForkTaskRecord(
        task_id=task_id,
        parent_route=_PARENT,
        parent_session_id_at_launch="sid-parent",
        parent_source_uuid="uuid-parent",
        child_route=route,
        child_session_id="sid-child",
        prompt="p",
        description="worker",
        status="launched",
        is_fork=False,
        team_name="2026-10-16-00-00-team",
        agent_name="worker",
    )


class TestTelegramAdapter:
    async def test_routes_use_next_tool_delivery(self, config):
        bot = _bot(config)
        state = bot._get_state(TelegramRoute(chat_id=1, thread_id=2), topic_title="t")
        assert state.hook_state.soft_queue_delivery is True

    async def test_blocking_task_output_returns_early_for_queued_input(self, config):
        bot = _bot(config)
        caller = bot._get_state(_PARENT, topic_title="parent")
        record = _child_record(TelegramRoute(chat_id=67890, thread_id=5), "w1")
        bot._fork_tasks_by_id[record.task_id] = record
        gate = asyncio.Event()
        child = asyncio.create_task(gate.wait())
        bot._fork_task_tasks[record.task_id] = child
        bot._resolve_task_lookup = lambda **kwargs: record  # type: ignore[method-assign]
        waiter = asyncio.create_task(
            bot._fork_task_output(route=_PARENT, args={"task_id": "w1", "block": True, "timeout": 60000})
        )
        await asyncio.sleep(0.02)
        assert not waiter.done()
        caller.hook_state.enqueue(QueuedMessage("Daniel: stop waiting", 77))
        result = await asyncio.wait_for(waiter, 1)
        assert result["tool_use_result"]["retrieval_status"] == "not_ready"
        assert "queued" in result["content"][0]["text"]
        assert not child.done()  # the child keeps running
        assert bot._cli_parent_waits == {}
        gate.set()
        await child

    async def test_blocking_task_output_keeps_waiting_for_a_reply(self, config):
        bot = _bot(config)
        caller = bot._get_state(_PARENT, topic_title="parent")
        record = _child_record(TelegramRoute(chat_id=67890, thread_id=6), "w2")
        bot._fork_tasks_by_id[record.task_id] = record
        gate = asyncio.Event()
        bot._fork_task_tasks[record.task_id] = asyncio.create_task(gate.wait())
        bot._resolve_task_lookup = lambda **kwargs: record  # type: ignore[method-assign]
        waiter = asyncio.create_task(
            bot._fork_task_output(route=_PARENT, args={"task_id": "w2", "block": True, "timeout": 300})
        )
        await asyncio.sleep(0.02)
        caller.hook_state.enqueue(QueuedMessage("a reply", 78, 3))
        result = await asyncio.wait_for(waiter, 2)
        assert result["tool_use_result"]["retrieval_status"] == "timeout"
        gate.set()

    async def test_held_notices_do_not_start_a_turn_but_a_person_does(self, config, monkeypatch):
        bot = _bot(config)
        state = bot._get_state(TelegramRoute(chat_id=67890, thread_id=9), topic_title="w")
        bot._bot_for_state = lambda _state: MagicMock()
        state.pending_messages = [QueuedMessage("(System notification: teammate)")]
        bot._hold_kept_notices(state, state.pending_messages)
        run = AsyncMock()
        monkeypatch.setattr(bot, "_run_and_send", run)
        monkeypatch.setattr(bot, "_poll_team_worker_inbox_wakes", AsyncMock())
        await bot._poll_background_queues_once()
        assert state.route not in bot._background_delivery_tasks
        await bot._deliver_background_queue(state)
        run.assert_not_awaited()
        assert len(state.pending_messages) == 1  # kept

        state.hook_state.enqueue(QueuedMessage("Daniel: carry on", 90))
        await bot._poll_background_queues_once()
        assert state.route in bot._background_delivery_tasks
        await bot._background_delivery_tasks[state.route]
        run.assert_awaited_once()

    async def test_a_notice_after_the_stop_still_wakes_the_agent(self, config, monkeypatch):
        """review-1 B2: only notices kept at the stop wait; later ones wake the agent."""
        bot = _bot(config)
        state = bot._get_state(TelegramRoute(chat_id=67890, thread_id=10), topic_title="w")
        bot._bot_for_state = lambda _state: MagicMock()
        state.pending_messages = [QueuedMessage("(System notification: kept)")]
        bot._hold_kept_notices(state, state.pending_messages)
        run = AsyncMock()
        monkeypatch.setattr(bot, "_run_and_send", run)
        monkeypatch.setattr(bot, "_poll_team_worker_inbox_wakes", AsyncMock())
        state.hook_state.enqueue(QueuedMessage("(System notification: new child result)"))
        await bot._poll_background_queues_once()
        assert state.route in bot._background_delivery_tasks
        await bot._background_delivery_tasks[state.route]
        run.assert_awaited_once()


class TestResetSessionKeepsQueuedInput:
    async def test_reset_schedule_carries_queued_input_into_the_fresh_session(self, config):
        """obs-16: a reset_session fire must not discard a queued message."""
        from tests.test_schedule_prompt_file import _bot as _sbot, _fire, _record

        bot, route = _sbot(config, 9301)
        state = bot._get_state(route)
        state.pending_messages = [QueuedMessage("pending one", 31)]
        state.hook_state.enqueue(QueuedMessage("queued reply", 32, 7))
        record = _record(route, prompt="wake", reset_session=True)
        bot._register_topic_schedule(record)
        async def fake_reset(target):  # what _reset_route_state does to the queues
            target.pending_messages.clear()
            target.hook_state.reset()

        with patch.object(bot, "_reset_route_state", new=AsyncMock(side_effect=fake_reset)) as reset_mock:
            ran, run_mock, _ = await _fire(bot, record)
        reset_mock.assert_awaited_once()
        run_mock.assert_awaited_once()
        assert [m.text for m in state.pending_messages] == ["pending one", "queued reply"]
        assert all(m.reply_to_message_id is None for m in state.pending_messages)
