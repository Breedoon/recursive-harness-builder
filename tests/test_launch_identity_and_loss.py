"""ops-641.3: launched children either get a resolvable identity and a live route, or the
launch fails at the call with nothing half-alive.

Two production cases on 2026-12-01:

* The supervisor launched with agent_name ``b41d7e9d27-codex-reset-supervisor-terra`` and
  display name "Codex reset work supervisor (Terra)" appeared in lineage-derived lookups
  (search_team, its children's parent name) as ``b41d7e9d27-codex-reset-work-supervisor-terra``,
  a name with no binding, so its children could not message it.
* ``ca7f56c6e7-mid-turn-message-delivery-owner``: Telegram answered "Message thread not found"
  to the child service message one second after the topic was created; OBS dropped the route,
  AgentTask still answered "launched", and the child then failed with
  "child route unavailable before launch".
"""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from obs_agent.lineage import agent_name_for_lineage, parse_obs_bootstrap_xml
from obs_agent.telegram import TelegramBot, TelegramRoute

_GAP = 0.05
_TEAM = "2026-03-31-10-00-root"


def _parent(bot: TelegramBot, *, thread_id: int = 333):
    route = TelegramRoute(chat_id=-10067890, thread_id=None)
    state = bot._get_state(route)
    state.last_bot = MagicMock()
    state.last_bot.create_forum_topic = AsyncMock(return_value=MagicMock(message_thread_id=thread_id))
    state.last_bot.send_message = AsyncMock(
        side_effect=[MagicMock(message_id=920), MagicMock(message_id=921), MagicMock(message_id=922)]
    )
    state.session_manager.set_session_id("sid-root")
    state.agent_lineage = ("Root",)
    return route, state


async def _launch(bot, route, **extra):
    with patch("obs_agent.telegram.fork_session_jsonl"), patch.object(
        bot, "_execute_fork_task", new_callable=AsyncMock
    ):
        return await bot._launch_fork_task(
            route=route,
            args={"prompt": "go", "fork": False, "team_name": _TEAM, **extra},
        )


async def test_explicit_agent_name_is_the_lineage_name(config):
    bot = TelegramBot(config, fragment_gap=_GAP, enable_background_poller=False)
    route, _ = _parent(bot)
    parent_hash = agent_name_for_lineage(("Root", "x")).split("-", 1)[0]
    explicit = f"{parent_hash}-codex-reset-supervisor-terra"

    await _launch(bot, route, display_name="Codex reset work supervisor (Terra)", agent_name=explicit)

    child = bot._get_state(TelegramRoute(chat_id=-10067890, thread_id=333), create=False)
    assert child is not None
    bootstrap = parse_obs_bootstrap_xml(child.pending_obs_bootstrap)
    # The name every ancestor/parent lookup recomputes from the lineage is the explicit one.
    assert agent_name_for_lineage(bootstrap.lineage) == explicit
    assert bootstrap.agent_name == explicit
    assert bot._recipient_delivery_status(team_name=_TEAM, agent_name=explicit)["deliverable"]
    # Its children's bootstraps name it as their parent under the same name.
    assert bootstrap.lineage[-1] == "codex-reset-supervisor-terra"
    await bot.shutdown()


async def test_explicit_agent_name_with_foreign_hash_fails_before_any_topic(config):
    bot = TelegramBot(config, fragment_gap=_GAP, enable_background_poller=False)
    route, state = _parent(bot)

    with pytest.raises(ValueError, match="must be"):
        await _launch(bot, route, display_name="Worker", agent_name="0123456789-worker")

    state.last_bot.create_forum_topic.assert_not_awaited()
    assert bot._get_state(TelegramRoute(chat_id=-10067890, thread_id=333), create=False) is None
    await bot.shutdown()


async def test_route_lost_during_launch_fails_the_call(config):
    bot = TelegramBot(config, fragment_gap=_GAP, enable_background_poller=False)
    route, state = _parent(bot, thread_id=444)
    child_route = TelegramRoute(chat_id=-10067890, thread_id=444)
    real_notice = bot._send_task_launch_notice

    async def notice_then_topic_reported_missing(*, route, **kwargs):
        if route == child_route:
            # What _enqueue_send does on _TopicDeletedError for the child service message.
            await bot._drop_route_state(child_route, terminal_status="failed")
            return []
        return await real_notice(route=route, **kwargs)

    with patch.object(bot, "_send_task_launch_notice", side_effect=notice_then_topic_reported_missing):
        with pytest.raises(RuntimeError, match="lost during launch"):
            await _launch(bot, route, display_name="Worker")

    assert not bot._fork_tasks_by_id, "no task record may be left for a child that cannot run"
    assert not state.active_fork_task_ids
    await bot.shutdown()


async def test_run_without_route_leaves_no_worker_binding(config):
    """Live E2E 2026-12-02: a child whose topic was really deleted was woken by an inbox
    message; the wake re-registered it as "launched", the run then found no route and
    failed, and the stale binding kept it half-alive in team_worker_state / search_team."""
    from obs_agent.telegram import _ForkTaskRecord

    bot = TelegramBot(config, fragment_gap=_GAP, enable_background_poller=False)
    parent_route, parent_state = _parent(bot)
    child_route = TelegramRoute(chat_id=-10067890, thread_id=555)
    record = _ForkTaskRecord(
        task_id="task-dead", parent_route=parent_route, parent_session_id_at_launch="sid-root",
        parent_source_uuid="", child_route=child_route, child_session_id="sid-dead", prompt="wake",
        description="Dead", status="launched", is_fork=False, launch_tool_name="AgentTask",
        team_name=_TEAM, agent_name="0123456789-dead",
    )
    bot._fork_tasks_by_id[record.task_id] = record
    bot._fork_task_by_child_route[child_route] = record.task_id
    bot._register_team_worker_record(record)  # what the wake path does before the run
    assert bot._resolve_team_worker_record(team_name=_TEAM, agent_name="0123456789-dead") is record

    await bot._execute_fork_task(record.task_id)  # no route state for child_route

    assert record.status == "failed"
    assert bot._resolve_team_worker_record(team_name=_TEAM, agent_name="0123456789-dead") is None
    import sqlite3

    with sqlite3.connect(bot._state_store._db_path) as conn:
        rows = conn.execute("SELECT status FROM team_worker_state WHERE task_id='task-dead'").fetchall()
    assert rows == []
    assert child_route not in bot._fork_task_by_child_route
    await bot.shutdown()
