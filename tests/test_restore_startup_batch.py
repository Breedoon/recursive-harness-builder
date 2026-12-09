"""Startup restore writes rows in one transaction and each team config once (ops-1028.3).

Before, restore rewrote every handle's DB rows one autocommit at a time and rewrote
its team's config.json once per handle (~27 GB of JSON for 16k handles). The fix
must keep what resume needs: every handle, worker mapping, config member and inbox,
the rows' load order (updated_at) and their retention keep-alive.
"""

from __future__ import annotations

import json
import sqlite3
import time
from pathlib import Path

import pytest

from obs_agent.telegram import TelegramBot, TelegramRoute, _ForkTaskRecord

PARENT = TelegramRoute(chat_id=67890, thread_id=500)


def _bot(config) -> TelegramBot:
    return TelegramBot(config, fragment_gap=0.05, enable_background_poller=False)


def _record(n: int, team: str) -> _ForkTaskRecord:
    return _ForkTaskRecord(
        task_id=f"t-{n}",
        parent_route=PARENT,
        parent_session_id_at_launch="sid-parent",
        parent_source_uuid="uuid-parent",
        child_route=TelegramRoute(chat_id=67890, thread_id=600 + n),
        child_session_id=f"sid-{n}",
        prompt="p",
        description=f"worker {n}",
        status="completed",
        is_fork=True,
        launch_tool_name="AgentTask",
        team_name=team,
        agent_name=f"agent-{n}",
        emit_parent_callback=False,
    )


async def _first_daemon(config, records: list[_ForkTaskRecord]) -> None:
    first = _bot(config)
    parent = first._get_state(PARENT, topic_title="Parent")
    parent.session_manager.set_session_id("sid-parent")
    first._persist_state_for_route(PARENT)
    for rec in records:
        child = first._get_state(rec.child_route, topic_title="Child")
        child.session_manager.set_session_id(rec.child_session_id)
        child.agent_lineage = ("Root", f"Child {rec.task_id}")
        first._fork_tasks_by_id[rec.task_id] = rec
        first._fork_task_by_child_route[rec.child_route] = rec.task_id
        first._register_team_worker_record(rec)
        first._persist_state_for_route(rec.child_route)
    await first.shutdown()


def _config_path(team: str) -> Path:
    return Path.home() / ".claude" / "teams" / team / "config.json"


def _rows(config, table: str) -> list[sqlite3.Row]:
    conn = sqlite3.connect(config.telegram_state_db_path)
    conn.row_factory = sqlite3.Row
    try:
        return conn.execute(f"SELECT * FROM {table} ORDER BY updated_at ASC").fetchall()
    finally:
        conn.close()


@pytest.mark.asyncio
async def test_restore_does_not_rewrite_unchanged_team_configs(config, monkeypatch):
    records = [_record(n, "team-a0") for n in range(6)] + [_record(n, "team-b0") for n in range(6, 9)]
    await _first_daemon(config, records)
    before = {team: _config_path(team).read_text() for team in ("team-a0", "team-b0")}

    writes: list[Path] = []
    original_write = Path.write_text

    def counting_write(self, *args, **kwargs):
        if self.name == "config.json":
            writes.append(self)
        return original_write(self, *args, **kwargs)

    monkeypatch.setattr(Path, "write_text", counting_write)
    bot = _bot(config)
    await bot.initialize_runtime()

    # Nothing changed, so nothing is rewritten and the stamps stay as they were.
    assert writes == []
    assert {team: _config_path(team).read_text() for team in ("team-a0", "team-b0")} == before
    for rec in records:
        key = (rec.team_name, rec.agent_name)
        assert bot._team_worker_records[key] == rec.task_id
        assert bot._fork_tasks_by_id[rec.task_id].child_session_id == rec.child_session_id
        assert (Path.home() / ".claude" / "teams" / rec.team_name / "inboxes" / f"{rec.agent_name}.json").exists()
    await bot.shutdown()


@pytest.mark.asyncio
async def test_restore_writes_a_changed_team_config_once_with_every_member(config, monkeypatch):
    records = [_record(n, "team-a1") for n in range(5)]
    await _first_daemon(config, records)
    # A member removed outside OBS and a missing inbox must come back, in one write.
    path = _config_path("team-a1")
    payload = json.loads(path.read_text())
    payload["members"] = [m for m in payload["members"] if m.get("name") != "agent-2"]
    path.write_text(json.dumps(payload))
    (path.parent / "inboxes" / "agent-3.json").unlink()

    writes: list[Path] = []
    original_write = Path.write_text

    def counting_write(self, *args, **kwargs):
        if self.name == "config.json":
            writes.append(self)
        return original_write(self, *args, **kwargs)

    monkeypatch.setattr(Path, "write_text", counting_write)
    bot = _bot(config)
    await bot.initialize_runtime()

    assert writes == [path]
    names = [m.get("name") for m in json.loads(path.read_text())["members"]]
    assert set(names) == {"team-lead"} | {f"agent-{n}" for n in range(5)}, names
    restored = next(m for m in json.loads(path.read_text())["members"] if m.get("name") == "agent-2")
    assert restored["obs"]["lineage"] == ["Root", "Child t-2"]
    assert (path.parent / "inboxes" / "agent-3.json").exists()
    await bot.shutdown()


@pytest.mark.asyncio
async def test_restore_matches_the_per_handle_path_apart_from_stamps(config, tmp_path):
    """The batched config equals what the old one-write-per-handle path produced."""
    records = [_record(n, "team-a2") for n in range(4)]
    await _first_daemon(config, records)
    path = _config_path("team-a2")
    path.unlink()  # both paths now build the config from nothing

    bot = _bot(config)
    await bot.initialize_runtime()
    batched = json.loads(path.read_text())
    await bot.shutdown()

    path.unlink()
    old = _bot(config)
    old._state_store.initialize()
    for rec in records:
        state = old._get_state(rec.child_route, create=True)
        state.agent_lineage = ("Root", f"Child {rec.task_id}")
        old._register_team_worker_record(rec)  # not restoring: writes per handle
    per_handle = json.loads(path.read_text())

    strip = TelegramBot._member_without_stamps
    assert {k: v for k, v in batched.items() if k not in {"members", "createdAt"}} == {
        k: v for k, v in per_handle.items() if k not in {"members", "createdAt"}
    }
    assert [strip(m) for m in batched["members"]] == [strip(m) for m in per_handle["members"]]


@pytest.mark.asyncio
async def test_restore_keeps_row_order_and_refreshes_every_row(config):
    records = [_record(n, "team-a3") for n in range(5)]
    await _first_daemon(config, records)
    before = _rows(config, "task_handle_state")
    started = time.time()

    bot = _bot(config)
    await bot.initialize_runtime()
    await bot.shutdown()

    after = _rows(config, "task_handle_state")
    assert [r["task_id"] for r in after] == [r["task_id"] for r in before]
    assert all(r["updated_at"] >= started for r in after)  # retention keep-alive kept
    workers = {(r["team_name"], r["agent_name"]): r["task_id"] for r in _rows(config, "team_worker_state")}
    assert workers == {(rec.team_name, rec.agent_name): rec.task_id for rec in records}


@pytest.mark.asyncio
async def test_restore_failure_rolls_back_the_row_writes(config, monkeypatch):
    records = [_record(n, "team-a4") for n in range(3)]
    await _first_daemon(config, records)
    before = [tuple(r) for r in _rows(config, "task_handle_state")]

    bot = _bot(config)
    calls = {"n": 0}
    original = TelegramBot._register_team_worker_record

    def failing(self, record, **kwargs):
        calls["n"] += 1
        if calls["n"] == 2:
            raise RuntimeError("boom")
        return original(self, record, **kwargs)

    monkeypatch.setattr(TelegramBot, "_register_team_worker_record", failing)
    with pytest.raises(RuntimeError):
        await bot.initialize_runtime()
    assert bot._team_projection_batch is None
    assert [tuple(r) for r in _rows(config, "task_handle_state")] == before
