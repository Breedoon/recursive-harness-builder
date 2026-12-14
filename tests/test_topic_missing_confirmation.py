"""ops-641.3: a transient "topic missing" answer must not drop a live agent's route.

Telegram answers ``Topic_deleted`` / ``Message thread not found`` for topics that exist,
mostly within seconds of their creation. On 2026-12-01 15:40:37Z OBS dropped the route
state of a freshly launched child on one such answer; the child's turn kept running for six
minutes and its later sends to the same topic succeeded, but it had lost its route binding
(incoming inbox messages: "no route binding"; AgentTask: "ForkTask is only available inside
an active Telegram topic"). Across 2026-11-28..12-01, 103 of 151 such answers were followed
by a successful send to the same topic.
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

from telegram.error import BadRequest

from obs_agent.telegram import TelegramBot, TelegramRoute, _PRIORITY_ASSISTANT

_ROUTE = TelegramRoute(chat_id=-1003780712622, thread_id=1010550)


def _bot(config) -> TelegramBot:
    bot = TelegramBot(config, fragment_gap=0.05, enable_background_poller=False)
    bot._topic_missing_confirm_delays = (0.01, 0.01)
    bot._transport_base_chat_interval_seconds = 0.0
    bot._drop_route_state = AsyncMock()
    bot._send_bounce_backs_for_dead_agent = AsyncMock()
    return bot


def _sender(*outcomes):
    calls = iter(outcomes)

    async def send_message(**kwargs):
        outcome = next(calls)
        if isinstance(outcome, Exception):
            raise outcome
        return SimpleNamespace(message_id=outcome)

    return SimpleNamespace(send_message=AsyncMock(side_effect=send_message))


async def _send(bot, primary):
    return await bot._enqueue_send(
        route=_ROUTE,
        text="hello",
        disable_notification=True,
        parse_mode=None,
        reply_to_message_id=None,
        fallback_bot=primary,
        priority=_PRIORITY_ASSISTANT,
    )


async def test_other_sender_is_asked_before_topic_is_declared_missing(config):
    bot = _bot(config)
    primary = _sender(BadRequest("Topic_deleted"))
    secondary = _sender(42)
    bot._sender_bots = [secondary]

    sent = await _send(bot, primary)

    assert sent.message_id == 42
    bot._drop_route_state.assert_not_awaited()


async def test_transient_topic_missing_recovers_without_dropping_route(config):
    bot = _bot(config)
    primary = _sender(BadRequest("Topic_deleted"), BadRequest("Message thread not found"), 7)
    bot._sender_bots = []

    sent = await _send(bot, primary)

    assert sent.message_id == 7
    bot._drop_route_state.assert_not_awaited()
    bot._send_bounce_backs_for_dead_agent.assert_not_awaited()


async def test_persistently_missing_topic_still_drops_route(config):
    bot = _bot(config)
    primary = _sender(*[BadRequest("Message thread not found")] * 3)
    bot._sender_bots = []

    sent = await _send(bot, primary)

    assert sent is None
    assert primary.send_message.await_count == 3
    bot._drop_route_state.assert_awaited_once_with(_ROUTE, terminal_status="failed")
    bot._send_bounce_backs_for_dead_agent.assert_awaited_once_with(_ROUTE, skip_senders=set())
