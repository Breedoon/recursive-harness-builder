"""Targeted tests for Claude subprocess idle pruning."""

import asyncio
import logging
import time
from unittest.mock import AsyncMock

import pytest

from obs_agent.telegram import TelegramBot, TelegramRoute, TelegramSessionState, _ForkTaskRecord


class FakeSessionManager:
    def __init__(self, *, connected: bool = True) -> None:
        self.connected = connected
        self.disconnect_calls: list[bool] = []
        self.session_id = None
        self.model_override = None
        self.user_hooks = None

    def has_connected_client(self) -> bool:
        return self.connected

    async def disconnect_idle_client(self, *, direct_kill: bool = False) -> bool:
        self.disconnect_calls.append(direct_kill)
        was_connected = self.connected
        self.connected = False
        return was_connected


class FakeHookState:
    def __init__(self, *, execution_active: bool = False) -> None:
        self.execution_active = execution_active
        self.stop_requested_at = None


class FakeRunningTask:
    def done(self) -> bool:
        return False


def _route(index: int) -> TelegramRoute:
    return TelegramRoute(chat_id=-1000, thread_id=index)


def _state(route: TelegramRoute, manager: FakeSessionManager, *, busy: bool = False, execution_active: bool = False):
    return TelegramSessionState(
        route=route,
        hook_state=FakeHookState(execution_active=execution_active),
        session_manager=manager,  # type: ignore[arg-type]
        busy=busy,
    )


def _record(task_id: str, child_route: TelegramRoute, *, completed_at: float, idle_ready: bool = True):
    return _ForkTaskRecord(
        task_id=task_id,
        parent_route=_route(0),
        parent_session_id_at_launch="parent-session",
        parent_source_uuid="parent-uuid",
        child_route=child_route,
        child_session_id=f"session-{task_id}",
        prompt="prompt",
        team_name="team",
        agent_name=f"agent-{task_id}",
        status="completed",
        idle_ready=idle_ready,
        created_at=completed_at - 100,
        completed_at=completed_at,
    )


@pytest.fixture
def bot(config):
    bot = TelegramBot(config, enable_background_poller=False)
    bot._config.claude_idle_evict_seconds = 0  # cap/kill tests; age eviction tested below
    return bot


def _install(bot, records, routes, managers):
    for route, manager in zip(routes, managers):
        bot._states_by_route[route] = _state(route, manager)
    bot._fork_tasks_by_id = {record.task_id: record for record in records}
    bot._fork_task_by_child_route = {record.child_route: record.task_id for record in records}


def test_idle_evict_default_is_on():
    from obs_agent.config import OBSConfig

    assert OBSConfig.__dataclass_fields__["claude_idle_evict_seconds"].default == 1800.0


@pytest.mark.asyncio
async def test_age_eviction_prunes_only_routes_idle_past_threshold(bot):
    bot._config.claude_idle_evict_seconds = 1800
    bot._config.claude_idle_process_cap = None
    now = time.time()
    routes = [_route(index) for index in range(1, 4)]
    managers = [FakeSessionManager() for _ in routes]
    records = [
        _record("old", routes[0], completed_at=now - 3600),
        _record("edge", routes[1], completed_at=now - 1700),
        _record("fresh", routes[2], completed_at=now - 10),
    ]
    _install(bot, records, routes, managers)

    assert await bot._prune_idle_claude_processes() == 1
    assert managers[0].disconnect_calls == [True]
    assert managers[1].disconnect_calls == []
    assert managers[2].disconnect_calls == []


@pytest.mark.asyncio
async def test_age_eviction_combines_with_cap_without_double_pruning(bot):
    bot._config.claude_idle_evict_seconds = 1800
    bot._config.claude_idle_process_cap = 2
    now = time.time()
    routes = [_route(index) for index in range(1, 5)]
    managers = [FakeSessionManager() for _ in routes]
    records = [
        _record("a", routes[0], completed_at=now - 7200),
        _record("b", routes[1], completed_at=now - 3600),
        _record("c", routes[2], completed_at=now - 60),
        _record("d", routes[3], completed_at=now - 30),
    ]
    _install(bot, records, routes, managers)

    # cap selects a,b (overage 2); age adds nothing new; c,d stay.
    assert await bot._prune_idle_claude_processes() == 2
    assert [len(m.disconnect_calls) for m in managers] == [1, 1, 0, 0]


@pytest.mark.asyncio
async def test_age_eviction_skips_busy_routes(bot):
    bot._config.claude_idle_evict_seconds = 60
    now = time.time()
    route = _route(1)
    manager = FakeSessionManager()
    bot._states_by_route[route] = _state(route, manager, busy=True)
    record = _record("busy", route, completed_at=now - 3600)
    bot._fork_tasks_by_id = {record.task_id: record}
    bot._fork_task_by_child_route = {route: record.task_id}

    assert await bot._prune_idle_claude_processes() == 0
    assert manager.disconnect_calls == []


def test_idle_candidates_exclude_running_busy_execution_active_and_disconnected(bot):
    now = time.time()
    included_route = _route(1)
    running_route = _route(2)
    busy_route = _route(3)
    active_hook_route = _route(4)
    disconnected_route = _route(5)
    not_idle_route = _route(6)

    included_manager = FakeSessionManager()
    bot._states_by_route[included_route] = _state(included_route, included_manager)
    bot._states_by_route[running_route] = _state(running_route, FakeSessionManager())
    bot._states_by_route[busy_route] = _state(busy_route, FakeSessionManager(), busy=True)
    bot._states_by_route[active_hook_route] = _state(active_hook_route, FakeSessionManager(), execution_active=True)
    bot._states_by_route[disconnected_route] = _state(disconnected_route, FakeSessionManager(connected=False))
    bot._states_by_route[not_idle_route] = _state(not_idle_route, FakeSessionManager())

    records = [
        _record("included", included_route, completed_at=now),
        _record("running", running_route, completed_at=now + 1),
        _record("busy", busy_route, completed_at=now + 2),
        _record("active-hook", active_hook_route, completed_at=now + 3),
        _record("disconnected", disconnected_route, completed_at=now + 4),
        _record("not-idle", not_idle_route, completed_at=now + 5, idle_ready=False),
    ]
    bot._fork_tasks_by_id = {record.task_id: record for record in records}

    bot._fork_task_tasks["running"] = FakeRunningTask()

    candidates = bot._idle_claude_process_candidates()

    assert [candidate.record.task_id for candidate in candidates] == ["included"]


def test_idle_candidates_include_logically_completed_current_task(bot):
    now = time.time()
    route = _route(1)
    bot._states_by_route[route] = _state(route, FakeSessionManager())
    record = _record("completing", route, completed_at=now)
    bot._fork_tasks_by_id = {record.task_id: record}
    bot._fork_task_tasks[record.task_id] = FakeRunningTask()

    assert bot._idle_claude_process_candidates() == []

    candidates = bot._idle_claude_process_candidates(completing_task_id=record.task_id)

    assert [candidate.record.task_id for candidate in candidates] == ["completing"]


def test_idle_candidates_sort_oldest_completed_first(bot):
    routes = [_route(index) for index in range(1, 4)]
    for route in routes:
        bot._states_by_route[route] = _state(route, FakeSessionManager())
    bot._fork_tasks_by_id = {
        "new": _record("new", routes[0], completed_at=30),
        "old": _record("old", routes[1], completed_at=10),
        "middle": _record("middle", routes[2], completed_at=20),
    }

    candidates = bot._idle_claude_process_candidates()

    assert [candidate.record.task_id for candidate in candidates] == ["old", "middle", "new"]


@pytest.mark.asyncio
async def test_cap_prunes_oldest_idle_overage_and_preserves_identity_maps(bot):
    bot._config.claude_idle_process_cap = 2
    routes = [_route(index) for index in range(1, 5)]
    managers = [FakeSessionManager() for _ in routes]
    for route, manager in zip(routes, managers):
        bot._states_by_route[route] = _state(route, manager)
    records = [
        _record("oldest", routes[0], completed_at=10),
        _record("second", routes[1], completed_at=20),
        _record("third", routes[2], completed_at=30),
        _record("newest", routes[3], completed_at=40),
    ]
    bot._fork_tasks_by_id = {record.task_id: record for record in records}
    bot._fork_task_by_child_route = {record.child_route: record.task_id for record in records}
    bot._team_worker_records = {("team", f"agent-{record.task_id}"): record.task_id for record in records}

    pruned = await bot._prune_idle_claude_processes()

    assert pruned == 2
    assert managers[0].disconnect_calls == [True]
    assert managers[1].disconnect_calls == [True]
    assert managers[2].disconnect_calls == []
    assert managers[3].disconnect_calls == []
    assert bot._fork_task_by_child_route == {record.child_route: record.task_id for record in records}
    assert bot._team_worker_records == {("team", f"agent-{record.task_id}"): record.task_id for record in records}


@pytest.mark.asyncio
async def test_active_records_are_exempt_even_when_active_count_exceeds_cap(bot):
    bot._config.claude_idle_process_cap = 1
    routes = [_route(index) for index in range(1, 5)]
    managers = [FakeSessionManager() for _ in routes]
    for route, manager in zip(routes, managers):
        bot._states_by_route[route] = _state(route, manager)
    records = [
        _record("active-1", routes[0], completed_at=10),
        _record("active-2", routes[1], completed_at=20),
        _record("idle-old", routes[2], completed_at=30),
        _record("idle-new", routes[3], completed_at=40),
    ]
    bot._fork_tasks_by_id = {record.task_id: record for record in records}
    bot._fork_task_tasks["active-1"] = FakeRunningTask()
    bot._fork_task_tasks["active-2"] = FakeRunningTask()

    pruned = await bot._prune_idle_claude_processes()

    assert pruned == 1
    assert managers[0].disconnect_calls == []
    assert managers[1].disconnect_calls == []
    assert managers[2].disconnect_calls == [True]
    assert managers[3].disconnect_calls == []


@pytest.mark.asyncio
async def test_kill_on_idle_prunes_currently_completing_worker(bot):
    bot._config.claude_kill_on_idle = True
    route = _route(1)
    manager = FakeSessionManager()
    bot._states_by_route[route] = _state(route, manager)
    record = _record("completing", route, completed_at=10)
    bot._fork_tasks_by_id = {record.task_id: record}
    bot._fork_task_tasks[record.task_id] = FakeRunningTask()

    assert await bot._prune_idle_claude_processes() == 0

    pruned = await bot._prune_idle_claude_processes(completing_task_id=record.task_id)

    assert pruned == 1
    assert manager.disconnect_calls == [True]


@pytest.mark.asyncio
async def test_pruning_logs_observability_counters(bot, caplog):
    bot._config.claude_idle_process_cap = 1
    routes = [_route(1), _route(2)]
    managers = [FakeSessionManager(), FakeSessionManager()]
    for route, manager in zip(routes, managers):
        bot._states_by_route[route] = _state(route, manager)
    bot._fork_tasks_by_id = {
        "old": _record("old", routes[0], completed_at=10),
        "new": _record("new", routes[1], completed_at=20),
    }

    caplog.set_level(logging.INFO, logger="obs_agent.telegram")
    pruned = await bot._prune_idle_claude_processes()

    assert pruned == 1
    assert "Claude idle process pruning mode=cap" in caplog.text
    assert "candidates=2" in caplog.text
    assert "selected=1" in caplog.text
    assert "pruned=1" in caplog.text


@pytest.mark.asyncio
async def test_cap_prunes_current_overage_when_completion_triggers_prune(bot):
    bot._config.claude_idle_process_cap = 2
    routes = [_route(index) for index in range(1, 5)]
    managers = [FakeSessionManager() for _ in routes]
    for route, manager in zip(routes, managers):
        bot._states_by_route[route] = _state(route, manager)
    records = [
        _record("oldest", routes[0], completed_at=10),
        _record("second", routes[1], completed_at=20),
        _record("third", routes[2], completed_at=30),
        _record("completing", routes[3], completed_at=40),
    ]
    bot._fork_tasks_by_id = {record.task_id: record for record in records}
    bot._fork_task_tasks["completing"] = FakeRunningTask()

    pruned = await bot._prune_idle_claude_processes(completing_task_id="completing")

    assert pruned == 2
    assert managers[0].disconnect_calls == [True]
    assert managers[1].disconnect_calls == [True]
    assert managers[2].disconnect_calls == []
    assert managers[3].disconnect_calls == []


@pytest.mark.asyncio
async def test_direct_kill_on_idle_prunes_all_idle_with_cap_disabled(bot):
    bot._config.claude_kill_on_idle = True
    bot._config.claude_idle_process_cap = None
    routes = [_route(index) for index in range(1, 4)]
    managers = [FakeSessionManager() for _ in routes]
    for route, manager in zip(routes, managers):
        bot._states_by_route[route] = _state(route, manager)
    bot._fork_tasks_by_id = {
        f"task-{index}": _record(f"task-{index}", route, completed_at=index)
        for index, route in enumerate(routes)
    }

    pruned = await bot._prune_idle_claude_processes()

    assert pruned == 3
    assert [manager.disconnect_calls for manager in managers] == [[True], [True], [True]]


@pytest.mark.asyncio
async def test_cap_zero_prunes_idle_without_being_required_for_direct_kill(bot):
    bot._config.claude_idle_process_cap = 0
    route = _route(1)
    manager = FakeSessionManager()
    bot._states_by_route[route] = _state(route, manager)
    bot._fork_tasks_by_id = {"idle": _record("idle", route, completed_at=10)}

    pruned = await bot._prune_idle_claude_processes()

    assert pruned == 1
    assert manager.disconnect_calls == [True]


# vault-s40i5: routes with no idle-ready AgentTask record (trunks, direct chats, the
# Registry, schedule-driven roots, and tasks resumed after a restart that never got
# idle_ready back) were never pruned. On 2026-12-02 153-158 such CLIs held 32-34 GB
# RAM plus 16 GB swap before the host OOM storm. Daniel 13:12Z: kill every agent's
# CLI the moment it goes idle; a cap of 20 counts only working agents.


def _idle_route(bot, index, *, idle_for, busy=False, connected=True):
    route = _route(index)
    manager = FakeSessionManager(connected=connected)
    manager.last_activity = time.time() - idle_for
    bot._states_by_route[route] = _state(route, manager, busy=busy)
    return route, manager


@pytest.mark.asyncio
async def test_kill_on_idle_closes_every_idle_route_at_once(bot):
    bot._config.claude_kill_on_idle = True
    _, trunk = _idle_route(bot, 1, idle_for=1)
    _, busy = _idle_route(bot, 2, idle_for=1, busy=True)
    _, gone = _idle_route(bot, 3, idle_for=1, connected=False)

    assert await bot._prune_idle_claude_processes() == 1
    assert trunk.disconnect_calls == [True]
    assert busy.disconnect_calls == gone.disconnect_calls == []


@pytest.mark.asyncio
async def test_without_kill_on_idle_routes_close_after_age(bot):
    bot._config.claude_kill_on_idle = False
    bot._config.claude_idle_evict_seconds = 1800
    _, old = _idle_route(bot, 1, idle_for=3600)
    _, fresh = _idle_route(bot, 2, idle_for=60)

    assert await bot._prune_idle_claude_processes() == 1
    assert old.disconnect_calls == [True] and fresh.disconnect_calls == []


@pytest.mark.asyncio
async def test_task_route_not_idle_ready_is_closed_when_idle(bot):
    bot._config.claude_kill_on_idle = True
    route, manager = _idle_route(bot, 1, idle_for=5)
    record = _record("resumed", route, completed_at=time.time() - 3600, idle_ready=False)
    record.status = "launched"
    bot._fork_tasks_by_id = {record.task_id: record}
    bot._fork_task_by_child_route = {route: record.task_id}

    assert await bot._prune_idle_claude_processes() == 1
    assert manager.disconnect_calls == [True]


@pytest.mark.asyncio
async def test_route_with_running_task_queued_input_lock_or_children_is_kept(bot, monkeypatch):
    import obs_agent.telegram as tg

    bot._config.claude_kill_on_idle = True
    running_route, running = _idle_route(bot, 1, idle_for=5)
    record = _record("running", running_route, completed_at=time.time(), idle_ready=False)
    bot._fork_tasks_by_id = {record.task_id: record}
    bot._fork_task_by_child_route = {running_route: record.task_id}
    bot._fork_task_tasks["running"] = FakeRunningTask()
    queued_route, queued = _idle_route(bot, 2, idle_for=5)
    bot._states_by_route[queued_route].inbox_wake_pending = True
    locked_route, locked = _idle_route(bot, 3, idle_for=5)
    lock = bot._get_route_lock(locked_route)
    await lock.acquire()
    child_route, with_child = _idle_route(bot, 4, idle_for=5)
    monkeypatch.setattr(tg, "_cli_has_child_processes", lambda state: state.route == child_route)

    assert await bot._prune_idle_claude_processes() == 0
    assert running.disconnect_calls == queued.disconnect_calls == locked.disconnect_calls == []
    assert with_child.disconnect_calls == []
    lock.release()


@pytest.mark.asyncio
async def test_turn_end_kills_the_idle_route_cli_right_away(bot, monkeypatch):
    import obs_agent.telegram as tg

    monkeypatch.setattr(tg, "_IDLE_KILL_SETTLE_SECONDS", 0.01)
    bot._config.claude_kill_on_idle = True
    route, manager = _idle_route(bot, 1, idle_for=0)

    bot._schedule_idle_route_kill(bot._states_by_route[route])
    await asyncio.gather(*bot._idle_kill_tasks)

    assert manager.disconnect_calls == [True]


@pytest.mark.asyncio
async def test_turn_end_kill_skips_a_route_that_started_again(bot, monkeypatch):
    import obs_agent.telegram as tg

    monkeypatch.setattr(tg, "_IDLE_KILL_SETTLE_SECONDS", 0.01)
    bot._config.claude_kill_on_idle = True
    route, manager = _idle_route(bot, 1, idle_for=0)
    state = bot._states_by_route[route]

    bot._schedule_idle_route_kill(state)
    state.busy = True  # the next queued turn started during the settle delay
    await asyncio.gather(*bot._idle_kill_tasks)

    assert manager.disconnect_calls == []


@pytest.mark.asyncio
async def test_turn_end_kill_off_without_kill_on_idle(bot):
    bot._config.claude_kill_on_idle = False
    route, _ = _idle_route(bot, 1, idle_for=0)
    bot._schedule_idle_route_kill(bot._states_by_route[route])
    assert not bot._idle_kill_tasks


def test_live_process_cap_default():
    from obs_agent.config import OBSConfig

    assert OBSConfig.__dataclass_fields__["claude_live_process_cap"].default == 20


@pytest.mark.asyncio
async def test_cap_counts_only_working_agents(bot):
    bot._config.claude_live_process_cap = 1
    _idle_route(bot, 1, idle_for=600)  # connected but idle: not counted
    starting = _state(_route(2), FakeSessionManager(connected=False))
    bot._states_by_route[starting.route] = starting

    release = await asyncio.wait_for(bot._acquire_cli_slot(starting), 1)
    release()
    assert bot._cli_slots_pending == 0


@pytest.mark.asyncio
async def test_cap_full_of_working_agents_makes_new_start_wait_not_fail(bot, monkeypatch):
    import obs_agent.telegram as tg

    monkeypatch.setattr(tg, "_CLI_CAP_WAIT_SECONDS", 0.01)
    bot._config.claude_live_process_cap = 1
    busy_route, busy = _idle_route(bot, 1, idle_for=600, busy=True)
    starting = _state(_route(2), FakeSessionManager(connected=False))
    bot._states_by_route[starting.route] = starting

    waiter = asyncio.create_task(bot._acquire_cli_slot(starting))
    await asyncio.sleep(0.05)
    assert not waiter.done(), "start must wait while the cap is full of working agents"
    assert busy.disconnect_calls == []

    bot._states_by_route[busy_route].busy = False  # its turn ends
    release = await asyncio.wait_for(waiter, 1)
    release()


@pytest.mark.asyncio
async def test_a_start_stopped_while_waiting_at_the_cap_takes_no_slot(bot, monkeypatch):
    """vault-twd7d.3: a stop during the cap wait ends the wait without reserving a slot."""
    import obs_agent.telegram as tg
    from obs_agent.session import SessionConnectStopped

    monkeypatch.setattr(tg, "_CLI_CAP_WAIT_SECONDS", 0.01)
    bot._config.claude_live_process_cap = 1
    _idle_route(bot, 1, idle_for=600, busy=True)
    starting = _state(_route(2), FakeSessionManager(connected=False))
    bot._states_by_route[starting.route] = starting

    waiter = asyncio.create_task(bot._acquire_cli_slot(starting))
    await asyncio.sleep(0.05)
    assert not waiter.done()
    starting.hook_state.stop_requested_at = 99.0
    with pytest.raises(SessionConnectStopped):
        await asyncio.wait_for(waiter, 1)
    assert bot._cli_slots_pending == 0 and bot._cli_overflow_pending == 0
    assert not bot._cli_waiters


@pytest.mark.asyncio
async def test_pending_starts_count_toward_the_cap(bot, monkeypatch):
    import obs_agent.telegram as tg

    monkeypatch.setattr(tg, "_CLI_CAP_WAIT_SECONDS", 0.01)
    bot._config.claude_live_process_cap = 1
    first = _state(_route(1), FakeSessionManager(connected=False))
    second = _state(_route(2), FakeSessionManager(connected=False))
    bot._states_by_route[first.route] = first
    bot._states_by_route[second.route] = second

    release_first = await bot._acquire_cli_slot(first)
    waiter = asyncio.create_task(bot._acquire_cli_slot(second))
    await asyncio.sleep(0.05)
    assert not waiter.done()
    release_first()
    (await asyncio.wait_for(waiter, 1))()


def _cap_setup(bot, monkeypatch, *, memory_gib=30.0, valve=0.05):
    import obs_agent.telegram as tg

    monkeypatch.setattr(tg, "_CLI_CAP_WAIT_SECONDS", 0.01)
    memory = {"gib": memory_gib}
    monkeypatch.setattr(tg, "_available_memory_gib", lambda: memory["gib"])
    bot._config.claude_cap_overflow_after_seconds = valve
    bot._config.claude_live_process_cap = 1
    bot._config.claude_cap_overflow_min_available_gib = 16.0
    return memory


def _child_of(bot, parent_route, child_index, *, model=None):
    """A launched child route whose record names ``parent_route`` as its parent."""
    child = _state(_route(child_index), FakeSessionManager(connected=False))
    child.session_manager.model_override = model
    bot._states_by_route[child.route] = child
    record = _record(f"c{child_index}", child.route, completed_at=time.time(), idle_ready=False)
    record.parent_route = parent_route
    bot._fork_tasks_by_id[record.task_id] = record
    bot._fork_task_by_child_route[child.route] = record.task_id
    return child, record


@pytest.mark.asyncio
async def test_cap_is_a_ceiling_a_plain_start_never_goes_over_after_the_valve(bot, monkeypatch):
    _cap_setup(bot, monkeypatch, valve=0.02)
    busy_route, _ = _idle_route(bot, 1, idle_for=600, busy=True)
    starting = _state(_route(2), FakeSessionManager(connected=False))
    bot._states_by_route[starting.route] = starting

    waiter = asyncio.create_task(bot._acquire_cli_slot(starting))
    await asyncio.sleep(0.15)
    assert not waiter.done(), "nothing but a waited-on child or a human goes over the cap"
    bot._states_by_route[busy_route].busy = False
    (await asyncio.wait_for(waiter, 1))()
    assert bot._cli_overflow_pending == 0


@pytest.mark.asyncio
async def test_child_of_a_busy_but_not_blocked_parent_waits_even_after_the_valve(bot, monkeypatch):
    _cap_setup(bot, monkeypatch, valve=0.02)
    parent_route, _ = _idle_route(bot, 1, idle_for=600, busy=True)  # mid-turn, doing other work
    child, _ = _child_of(bot, parent_route, 2)

    waiter = asyncio.create_task(bot._acquire_cli_slot(child))
    await asyncio.sleep(0.15)
    assert not waiter.done(), "a parent that is only mid-turn is not waiting on its child"
    bot._states_by_route[parent_route].busy = False
    (await asyncio.wait_for(waiter, 1))()
    assert bot._cli_overflow_pending == 0


@pytest.mark.asyncio
async def test_child_of_a_blocked_parent_goes_over_the_cap_at_once(bot, monkeypatch):
    _cap_setup(bot, monkeypatch, valve=600)
    parent_route, _ = _idle_route(bot, 1, idle_for=600, busy=True)
    child, record = _child_of(bot, parent_route, 2)
    bot._cli_parent_waits[record.task_id] = 1  # parent in AgentTaskOutput(block=true)

    (await asyncio.wait_for(bot._acquire_cli_slot(child), 1))()


@pytest.mark.asyncio
async def test_child_of_an_idle_parent_waits_for_a_slot(bot, monkeypatch):
    _cap_setup(bot, monkeypatch, valve=0.02)
    _idle_route(bot, 1, idle_for=600, busy=True)  # someone else holds the slot
    parent_route, _ = _idle_route(bot, 3, idle_for=600, busy=False)
    child, _ = _child_of(bot, parent_route, 2)

    waiter = asyncio.create_task(bot._acquire_cli_slot(child))
    await asyncio.sleep(0.15)
    assert not waiter.done()
    waiter.cancel()
    with pytest.raises(asyncio.CancelledError):
        await waiter
    assert bot._cli_waiters == {} and bot._cli_slots_pending == 0


@pytest.mark.asyncio
async def test_waited_on_child_keeps_waiting_while_memory_is_short(bot, monkeypatch):
    memory = _cap_setup(bot, monkeypatch, memory_gib=4.0, valve=600)
    parent_route, _ = _idle_route(bot, 1, idle_for=600, busy=True)
    child, record = _child_of(bot, parent_route, 2)
    bot._cli_parent_waits[record.task_id] = 1

    waiter = asyncio.create_task(bot._acquire_cli_slot(child))
    await asyncio.sleep(0.15)
    assert not waiter.done(), "must not go over the cap while memory is short"
    memory["gib"] = 20.0
    (await asyncio.wait_for(waiter, 1))()


@pytest.mark.asyncio
async def test_one_over_cap_start_connects_at_a_time(bot, monkeypatch):
    _cap_setup(bot, monkeypatch, valve=600)
    parent_route, _ = _idle_route(bot, 1, idle_for=600, busy=True)
    first, first_record = _child_of(bot, parent_route, 2)
    second, second_record = _child_of(bot, parent_route, 3)
    bot._cli_parent_waits[first_record.task_id] = 1
    bot._cli_parent_waits[second_record.task_id] = 1

    release_first = await asyncio.wait_for(bot._acquire_cli_slot(first), 1)
    waiter = asyncio.create_task(bot._acquire_cli_slot(second))
    await asyncio.sleep(0.05)
    assert not waiter.done(), "the second over-cap start waits until the first one connects"
    release_first()
    (await asyncio.wait_for(waiter, 1))()


@pytest.mark.asyncio
async def test_blocking_task_output_marks_the_parent_as_waiting(bot):
    route = _route(5)
    record = _record("w1", route, completed_at=time.time(), idle_ready=False)
    record.status = "launched"
    bot._fork_tasks_by_id[record.task_id] = record
    gate = asyncio.Event()

    async def _run():
        await gate.wait()

    bot._fork_task_tasks[record.task_id] = asyncio.create_task(_run())
    bot._resolve_task_lookup = lambda **kwargs: record  # type: ignore[method-assign]
    waiter = asyncio.create_task(
        bot._fork_task_output(route=_route(0), args={"task_id": "w1", "block": True, "timeout": 5000})
    )
    await asyncio.sleep(0.02)
    assert bot._cli_parent_waits == {"w1": 1}
    gate.set()
    await asyncio.wait_for(waiter, 1)
    assert bot._cli_parent_waits == {}


@pytest.mark.asyncio
async def test_blocking_task_output_by_another_caller_does_not_count(bot):
    route = _route(5)
    record = _record("w2", route, completed_at=time.time(), idle_ready=False)
    record.status = "launched"
    bot._fork_tasks_by_id[record.task_id] = record
    gate = asyncio.Event()

    async def _run():
        await gate.wait()

    bot._fork_task_tasks[record.task_id] = asyncio.create_task(_run())
    bot._resolve_task_lookup = lambda **kwargs: record  # type: ignore[method-assign]
    waiter = asyncio.create_task(
        bot._fork_task_output(route=_route(7), args={"task_id": "w2", "block": True, "timeout": 5000})
    )
    await asyncio.sleep(0.02)
    assert bot._cli_parent_waits == {}
    gate.set()
    await asyncio.wait_for(waiter, 1)


@pytest.mark.asyncio
async def test_blocking_task_output_on_a_self_parented_record_does_not_count(bot):
    route = _route(6)
    record = _record("w3", route, completed_at=time.time(), idle_ready=False)
    record.status = "launched"
    record.parent_route = route  # an inbox wake re-points the parent at the child itself
    bot._fork_tasks_by_id[record.task_id] = record
    gate = asyncio.Event()

    async def _run():
        await gate.wait()

    bot._fork_task_tasks[record.task_id] = asyncio.create_task(_run())
    bot._resolve_task_lookup = lambda **kwargs: record  # type: ignore[method-assign]
    waiter = asyncio.create_task(
        bot._fork_task_output(route=route, args={"task_id": "w3", "block": True, "timeout": 5000})
    )
    await asyncio.sleep(0.02)
    assert bot._cli_parent_waits == {}
    gate.set()
    await asyncio.wait_for(waiter, 1)


async def _two_waiters(bot, monkeypatch, first_model, second_model, gap):
    """Queue two starts ``gap`` seconds apart behind a busy slot, free it, return who went first."""
    busy_route, _ = _idle_route(bot, 1, idle_for=600, busy=True)
    parent_route, _ = _idle_route(bot, 9, idle_for=600, busy=False)
    first, _ = _child_of(bot, parent_route, 2, model=first_model)
    second, _ = _child_of(bot, parent_route, 3, model=second_model)
    monkeypatch.setattr("obs_agent.telegram._maint.is_local_model", lambda model: model == "glm")
    first_waiter = asyncio.create_task(bot._acquire_cli_slot(first))
    await asyncio.sleep(gap)
    second_waiter = asyncio.create_task(bot._acquire_cli_slot(second))
    await asyncio.sleep(0.03)
    bot._states_by_route[busy_route].busy = False
    done, _ = await asyncio.wait({first_waiter, second_waiter}, return_when=asyncio.FIRST_COMPLETED)
    winner = "first" if first_waiter in done else "second"
    loser = second_waiter if winner == "first" else first_waiter
    await asyncio.sleep(0.05)
    assert not loser.done(), "only one start may take the one free slot"
    (done.pop().result())()
    (await asyncio.wait_for(loser, 1))()
    assert bot._cli_waiters == {}
    return winner


@pytest.mark.asyncio
async def test_aged_local_start_goes_before_a_fresh_hosted_one(bot, monkeypatch):
    _cap_setup(bot, monkeypatch, valve=0.1)
    assert await _two_waiters(bot, monkeypatch, "glm", "opus", gap=0.15) == "first"


@pytest.mark.asyncio
async def test_aged_starts_go_oldest_first_hosted_before_local(bot, monkeypatch):
    _cap_setup(bot, monkeypatch, valve=0.02)
    assert await _two_waiters(bot, monkeypatch, "opus", "glm", gap=0.05) == "first"


@pytest.mark.asyncio
async def test_aged_starts_go_oldest_first_local_before_hosted(bot, monkeypatch):
    _cap_setup(bot, monkeypatch, valve=0.02)
    assert await _two_waiters(bot, monkeypatch, "glm", "opus", gap=0.05) == "first"


@pytest.mark.asyncio
async def test_free_slot_goes_to_a_hosted_start_before_a_local_one(bot, monkeypatch):
    _cap_setup(bot, monkeypatch, valve=600)
    busy_route, _ = _idle_route(bot, 1, idle_for=600, busy=True)
    parent_route, _ = _idle_route(bot, 9, idle_for=600, busy=False)
    local, _ = _child_of(bot, parent_route, 2, model="glm")
    hosted, _ = _child_of(bot, parent_route, 3, model="opus")
    monkeypatch.setattr("obs_agent.telegram._maint.is_local_model", lambda model: model == "glm")

    local_waiter = asyncio.create_task(bot._acquire_cli_slot(local))
    await asyncio.sleep(0.02)
    hosted_waiter = asyncio.create_task(bot._acquire_cli_slot(hosted))
    await asyncio.sleep(0.02)
    bot._states_by_route[busy_route].busy = False
    release = await asyncio.wait_for(hosted_waiter, 1)
    await asyncio.sleep(0.05)
    assert not local_waiter.done(), "the local start waits behind the hosted one"
    release()
    (await asyncio.wait_for(local_waiter, 1))()


def test_available_memory_reads_a_positive_number():
    from obs_agent.telegram import _available_memory_gib

    value = _available_memory_gib()
    assert value is None or value >= 0


@pytest.mark.asyncio
async def test_cap_zero_disables(bot):
    bot._config.claude_live_process_cap = 0
    starting = _state(_route(1), FakeSessionManager(connected=False))
    assert await bot._acquire_cli_slot(starting) is None
