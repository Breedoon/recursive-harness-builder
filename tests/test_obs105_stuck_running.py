"""obs-105: stuck or cut-off agents must not show as running, and their parents hear.

Case 2026-12-02 (topic 920701): a review child hung mid-tool at ~1% CPU for
3h57m while discovery said "running" and its parent heard nothing; two other
children were cut off by a host freeze, the crash snapshot was 989 s old (over
the 900 s resume limit), and both stayed "launched" for good with no callback.
"""

from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

from obs_agent import maintenance_restart as maint
from obs_agent.telegram import TelegramBot, TelegramRoute, _ForkTaskRecord

PARENT = TelegramRoute(chat_id=67890, thread_id=900)
TEAM = "team-105"


def _bot(config) -> TelegramBot:
    return TelegramBot(config, fragment_gap=0.05, enable_background_poller=False)


def _record(child: TelegramRoute, task_id: str) -> _ForkTaskRecord:
    return _ForkTaskRecord(
        task_id=task_id,
        parent_route=PARENT,
        parent_session_id_at_launch="sid-parent",
        parent_source_uuid="uuid-parent",
        child_route=child,
        child_session_id=f"sid-{task_id}",
        prompt="review the plan",
        description="Review rounds",
        status="launched",
        is_fork=False,
        launch_tool_name="AgentTask",
        team_name=TEAM,
        agent_name=f"agent-{task_id}",
        launch_parent_message_id=4242,
        launch_child_message_id=77,
        emit_parent_callback=True,
    )


def _team_status(bot: TelegramBot, task_id: str) -> dict:
    return bot._make_team_status_provider(PARENT)(team_name=TEAM)[(TEAM, f"agent-{task_id}")]


# --- defect A: a quiet hang inside an open turn ------------------------------------


@pytest.fixture
def stalled_child(config, monkeypatch):
    monkeypatch.setenv("OBS_CLI_HANG_WATCHDOG_SECONDS", "900")
    monkeypatch.delenv("OBS_CLI_STALL_NOTIFY_SECONDS", raising=False)
    bot = _bot(config)
    killed: list[int] = []
    monkeypatch.setattr(maint, "kill_process_tree", lambda pid: killed.append(pid) or [pid])
    sent_html = AsyncMock(return_value=[])
    monkeypatch.setattr(bot, "_send_system_html_message", sent_html)
    mtimes: dict[str, float] = {}
    monkeypatch.setattr(bot, "_session_jsonl_mtime", lambda sid: mtimes.get(sid, 1.0))

    parent = bot._get_state(PARENT, topic_title="Parent")
    parent.session_manager.set_session_id("sid-parent")
    parent.last_bot = MagicMock()
    child_route = TelegramRoute(chat_id=67890, thread_id=1030759)
    rec = _record(child_route, "a1f9ff5d")
    child = bot._get_state(child_route, topic_title="Review")
    child.session_manager.set_session_id(rec.child_session_id)
    child.busy = True
    client = MagicMock()
    client._transport._process.pid = 265202
    client._transport._process.returncode = None
    child.session_manager._client = client
    bot._fork_tasks_by_id[rec.task_id] = rec
    bot._fork_task_by_child_route[child_route] = rec.task_id
    bot._register_team_worker_record(rec)
    return bot, rec, parent, killed, sent_html, mtimes


async def _sweep(bot, now: float, cpu: float) -> int:
    return await bot._cli_hang_sweep(now=now, read_cpu=lambda pid: cpu)


@pytest.mark.asyncio
async def test_quiet_hang_is_shown_stalled_and_parent_is_told_once(stalled_child):
    bot, rec, parent, killed, sent_html, _ = stalled_child
    await _sweep(bot, 1000.0, 10.0)
    await _sweep(bot, 2000.0, 20.0)  # 1000 s: under the 30 min notice
    assert parent.hook_state.message_queue.qsize() == 0
    assert _team_status(bot, rec.task_id)["runtime_status"] == "running"

    await _sweep(bot, 2900.0, 29.0)  # 1900 s at ~1% CPU, the 2026-12-02 shape
    assert killed == []  # a quiet wait is never killed
    status = _team_status(bot, rec.task_id)
    assert status["runtime_status"] == "stalled"
    assert status["stalled_since"] == 1000.0
    # vault-kng7c (2): stalled is not running; the agent only holds its route.
    assert status["running"] is False and status["holds_route"] is True
    assert parent.hook_state.message_queue.qsize() == 1
    payload = parent.hook_state.message_queue.get_nowait()
    assert "<status>stalled</status>" in payload and rec.task_id in payload
    parent_markers = [c.kwargs for c in sent_html.await_args_list if c.kwargs.get("route") == PARENT]
    assert len(parent_markers) == 1 and parent_markers[0]["reply_to_message_id"] == 4242

    # Still stuck an hour later: no second notice for the same stretch.
    await _sweep(bot, 6500.0, 65.0)
    assert parent.hook_state.message_queue.qsize() == 0

    bot._fork_task_tasks[rec.task_id] = asyncio.get_running_loop().create_future()  # the open run
    bot._caller_team_name = lambda route: TEAM  # the parent's own team
    output = await bot._fork_task_output(
        route=PARENT,
        args={"task_id": rec.task_id, "team_name": "", "agent_name": "", "block": False, "timeout": 0},
    )
    assert output["tool_use_result"]["task"]["status"] == "stalled", output


@pytest.mark.asyncio
async def test_progress_clears_the_stall_and_a_new_stretch_notifies_again(stalled_child):
    bot, rec, parent, _, _, mtimes = stalled_child
    await _sweep(bot, 1000.0, 0.0)
    await _sweep(bot, 2900.0, 19.0)
    assert rec.stalled_since is not None
    parent.hook_state.message_queue.get_nowait()

    mtimes[rec.child_session_id] = 2.0  # the transcript moved
    await _sweep(bot, 3000.0, 20.0)
    assert rec.stalled_since is None
    assert _team_status(bot, rec.task_id)["runtime_status"] == "running"

    await _sweep(bot, 4900.0, 39.0)  # a new 1900 s stretch
    assert parent.hook_state.message_queue.qsize() == 1


@pytest.mark.asyncio
async def test_turn_end_clears_the_stall(stalled_child):
    bot, rec, _, _, _, _ = stalled_child
    await _sweep(bot, 1000.0, 0.0)
    await _sweep(bot, 2900.0, 19.0)
    assert rec.stalled_since is not None
    bot._get_state(rec.child_route, create=False).busy = False
    await _sweep(bot, 3000.0, 20.0)
    assert rec.stalled_since is None


@pytest.mark.asyncio
async def test_stall_notice_can_be_disabled(stalled_child, monkeypatch):
    bot, rec, parent, _, _, _ = stalled_child
    monkeypatch.setenv("OBS_CLI_STALL_NOTIFY_SECONDS", "0")
    await _sweep(bot, 1000.0, 0.0)
    await _sweep(bot, 9000.0, 80.0)
    assert rec.stalled_since is None and parent.hook_state.message_queue.qsize() == 0


# --- defect B: a child cut off by an outage whose marker is too old to resume ------------


async def _crashed_daemon_with_old_snapshot(config, rec: _ForkTaskRecord, *, age: float) -> None:
    first = _bot(config)
    parent = first._get_state(PARENT, topic_title="Parent")
    parent.session_manager.set_session_id("sid-parent")
    first._persist_state_for_route(PARENT)
    parent.active_fork_task_ids.add(rec.task_id)  # the parent is waiting on it
    child = first._get_state(rec.child_route, topic_title="Child")
    child.session_manager.set_session_id(rec.child_session_id)
    first._fork_tasks_by_id[rec.task_id] = rec
    first._fork_task_by_child_route[rec.child_route] = rec.task_id
    first._register_team_worker_record(rec)
    first._persist_state_for_route(rec.child_route)
    rec.created_at = time.time() - age - 600  # launched well before the last snapshot
    first._persist_task_handle_record(rec)
    path = first.write_crash_snapshot()
    await first.shutdown()
    raw = json.loads(Path(path).read_text(encoding="utf-8"))
    raw["requested_at"] = time.time() - age  # the host froze; the next start came late
    Path(path).write_text(json.dumps(raw), encoding="utf-8")


@pytest.mark.asyncio
async def test_child_cut_off_with_stale_snapshot_is_not_running_and_parent_is_told(config, monkeypatch):
    monkeypatch.delenv("OBS_MAINTENANCE_RESUME_MAX_AGE_SECONDS", raising=False)
    rec = _record(TelegramRoute(chat_id=67890, thread_id=1025505), "d4349862")
    await _crashed_daemon_with_old_snapshot(config, rec, age=989.0)

    restored = _bot(config)
    await restored.initialize_runtime()
    restored._primary_bot = MagicMock()
    got = restored._fork_tasks_by_id[rec.task_id]
    # Not running: nothing resumes it, so it must not read "launched".
    assert got.status == "failed" and "interrupted" in (got.error or "")
    assert got.idle_ready is True
    assert got.callback_owed is True
    assert _team_status(restored, rec.task_id)["runtime_status"] != "running"

    sent_html = AsyncMock(return_value=[MagicMock(message_id=555)])
    monkeypatch.setattr(restored, "_send_system_html_message", sent_html)
    assert restored.start_maintenance_resume() is None  # 989 s > 900 s: no auto-resume
    for _ in range(5):
        await asyncio.sleep(0)
    parent = restored._get_state(PARENT, create=False)
    assert parent.hook_state.message_queue.qsize() == 1
    payload = parent.hook_state.message_queue.get_nowait()
    assert rec.task_id in payload and "interrupted" in payload
    markers = [c.kwargs for c in sent_html.await_args_list if c.kwargs.get("route") == PARENT]
    assert len(markers) == 1 and markers[0]["reply_to_message_id"] == 4242
    await restored.shutdown()

    # Told once: the next start owes and sends nothing more.
    again = _bot(config)
    await again.initialize_runtime()
    assert again._fork_tasks_by_id[rec.task_id].callback_owed is False
    assert again._fork_tasks_by_id[rec.task_id].status == "failed"
    await again.shutdown()


@pytest.mark.asyncio
async def test_resumed_child_is_not_reported_interrupted(config, monkeypatch):
    rec = _record(TelegramRoute(chat_id=67890, thread_id=1025524), "bb61e719")
    await _crashed_daemon_with_old_snapshot(config, rec, age=30.0)  # fresh: it resumes
    restored = _bot(config)
    await restored.initialize_runtime()
    restored._primary_bot = MagicMock()
    sent_html = AsyncMock(return_value=[])
    monkeypatch.setattr(restored, "_send_system_html_message", sent_html)
    monkeypatch.setattr(restored, "_run_maintenance_resume", AsyncMock())
    marker = maint.ResumeMarker(
        requested_at=time.time(),
        source="test",
        entries=[
            maint.ResumeEntry(
                chat_id=rec.child_route.chat_id,
                thread_id=rec.child_route.thread_id,
                session_id=rec.child_session_id,
                task_id=rec.task_id,
            )
        ],
    )
    assert restored._start_restart_interrupted_notices(marker) is None
    parent = restored._get_state(PARENT, create=False)
    assert parent.hook_state.message_queue.qsize() == 0
    await restored.shutdown()


@pytest.mark.asyncio
async def test_interrupted_notice_survives_a_failed_telegram_send(config, monkeypatch):
    """V1 finding 1: a send error must not swallow the queued notice to the parent."""
    rec = _record(TelegramRoute(chat_id=67890, thread_id=1025506), "t-sendfail")
    await _crashed_daemon_with_old_snapshot(config, rec, age=989.0)
    restored = _bot(config)
    await restored.initialize_runtime()
    restored._primary_bot = MagicMock()
    monkeypatch.setattr(restored, "_send_system_html_message", AsyncMock(side_effect=RuntimeError("Bad Gateway")))
    restored.start_maintenance_resume()
    for _ in range(5):
        await asyncio.sleep(0)
    parent = restored._get_state(PARENT, create=False)
    assert parent.hook_state.message_queue.qsize() == 1
    await restored.shutdown()


@pytest.mark.asyncio
async def test_resume_entry_that_is_skipped_still_notifies_the_parent(config, monkeypatch):
    """V1 finding 3: a marker entry whose resume is skipped (no bot) is not silently dropped."""
    rec = _record(TelegramRoute(chat_id=67890, thread_id=1025507), "t-skipped")
    await _crashed_daemon_with_old_snapshot(config, rec, age=989.0)
    restored = _bot(config)
    await restored.initialize_runtime()
    restored._primary_bot = MagicMock()
    monkeypatch.setattr(restored, "_send_system_html_message", AsyncMock(return_value=[]))
    child_state = restored._get_state(rec.child_route, create=False)
    real_bot_for_state = restored._bot_for_state
    monkeypatch.setattr(
        restored, "_bot_for_state", lambda state: None if state is child_state else real_bot_for_state(state)
    )
    entry = maint.ResumeEntry(
        chat_id=rec.child_route.chat_id,
        thread_id=rec.child_route.thread_id,
        session_id=rec.child_session_id,
        task_id=rec.task_id,
    )
    assert restored._start_restart_interrupted_notices(
        maint.ResumeMarker(requested_at=time.time(), source="test", entries=[entry])
    ) is None  # excluded up front: it is meant to resume
    assert await restored._resume_maintenance_entry(entry, requested_at=time.time(), kind="crash") is None
    for _ in range(5):
        await asyncio.sleep(0)
    parent = restored._get_state(PARENT, create=False)
    assert parent.hook_state.message_queue.qsize() == 1
    await restored.shutdown()


# --- vault-rcbrn: a long reply still arriving is not a stall ------------------------


async def _sweep_reading(bot, now: float, cpu: float, rchar: int) -> int:
    return await bot._cli_hang_sweep(now=now, read_cpu=lambda pid: cpu, read_rchar=lambda pid: rchar)


@pytest.mark.asyncio
async def test_long_reply_still_streaming_is_not_marked_stalled(stalled_child):
    """22 Dec: 76 GLM replies of 4000+ tokens wrote nothing to the JSONL for 10-35 min."""
    bot, rec, parent, killed, sent_html, _ = stalled_child
    await _sweep_reading(bot, 1000.0, 0.0, 100)
    for i, now in enumerate((1600.0, 2200.0, 2900.0, 3500.0), start=1):
        await _sweep_reading(bot, now, i * 0.5, 100 + i * 4096)  # model stream bytes keep arriving
    assert killed == []
    assert rec.stalled_since is None
    assert _team_status(bot, rec.task_id)["runtime_status"] == "running"
    assert parent.hook_state.message_queue.qsize() == 0
    assert sent_html.await_args_list == []


@pytest.mark.asyncio
async def test_reading_stops_then_the_quiet_stretch_counts_from_the_last_byte(stalled_child):
    bot, rec, parent, _, _, _ = stalled_child
    await _sweep_reading(bot, 1000.0, 0.0, 100)
    await _sweep_reading(bot, 1500.0, 0.0, 5000)  # last byte read around here
    await _sweep_reading(bot, 3000.0, 0.0, 5000)  # 1500 s since the last byte: under 30 min
    assert rec.stalled_since is None and parent.hook_state.message_queue.qsize() == 0
    await _sweep_reading(bot, 3400.0, 0.0, 5000)  # 1900 s with nothing read
    assert rec.stalled_since == 1000.0
    assert parent.hook_state.message_queue.qsize() == 1


@pytest.mark.asyncio
async def test_reading_again_clears_a_shown_stall(stalled_child):
    bot, rec, parent, _, _, _ = stalled_child
    await _sweep_reading(bot, 1000.0, 0.0, 100)
    await _sweep_reading(bot, 2900.0, 0.0, 100)
    assert rec.stalled_since is not None
    parent.hook_state.message_queue.get_nowait()
    await _sweep_reading(bot, 3000.0, 0.0, 9000)  # the tool or model started sending again
    assert rec.stalled_since is None
    assert _team_status(bot, rec.task_id)["runtime_status"] == "running"
    await _sweep_reading(bot, 4900.0, 0.0, 9000)  # quiet again for 1900 s: a new episode
    assert parent.hook_state.message_queue.qsize() == 1


def test_read_proc_rchar_reads_this_process():
    import os
    from obs_agent.telegram import _read_proc_rchar

    first = _read_proc_rchar(os.getpid())
    Path("/proc/self/status").read_text()
    assert first is not None and _read_proc_rchar(os.getpid()) > first
    assert _read_proc_rchar(2**22 + 12345) is None
