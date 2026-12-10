"""obs-113 targeted check: every interrupted local route gets exactly one
resume turn after a restart, paced, and routes still waiting to resume survive
a second restart or /shutdown_autoresume.

Incident shape (2026-12-09 23:30Z): ten local GLM routes in the marker; the
first resumed turn (a supervisor waiting on workers) ran for hours and the old
chain waited for it, so three routes started 2.5-4.3 h late and the rest never
did; routes waiting in the chain were left out of the next marker.

Run: PYTHONPATH=src python -m pytest -q -p no:cacheprovider tests/test_obs113_local_resume.py
"""

from __future__ import annotations

import asyncio
import time
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from obs_agent import maintenance_restart as maint
from obs_agent.telegram import TelegramBot, TelegramRoute, _ForkTaskRecord

_GAP = 0.05


def _bot(config) -> TelegramBot:
    return TelegramBot(config, fragment_gap=_GAP, enable_background_poller=False)


def _marker(entries, *, requested_at=None):
    return maint.ResumeMarker(
        requested_at=time.time() if requested_at is None else requested_at,
        source="test",
        entries=entries,
    )


def _busy_child(bot: TelegramBot, route: TelegramRoute, *, sid: str, model: str | None = None):
    state = bot._get_state(route, topic_title="Worker")
    state.session_manager.set_session_id(sid)
    bot._bind_state_session(state)
    if model:
        state.session_manager.model_override = model
    state.busy = True
    return state


def _record(child_route: TelegramRoute, *, task_id: str, sid: str) -> _ForkTaskRecord:
    return _ForkTaskRecord(
        task_id=task_id,
        parent_route=TelegramRoute(chat_id=67890, thread_id=None),
        parent_session_id_at_launch="sid-parent",
        parent_source_uuid="uuid-parent",
        child_route=child_route,
        child_session_id=sid,
        prompt="original prompt",
        description="worker",
        status="launched",
        is_fork=True,
        launch_tool_name="AgentTask",
        team_name="team-m1",
        agent_name=f"agent-{task_id}",
        idle_ready=False,
        emit_parent_callback=True,
    )


def _gated_resume(order, gates, turns):
    async def fake_resume(entry, *, requested_at, **_kwargs):
        order.append(f"start:{entry.session_id}")

        async def turn():
            await gates[entry.session_id].wait()
            order.append(f"end:{entry.session_id}")

        turns[entry.session_id] = asyncio.create_task(turn())
        return turns[entry.session_id]

    return fake_resume


def _local_entries(*sids):
    return [
        maint.ResumeEntry(chat_id=1, thread_id=index + 1, session_id=sid, is_local=True)
        for index, sid in enumerate(sids)
    ]


@pytest.mark.asyncio
async def test_next_local_resume_starts_when_previous_turn_ends(config, monkeypatch):
    monkeypatch.setenv("OBS_MAINTENANCE_RESUME_LOCAL_MAX_WAIT_SECONDS", "30")
    bot = _bot(config)
    order: list[str] = []
    gates = {"a": asyncio.Event(), "b": asyncio.Event()}
    turns: dict[str, asyncio.Task] = {}
    marker = _marker(_local_entries("a", "b"))
    with patch.object(bot, "_resume_maintenance_entry", side_effect=_gated_resume(order, gates, turns)):
        runner = asyncio.create_task(bot._run_maintenance_resume(marker))
        await asyncio.sleep(0.05)
        assert order == ["start:a"]
        gates["a"].set()
        await asyncio.sleep(0.05)
        assert order == ["start:a", "end:a", "start:b"]
        await asyncio.wait_for(runner, 1)  # the last route has started: nothing left to pace
        gates["b"].set()
        await turns["b"]
    assert order[-1] == "end:b"


@pytest.mark.asyncio
async def test_long_local_turn_does_not_hold_the_other_local_resumes(config, monkeypatch):
    # obs-113: 2026-12-09 23:30Z, one resumed supervisor turn ran for hours and
    # the other local routes waited behind it. The chain now moves on after
    # the stagger without cancelling the long turn.
    monkeypatch.setenv("OBS_MAINTENANCE_RESUME_LOCAL_MAX_WAIT_SECONDS", "0.1")
    bot = _bot(config)
    order: list[str] = []
    gates = {sid: asyncio.Event() for sid in "abc"}
    turns: dict[str, asyncio.Task] = {}
    marker = _marker(_local_entries("a", "b", "c"))
    with patch.object(bot, "_resume_maintenance_entry", side_effect=_gated_resume(order, gates, turns)):
        runner = asyncio.create_task(bot._run_maintenance_resume(marker))
        await asyncio.sleep(0.05)
        assert order == ["start:a"]  # paced: b waits for the stagger
        await asyncio.sleep(0.3)
        assert order == ["start:a", "start:b", "start:c"]
        await asyncio.wait_for(runner, 1)  # the chain ends once every route has started
        assert not any(turn.done() for turn in turns.values())
        for gate in gates.values():
            gate.set()
        await asyncio.gather(*turns.values())
    assert not any(turn.cancelled() for turn in turns.values())


@pytest.mark.asyncio
async def test_stopped_or_failed_local_resume_does_not_break_the_chain(config, monkeypatch):
    monkeypatch.setenv("OBS_MAINTENANCE_RESUME_LOCAL_MAX_WAIT_SECONDS", "30")
    bot = _bot(config)
    order: list[str] = []
    gates = {sid: asyncio.Event() for sid in "abc"}
    turns: dict[str, asyncio.Task] = {}
    gated = _gated_resume(order, gates, turns)

    async def fake_resume(entry, **kwargs):
        if entry.session_id == "b":
            order.append("fail:b")
            raise RuntimeError("boom")
        return await gated(entry, **kwargs)

    marker = _marker(_local_entries("a", "b", "c"))
    with patch.object(bot, "_resume_maintenance_entry", side_effect=fake_resume):
        runner = asyncio.create_task(bot._run_maintenance_resume(marker))
        await asyncio.sleep(0.05)
        turns["a"].cancel()  # /stop on the first resumed turn
        await asyncio.sleep(0.05)
        assert order == ["start:a", "fail:b", "start:c"]
        gates["c"].set()
        await asyncio.wait_for(runner, 1)
    assert bot._pending_resume_entries == {}


def test_local_max_wait_default_and_overrides(monkeypatch):
    monkeypatch.delenv("OBS_MAINTENANCE_RESUME_LOCAL_MAX_WAIT_SECONDS", raising=False)
    assert maint.local_resume_max_wait_from_env() == maint.DEFAULT_LOCAL_RESUME_MAX_WAIT_SECONDS == 300.0
    monkeypatch.setenv("OBS_MAINTENANCE_RESUME_LOCAL_MAX_WAIT_SECONDS", "0")
    assert maint.local_resume_max_wait_from_env() == 0.0
    for junk in ("junk", "-5", "nan", "inf"):
        monkeypatch.setenv("OBS_MAINTENANCE_RESUME_LOCAL_MAX_WAIT_SECONDS", junk)
        assert maint.local_resume_max_wait_from_env() == 300.0


# --- obs-113: routes still waiting to resume survive the next restart --------


@pytest.mark.asyncio
async def test_waiting_resumes_are_carried_into_the_next_marker_and_shutdown(config, monkeypatch):
    monkeypatch.setenv("OBS_MAINTENANCE_RESUME_LOCAL_MAX_WAIT_SECONDS", "30")
    bot = _bot(config)
    order: list[str] = []
    gates = {sid: asyncio.Event() for sid in "abc"}
    turns: dict[str, asyncio.Task] = {}
    entries = _local_entries("a", "b", "c")
    entries[2].inflight_prompt = "original request"
    entries[2].queued = [maint.QueuedEntry(text="queued before", telegram_message_id=4)]
    marker = _marker(entries)
    with patch.object(bot, "_resume_maintenance_entry", side_effect=_gated_resume(order, gates, turns)):
        runner = asyncio.create_task(bot._run_maintenance_resume(marker))
        await asyncio.sleep(0.05)
        assert order == ["start:a"]
        # A second restart now: b and c have not started and are not busy.
        carried = bot._collect_maintenance_entries()
        assert sorted(e.session_id for e in carried) == ["b", "c"]
        c = next(e for e in carried if e.session_id == "c")
        assert c.inflight_prompt == "original request" and c.queued[0].text == "queued before"
        assert c.is_local is True
        path, written = bot.write_maintenance_marker(source="test")
        assert sorted(e.session_id for e in written) == ["b", "c"]
        staged = bot._stage_shutdown(autoresume=True, source="test", requested_at=time.time())
        assert sorted(e.session_id for e in staged) == ["b", "c"]
        reread, _ = maint.consume_marker(maint.shutdown_marker_path(bot._state_dir()), max_age_seconds=None)
        assert sorted(e.session_id for e in reread.entries) == ["b", "c"]
        gates["a"].set()
        await asyncio.sleep(0.05)
        assert sorted(e.session_id for e in bot._collect_maintenance_entries()) == ["c"]
        gates["b"].set()
        await asyncio.sleep(0.05)
        gates["c"].set()
        await asyncio.wait_for(runner, 1)
    assert bot._collect_maintenance_entries() == []


@pytest.mark.asyncio
async def test_carried_entry_is_not_duplicated_and_stops_win(config, monkeypatch):
    monkeypatch.setenv("OBS_MAINTENANCE_RESUME_LOCAL_MAX_WAIT_SECONDS", "30")
    bot = _bot(config)
    busy = TelegramRoute(chat_id=1, thread_id=2)
    stopped = TelegramRoute(chat_id=1, thread_id=3)
    _busy_child(bot, busy, sid="b", model="local-sparks-glm")
    stopped_state = bot._get_state(stopped, topic_title="Stopped")
    stopped_state.hook_state.stop_latched_at = time.time()
    bot._pending_resume_entries = {
        busy: maint.ResumeEntry(chat_id=1, thread_id=2, session_id="b-old", is_local=True),
        stopped: maint.ResumeEntry(chat_id=1, thread_id=3, session_id="c", is_local=True),
    }
    entries = bot._collect_maintenance_entries()
    # One entry per route: while a resume entry is not yet handed to its turn
    # it wins over the live one (whose queued input is not on the route yet);
    # the stopped one is dropped.
    assert [(e.thread_id, e.session_id) for e in entries] == [(2, "b-old")]
    assert stopped not in bot._pending_resume_entries


def test_waiting_child_counts_as_in_flight_for_its_parent(config):
    bot = _bot(config)
    child = TelegramRoute(chat_id=1, thread_id=7)
    rec = _record(child, task_id="t-wait", sid="s7")
    bot._fork_tasks_by_id[rec.task_id] = rec
    bot._fork_task_by_child_route[child] = rec.task_id
    bot._pending_resume_entries[child] = maint.ResumeEntry(
        chat_id=1, thread_id=7, session_id="s7", task_id="t-wait", is_local=True
    )
    assert "t-wait" in bot._collect_inflight_task_ids()
    rec.terminal_request = "stopped"
    assert "t-wait" not in bot._collect_inflight_task_ids()


@pytest.mark.asyncio
async def test_any_turn_start_clears_the_waiting_resume(config):
    from obs_agent import telegram as telegram_mod

    bot = _bot(config)
    route = TelegramRoute(chat_id=1, thread_id=2)
    state = bot._get_state(route, topic_title="Worker")
    state.session_manager.set_session_id("sid")
    bot._pending_resume_entries[route] = maint.ResumeEntry(chat_id=1, thread_id=2, session_id="sid", is_local=True)
    bot._resolve_session_for_trigger = AsyncMock(return_value=(True, None))
    with patch.object(telegram_mod._event_tap, "emit_route", side_effect=RuntimeError("stop-here")):
        with pytest.raises(RuntimeError, match="stop-here"):
            await bot._run_and_send(state=state, user_text="inbox wake", bot=MagicMock())
    assert route not in bot._pending_resume_entries
    assert bot._collect_maintenance_entries()[0].session_id == "sid"  # now collected as busy, once


@pytest.mark.asyncio
async def test_restart_with_carried_entries_resumes_them_and_skips_their_notice(config, monkeypatch):
    # End to end through the files: entries carried into the marker are
    # resumed after the next start, and their parents get no "not resumed"
    # notice (obs-105 skips routes that are in the marker).
    monkeypatch.setenv("OBS_MAINTENANCE_RESUME_LOCAL_MAX_WAIT_SECONDS", "0")
    first = _bot(config)
    first._pending_resume_entries = {
        TelegramRoute(chat_id=1, thread_id=n): maint.ResumeEntry(chat_id=1, thread_id=n, session_id=f"s{n}", is_local=True)
        for n in (5, 6)
    }
    first.write_maintenance_marker(source="test")
    restored = _bot(config)
    started: list[str] = []

    async def fake_resume(entry, **_kwargs):
        started.append(entry.session_id)
        return None

    with patch.object(restored, "_resume_maintenance_entry", side_effect=fake_resume), patch.object(
        restored, "_start_restart_interrupted_notices", wraps=restored._start_restart_interrupted_notices
    ) as notices:
        task = restored.start_maintenance_resume(include_crash=False)
        await asyncio.wait_for(task, 1)
    assert started == ["s5", "s6"]
    passed = notices.call_args.args[0]
    assert sorted(e.session_id for e in passed.entries) == ["s5", "s6"]


@pytest.mark.asyncio
async def test_first_model_response_starts_the_next_local_resume(config, monkeypatch):
    # The pacing signal: the previous resume's first TurnEnd (its restore or
    # prefill is done), not the end of its whole turn and not a fixed timer.
    monkeypatch.setenv("OBS_MAINTENANCE_RESUME_LOCAL_MAX_WAIT_SECONDS", "30")
    bot = _bot(config)
    order: list[str] = []
    gates = {sid: asyncio.Event() for sid in "ab"}
    turns: dict[str, asyncio.Task] = {}
    marker = _marker(_local_entries("a", "b"))
    with patch.object(bot, "_resume_maintenance_entry", side_effect=_gated_resume(order, gates, turns)):
        runner = asyncio.create_task(bot._run_maintenance_resume(marker))
        await asyncio.sleep(0.1)
        assert order == ["start:a"]
        bot._resume_first_response[TelegramRoute(chat_id=1, thread_id=1)].set()  # what TurnEnd does
        await asyncio.sleep(0.05)
        assert order == ["start:a", "start:b"]
        await asyncio.wait_for(runner, 1)
        assert not turns["a"].done()
        for gate in gates.values():
            gate.set()
        await asyncio.gather(*turns.values())
    assert bot._resume_first_response == {}


# --- the incident, through the real resume path ------------------------------

LOCAL = [TelegramRoute(chat_id=-100, thread_id=n) for n in range(1, 11)]
HOSTED = [TelegramRoute(chat_id=-100, thread_id=n) for n in range(101, 105)]
LOCAL_MODEL = "local-sparks-glm-5.3-flash-uncensored"


def _midturn_fleet(bot: TelegramBot) -> None:
    for route in LOCAL:
        _busy_child(bot, route, sid=f"s{route.thread_id}", model=LOCAL_MODEL)
        bot._persist_state_for_route(route)
    for route in HOSTED:
        _busy_child(bot, route, sid=f"s{route.thread_id}", model="claude-opus-5-5")
        bot._persist_state_for_route(route)


class _Turns:
    """Fake _run_and_send: records resume turns; the first local turn never ends."""

    def __init__(self, bot: TelegramBot, forever: TelegramRoute):
        self.bot = bot
        self.forever = forever
        self.release = asyncio.Event()
        self.started: list[tuple[float, TelegramRoute]] = []

    async def __call__(self, *, state, user_text, **_kwargs):
        assert "restarted for maintenance" in user_text or "shutdown recovery" in user_text or "auto-resume" in user_text
        self.started.append((time.monotonic(), state.route))
        if state.route == self.forever:
            await self.release.wait()
        else:
            await asyncio.sleep(0.5)


async def _start(bot: TelegramBot, turns: _Turns):
    await bot.initialize_runtime()
    bot._primary_bot = MagicMock()
    send = patch.object(bot, "_send_system_html_message", AsyncMock(return_value=[]))
    run = patch.object(bot, "_run_and_send", turns)
    send.start()
    run.start()
    return [send, run]


@pytest.mark.asyncio
async def test_incident_every_route_resumes_once_across_a_second_restart_and_a_shutdown(config, monkeypatch):
    monkeypatch.setenv("OBS_MAINTENANCE_RESUME_STAGGER_SECONDS", "0")
    monkeypatch.setenv("OBS_MAINTENANCE_RESUME_LOCAL_MAX_WAIT_SECONDS", "0.3")
    first = _bot(config)
    _midturn_fleet(first)
    _path, entries = first.write_maintenance_marker(source="restart-1")
    assert sum(e.is_local for e in entries) == 10 and len(entries) == 14
    await first.shutdown()

    # Restart 1: the chain starts; the first local turn never ends.
    second = _bot(config)
    turns2 = _Turns(second, forever=LOCAL[0])
    patches = await _start(second, turns2)
    try:
        resume = second.start_maintenance_resume(include_crash=False)
        await asyncio.sleep(1.05)  # ~4 local starts at 0.3 s pacing
        started2 = [route for _t, route in turns2.started]
        assert set(HOSTED) <= set(started2)
        local2 = [route for route in started2 if route in LOCAL]
        assert local2[0] == LOCAL[0] and 3 <= len(local2) <= 5, local2
        gaps = [b - a for (a, ra), (b, rb) in zip(turns2.started, turns2.started[1:]) if ra in LOCAL and rb in LOCAL]
        assert all(gap >= 0.25 for gap in gaps), gaps  # paced, not flooded
        # Restart 2 mid-chain: the waiting locals are carried, the running ones collected live.
        _path, entries2 = second.write_maintenance_marker(source="restart-2")
        routes2 = {TelegramRoute(chat_id=e.chat_id, thread_id=e.thread_id) for e in entries2}
        assert len(entries2) == len(routes2)  # no duplicates
        finished = {route for route in local2 if not second._get_state(route, create=False).busy}
        assert finished and LOCAL[0] not in finished
        # Every local route is either done with its one resume turn or in the next marker.
        assert set(LOCAL) - finished == {route for route in routes2 if route in LOCAL}
        resume.cancel()
        turns2.release.set()
    finally:
        for p in patches:
            p.stop()
    await second.shutdown()

    # Restart 3 starts from restart 2's marker: the locals that never started
    # get their one resume now, paced again.
    third = _bot(config)
    turns3 = _Turns(third, forever=LOCAL[0])
    patches = await _start(third, turns3)
    notices = patch.object(third, "_notify_restart_interrupted_children", AsyncMock())
    notified = notices.start()
    try:
        monkeypatch.setenv("OBS_MAINTENANCE_RESUME_LOCAL_MAX_WAIT_SECONDS", "0.05")
        resume = third.start_maintenance_resume(include_crash=False)
        await asyncio.wait_for(resume, 5)
        started3 = [route for _t, route in turns3.started if route in LOCAL]
        assert len(started3) == len(set(started3))  # exactly one each
        # Never started before: resumed now. Finished before: not resumed again.
        assert set(started3) == set(LOCAL) - finished
        notified.assert_not_called()  # no "not resumed" notice for carried routes
        # A /shutdown_autoresume now, with nothing pending, carries nothing stale.
        assert third._pending_resume_entries == {}
        turns3.release.set()
    finally:
        notices.stop()
        for p in patches:
            p.stop()
    await third.shutdown()


@pytest.mark.asyncio
async def test_incident_shutdown_autoresume_mid_chain_keeps_the_waiting_routes(config, monkeypatch):
    monkeypatch.setenv("OBS_MAINTENANCE_RESUME_STAGGER_SECONDS", "0")
    monkeypatch.setenv("OBS_MAINTENANCE_RESUME_LOCAL_MAX_WAIT_SECONDS", "30")
    first = _bot(config)
    _midturn_fleet(first)
    first.write_maintenance_marker(source="restart-1")
    await first.shutdown()

    second = _bot(config)
    turns = _Turns(second, forever=LOCAL[0])
    patches = await _start(second, turns)
    try:
        resume = second.start_maintenance_resume(include_crash=False)
        await asyncio.sleep(0.3)
        assert [route for _t, route in turns.started if route in LOCAL] == [LOCAL[0]]
        staged = second._stage_shutdown(autoresume=True, source="telegram:/shutdown_autoresume", requested_at=time.time())
        routes = {TelegramRoute(chat_id=e.chat_id, thread_id=e.thread_id) for e in staged}
        assert set(LOCAL) <= routes
        marker = maint.peek_marker(maint.shutdown_marker_path(second._state_dir()), max_age_seconds=None)
        assert {e.thread_id for e in marker.entries if e.is_local} == {r.thread_id for r in LOCAL}
        resume.cancel()
        turns.release.set()
    finally:
        for p in patches:
            p.stop()
    await second.shutdown()


# --- races found by the independent review ------------------------------------


def _three_locals(bot: TelegramBot):
    routes = LOCAL[:3]
    for route in routes:
        _busy_child(bot, route, sid=f"s{route.thread_id}", model=LOCAL_MODEL)
        bot._get_state(route, create=False).busy = False  # restored routes are idle
    return routes


async def _resume_with(bot, routes, turns, **entry_kwargs):
    entries = [
        maint.ResumeEntry(chat_id=r.chat_id, thread_id=r.thread_id, session_id=f"s{r.thread_id}", is_local=True, **entry_kwargs)
        for r in routes
    ]
    return asyncio.create_task(bot._run_maintenance_resume(_marker(entries)))


@pytest.mark.asyncio
async def test_a_wake_while_waiting_ends_the_wait_and_no_second_resume_follows(config, monkeypatch):
    from obs_agent import telegram as telegram_mod

    monkeypatch.setenv("OBS_MAINTENANCE_RESUME_LOCAL_MAX_WAIT_SECONDS", "0.3")
    bot = _bot(config)
    routes = _three_locals(bot)
    bot._primary_bot = MagicMock()
    turns = _Turns(bot, forever=routes[0])
    original = TelegramBot._run_and_send

    async def run_and_send(**kwargs):
        if kwargs.get("user_text") == "inbox wake":  # a real turn start on the waiting route
            with patch.object(telegram_mod._event_tap, "emit_route", side_effect=RuntimeError("stop-here")):
                try:
                    await original(bot, **kwargs)
                except RuntimeError:
                    pass
            kwargs["state"].busy = False
            kwargs["state"].hook_state.execution_active = False
            return
        await turns(**kwargs)

    activate = AsyncMock()
    with patch.object(bot, "_send_system_html_message", AsyncMock(return_value=[])), patch.object(
        bot, "_run_and_send", side_effect=run_and_send
    ), patch.object(bot, "_activate_route_session", activate):
        bot._resolve_session_for_trigger = AsyncMock(return_value=(True, None))
        runner = await _resume_with(bot, routes, turns)
        await asyncio.sleep(0.05)
        wake_state = bot._get_state(routes[1], create=False)
        await bot._run_and_send(state=wake_state, user_text="inbox wake", bot=MagicMock())
        assert routes[1] not in bot._pending_resume_entries
        await asyncio.wait_for(runner, 3)
        turns.release.set()
    resumed = [route for _t, route in turns.started]
    assert resumed.count(routes[1]) == 0 and resumed.count(routes[0]) == 1 and resumed.count(routes[2]) == 1
    activate.assert_not_called()


@pytest.mark.asyncio
async def test_a_stop_while_waiting_drops_the_resume_without_a_snapshot(config, monkeypatch):
    monkeypatch.setenv("OBS_MAINTENANCE_RESUME_LOCAL_MAX_WAIT_SECONDS", "0.2")
    bot = _bot(config)
    routes = _three_locals(bot)
    bot._primary_bot = MagicMock()
    turns = _Turns(bot, forever=routes[0])
    with patch.object(bot, "_send_system_html_message", AsyncMock(return_value=[])), patch.object(
        bot, "_run_and_send", turns
    ):
        runner = await _resume_with(bot, routes, turns)
        await asyncio.sleep(0.05)
        bot._get_state(routes[1], create=False).hook_state.stop_latched_at = time.time()
        await asyncio.wait_for(runner, 3)
        turns.release.set()
    assert [route for _t, route in turns.started] == [routes[0], routes[2]]


@pytest.mark.asyncio
async def test_a_busy_route_is_not_switched_to_the_saved_session(config, monkeypatch):
    monkeypatch.setenv("OBS_MAINTENANCE_RESUME_LOCAL_MAX_WAIT_SECONDS", "0.2")
    bot = _bot(config)
    routes = _three_locals(bot)
    bot._primary_bot = MagicMock()
    turns = _Turns(bot, forever=routes[0])
    activate = AsyncMock()
    with patch.object(bot, "_send_system_html_message", AsyncMock(return_value=[])), patch.object(
        bot, "_run_and_send", turns
    ), patch.object(bot, "_activate_route_session", activate):
        entries = [
            maint.ResumeEntry(chat_id=r.chat_id, thread_id=r.thread_id, session_id="saved-other", is_local=True)
            for r in routes
        ]
        runner = asyncio.create_task(bot._run_maintenance_resume(_marker(entries)))
        await asyncio.sleep(0.05)
        bot._get_state(routes[1], create=False).busy = True  # another turn holds it
        await asyncio.wait_for(runner, 3)
        turns.release.set()
    switched = [call.args[0].route for call in activate.await_args_list]
    assert routes[1] not in switched and routes[0] in switched and routes[2] in switched


@pytest.mark.asyncio
async def test_snapshot_during_resume_preparation_keeps_queued_input(config, monkeypatch):
    monkeypatch.setenv("OBS_MAINTENANCE_RESUME_LOCAL_MAX_WAIT_SECONDS", "0")
    bot = _bot(config)
    routes = _three_locals(bot)[:1]
    bot._primary_bot = MagicMock()
    turns = _Turns(bot, forever=routes[0])
    notice_sent = asyncio.Event()

    async def slow_notice(**_kwargs):
        await notice_sent.wait()
        return []

    with patch.object(bot, "_send_system_html_message", side_effect=slow_notice), patch.object(bot, "_run_and_send", turns):
        entries = [
            maint.ResumeEntry(
                chat_id=routes[0].chat_id, thread_id=routes[0].thread_id, session_id="s1", is_local=True,
                inflight_prompt="original request", crash_resume_count=1,
                queued=[maint.QueuedEntry(text="queued before", telegram_message_id=4)],
            )
        ]
        runner = asyncio.create_task(bot._run_maintenance_resume(_marker(entries)))
        await asyncio.sleep(0.05)
        assert bot._get_state(routes[0], create=False).busy  # claimed, notice pending
        snap = bot._collect_maintenance_entries()
        assert len(snap) == 1
        assert snap[0].queued[0].text == "queued before" and snap[0].inflight_prompt == "original request"
        assert snap[0].crash_resume_count == 1
        notice_sent.set()
        await asyncio.wait_for(runner, 2)
        await asyncio.sleep(0.05)
        turns.release.set()
    assert bot._pending_resume_entries == {}
    assert [route for _t, route in turns.started] == routes


@pytest.mark.asyncio
async def test_failed_notice_still_resumes_and_duplicates_resume_once(config, monkeypatch):
    monkeypatch.setenv("OBS_MAINTENANCE_RESUME_STAGGER_SECONDS", "0")
    monkeypatch.setenv("OBS_MAINTENANCE_RESUME_LOCAL_MAX_WAIT_SECONDS", "0")
    bot = _bot(config)
    routes = _three_locals(bot)[:2]
    bot._primary_bot = MagicMock()
    turns = _Turns(bot, forever=routes[0])
    entries = [
        maint.ResumeEntry(chat_id=routes[0].chat_id, thread_id=routes[0].thread_id, session_id="s1", is_local=True),
        maint.ResumeEntry(chat_id=routes[0].chat_id, thread_id=routes[0].thread_id, session_id="s1", is_local=False),
        maint.ResumeEntry(chat_id=routes[1].chat_id, thread_id=routes[1].thread_id, session_id="s2", is_local=True),
    ]
    with patch.object(bot, "_send_system_html_message", AsyncMock(side_effect=RuntimeError("telegram down"))), patch.object(
        bot, "_run_and_send", turns
    ):
        await asyncio.wait_for(bot._run_maintenance_resume(_marker(entries)), 2)
        await asyncio.sleep(0.05)
        turns.release.set()
    started = [route for _t, route in turns.started]
    assert started.count(routes[0]) == 1 and started.count(routes[1]) == 1


@pytest.mark.asyncio
async def test_a_wake_between_registration_and_the_task_is_not_undone(config, monkeypatch):
    monkeypatch.setenv("OBS_MAINTENANCE_RESUME_LOCAL_MAX_WAIT_SECONDS", "0")
    bot = _bot(config)
    routes = _three_locals(bot)[:2]
    bot._primary_bot = MagicMock()
    turns = _Turns(bot, forever=None)
    marker = _marker(
        [maint.ResumeEntry(chat_id=r.chat_id, thread_id=r.thread_id, session_id=f"s{r.thread_id}", is_local=True) for r in routes]
    )
    # What start_maintenance_resume does synchronously before scheduling the task.
    marker.entries = bot._register_pending_resumes(marker.entries)
    bot._registered_resume_marker = marker
    bot._pending_resume_entries.pop(routes[0])  # a wake's turn start, then it finishes
    with patch.object(bot, "_send_system_html_message", AsyncMock(return_value=[])), patch.object(bot, "_run_and_send", turns):
        await asyncio.wait_for(bot._run_maintenance_resume(marker), 2)
        await asyncio.sleep(0.6)
    assert [route for _t, route in turns.started] == [routes[1]]


@pytest.mark.asyncio
async def test_a_stop_during_the_resume_notice_wins_and_keeps_the_terminal_request(config, monkeypatch):
    monkeypatch.setenv("OBS_MAINTENANCE_RESUME_LOCAL_MAX_WAIT_SECONDS", "0")
    bot = _bot(config)
    route = _three_locals(bot)[0]
    bot._primary_bot = MagicMock()
    rec = _record(route, task_id="t-stop-late", sid="s1")
    bot._fork_tasks_by_id[rec.task_id] = rec
    bot._fork_task_by_child_route[route] = rec.task_id
    notice = asyncio.Event()

    async def slow_notice(**_kwargs):
        await notice.wait()
        return []

    schedule = AsyncMock()
    with patch.object(bot, "_send_system_html_message", side_effect=slow_notice), patch.object(
        bot, "_schedule_fork_task", schedule
    ):
        entry = maint.ResumeEntry(chat_id=route.chat_id, thread_id=route.thread_id, session_id="s1", task_id=rec.task_id, is_local=True)
        runner = asyncio.create_task(bot._run_maintenance_resume(_marker([entry])))
        await asyncio.sleep(0.05)
        rec.terminal_request = "stopped"  # /stop arrives while the notice is in flight
        notice.set()
        await asyncio.wait_for(runner, 2)
    schedule.assert_not_called()
    assert rec.terminal_request == "stopped"
    assert bot._get_state(route, create=False).busy is False


@pytest.mark.asyncio
@pytest.mark.parametrize("how", ["route_stop", "task_stop"])
async def test_real_stop_handlers_cancel_a_waiting_resume(config, monkeypatch, how):
    monkeypatch.setenv("OBS_MAINTENANCE_RESUME_LOCAL_MAX_WAIT_SECONDS", "0.2")
    bot = _bot(config)
    routes = _three_locals(bot)
    bot._primary_bot = MagicMock()
    turns = _Turns(bot, forever=routes[0])
    with patch.object(bot, "_send_system_html_message", AsyncMock(return_value=[])), patch.object(
        bot, "_run_and_send", turns
    ):
        runner = await _resume_with(bot, routes, turns)
        await asyncio.sleep(0.05)
        waiting = bot._get_state(routes[1], create=False)
        assert not waiting.busy and routes[1] in bot._pending_resume_entries
        if how == "route_stop":
            await bot._request_route_interrupt(waiting)  # what /stop does
        else:
            bot._latch_task_stop(waiting)  # what AgentTaskStop does
        assert routes[1] not in bot._pending_resume_entries
        assert all(e.thread_id != routes[1].thread_id for e in bot._collect_maintenance_entries())
        await asyncio.wait_for(runner, 3)
        turns.release.set()
    assert routes[1] not in [route for _t, route in turns.started]


@pytest.mark.asyncio
async def test_a_wake_that_supersedes_the_resume_carries_its_note_and_input_durably(config):
    # The handed-over note, original request and saved messages become part of
    # the wake turn's own input, so a snapshot taken after the turn starts and
    # before any model response still holds them.
    bot = _bot(config)
    route = LOCAL[0]
    state = bot._get_state(route, topic_title="Worker")  # no transcript yet: first turn
    bot._pending_resume_meta = (time.time() - 60, "maintenance")
    bot._pending_resume_entries[route] = maint.ResumeEntry(
        chat_id=route.chat_id, thread_id=route.thread_id, session_id=None, is_local=True,
        inflight_prompt="original request", queued=[maint.QueuedEntry(text="queued before", telegram_message_id=4)],
    )
    bot._resolve_session_for_trigger = AsyncMock(return_value=(True, None))
    snapshots = []

    def snapshot_then_stop(*_args, **_kwargs):
        snapshots.append(bot._collect_maintenance_entries())
        raise RuntimeError("stop-here")

    with patch.object(bot, "_bind_state_session", side_effect=snapshot_then_stop), patch.object(
        bot, "_send_system_message", AsyncMock()
    ), patch.object(bot, "_flush_turn", AsyncMock()):
        try:
            await bot._run_and_send(state=state, user_text="inbox wake", bot=MagicMock())
        except Exception:  # the turn's own error handling may re-raise; only the snapshot matters
            pass
    [entry] = snapshots[0]
    assert entry.thread_id == route.thread_id
    text = entry.inflight_prompt
    assert "restarted for maintenance" in text and "original request" in text
    assert text.index("queued before") < text.index("inbox wake")
    assert bot._pending_resume_entries == {}


@pytest.mark.asyncio
async def test_a_message_queued_during_the_resume_notice_is_kept_in_the_snapshot(config, monkeypatch):
    monkeypatch.setenv("OBS_MAINTENANCE_RESUME_LOCAL_MAX_WAIT_SECONDS", "0")
    from obs_agent.queueing import QueuedMessage

    bot = _bot(config)
    route = _three_locals(bot)[0]
    bot._primary_bot = MagicMock()
    turns = _Turns(bot, forever=route)
    notice = asyncio.Event()

    async def slow_notice(**_kwargs):
        await notice.wait()
        return []

    with patch.object(bot, "_send_system_html_message", side_effect=slow_notice), patch.object(bot, "_run_and_send", turns):
        entry = maint.ResumeEntry(
            chat_id=route.chat_id, thread_id=route.thread_id, session_id="s1", is_local=True,
            queued=[maint.QueuedEntry(text="queued before", telegram_message_id=4)],
        )
        runner = asyncio.create_task(bot._run_maintenance_resume(_marker([entry])))
        await asyncio.sleep(0.05)
        bot._get_state(route, create=False).pending_messages.append(QueuedMessage(text="arrived during notice", telegram_message_id=9))
        snap = bot._collect_maintenance_entries()
        assert [q.text for q in snap[0].queued] == ["queued before", "arrived during notice"]
        notice.set()
        await asyncio.wait_for(runner, 2)
        await asyncio.sleep(0.05)
        snap = bot._collect_maintenance_entries()  # handed over: the live route holds both, once
        assert [q.text for q in snap[0].queued] == ["arrived during notice", "queued before"]
        turns.release.set()


@pytest.mark.asyncio
async def test_existing_session_wake_keeps_saved_input_until_its_rows_are_written(config):
    bot = _bot(config)
    route = LOCAL[1]
    state = _busy_child(bot, route, sid="s-existing", model=LOCAL_MODEL)
    state.busy = False
    bot._pending_resume_meta = (time.time() - 60, "maintenance")
    bot._pending_resume_entries[route] = maint.ResumeEntry(
        chat_id=route.chat_id, thread_id=route.thread_id, session_id="s-existing", is_local=True,
        queued=[maint.QueuedEntry(text="queued before", telegram_message_id=4)],
    )
    bot._resolve_session_for_trigger = AsyncMock(return_value=(True, None))
    snapshots = []

    def snapshot_then_stop(*_args, **_kwargs):
        snapshots.append(bot._collect_maintenance_entries())
        raise RuntimeError("stop-here")

    with patch.object(bot, "_bind_state_session", side_effect=snapshot_then_stop), patch.object(
        bot, "_send_system_message", AsyncMock()
    ), patch.object(bot, "_flush_turn", AsyncMock()):
        try:
            await bot._run_and_send(state=state, user_text="inbox wake", bot=MagicMock())
        except Exception:
            pass
    # Turn started, no row written yet: the snapshot still carries the saved message.
    [entry] = snapshots[0]
    assert entry.session_id == "s-existing" and [q.text for q in entry.queued] == ["queued before"]
    # The turn wrote no rows: still carried, and still owed to the route.
    assert route in bot._superseded_resume_entries
    assert [q.text for q in bot._collect_maintenance_entries()[0].queued] == ["queued before"]
    # Once a turn's user row is in the transcript, it is no longer carried.
    bot._clear_superseded_resume(route)
    assert bot._collect_maintenance_entries() == [] or all(
        q.text != "queued before" for e in bot._collect_maintenance_entries() for q in e.queued
    )


def test_only_a_real_model_response_releases_the_next_local_resume(config):
    from obs_agent.runner import TurnEndEvent

    bot = _bot(config)
    route = LOCAL[0]
    first = asyncio.Event()
    bot._resume_first_response[route] = first
    for event in (
        TurnEndEvent(message_role=None),  # init / system message
        TurnEndEvent(jsonl_uuid="u1", message_role="user"),  # the resume prompt's own row
        TurnEndEvent(jsonl_uuid="u2", message_role="user"),  # a tool-result echo
        TurnEndEvent(jsonl_uuid="a0", message_role="assistant", is_error=True, error_text="overloaded"),
    ):
        bot._note_resume_first_response(route, event)
        assert not first.is_set(), event
    bot._note_resume_first_response(LOCAL[1], TurnEndEvent(jsonl_uuid="a1", message_role="assistant"))
    assert not first.is_set()  # another route's response
    bot._note_resume_first_response(route, TurnEndEvent(jsonl_uuid="a2", message_role="assistant"))
    assert first.is_set()


@pytest.mark.asyncio
async def test_a_running_turn_does_not_hold_up_the_resumes_behind_it(config, monkeypatch):
    # Live 2026-12-10 06:18-06:23Z: a hosted route woken right after the
    # restart held its route lock for its whole turn, and the hosted resumes
    # queued behind it waited ~5 minutes for that lock.
    monkeypatch.setenv("OBS_MAINTENANCE_RESUME_STAGGER_SECONDS", "0")
    bot = _bot(config)
    busy_route, next_route = HOSTED[0], HOSTED[1]
    for route in (busy_route, next_route):
        _busy_child(bot, route, sid=f"s{route.thread_id}", model="claude-opus-5-5")
        bot._get_state(route, create=False).busy = False
    bot._primary_bot = MagicMock()
    turns = _Turns(bot, forever=None)
    entries = [
        maint.ResumeEntry(chat_id=r.chat_id, thread_id=r.thread_id, session_id=f"s{r.thread_id}", is_local=False)
        for r in (busy_route, next_route)
    ]
    marker = _marker(entries)
    marker.entries = bot._register_pending_resumes(marker.entries)
    bot._registered_resume_marker = marker
    # A wake turn started on busy_route (it clears the pending entry) and holds the lock.
    bot._pending_resume_entries.pop(busy_route)
    bot._get_state(busy_route, create=False).busy = True
    lock = bot._get_route_lock(busy_route)
    await lock.acquire()
    try:
        with patch.object(bot, "_send_system_html_message", AsyncMock(return_value=[])), patch.object(
            bot, "_run_and_send", turns
        ):
            await asyncio.wait_for(bot._run_maintenance_resume(marker), 1)
            await asyncio.sleep(0.05)
    finally:
        lock.release()
    assert [route for _t, route in turns.started] == [next_route]
