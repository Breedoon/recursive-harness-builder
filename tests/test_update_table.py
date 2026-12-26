"""obs-145: the parts of the update table that kill tests do not reach."""

from __future__ import annotations

import asyncio
import os
import sqlite3
import subprocess
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from telegram.request import HTTPXRequest

from obs_agent import telegram as tg
from obs_agent.queueing import QueuedMessage
from obs_agent.update_table import SCHEMA, UpdateTable

CHAT = 67890


def _raw(update_id: int, number: int, text: str = "x") -> dict:
    return {"update_id": update_id,
            "message": {"message_id": number, "chat": {"id": CHAT}, "text": text, "from": {"id": 12345}}}


def _bot(config, tmp_path) -> tg.TelegramBot:
    bot = tg.TelegramBot(config, enable_background_poller=False)
    bot._update_table = UpdateTable(tmp_path / "u.sqlite3", "1")
    return bot


def _states(bot) -> dict[int, str]:
    return dict(bot._update_table._conn.execute("SELECT id, state FROM telegram"))


async def test_updates_that_cannot_be_saved_are_handled_all_the_same(monkeypatch):
    result = [_raw(1, 1)]
    post = AsyncMock(return_value=result)
    monkeypatch.setattr(HTTPXRequest, "post", post)
    request = tg._TelegramPollingRequest()

    def record(updates):
        raise OSError("disk full")

    request.record_updates = record
    assert await request.post("https://x/bot1/getUpdates") == result
    assert post.await_count == 1


def test_a_full_table_raises_an_alarm_and_nothing_else(tmp_path):
    alarms: list = []
    table = UpdateTable(tmp_path / "door.db", "1", alarms.append)
    table._conn.execute("PRAGMA max_page_count=1")
    assert table.put([_raw(i, i, "x" * 5000) for i in range(1, 9)]) == set()
    assert alarms and not list(tmp_path.glob("door.db.damaged-*"))


def test_a_locked_table_is_not_put_aside(tmp_path):
    alarms: list = []
    table = UpdateTable(tmp_path / "door.db", "1", alarms.append)
    other = sqlite3.connect(tmp_path / "door.db", isolation_level=None)
    other.execute("BEGIN EXCLUSIVE")
    assert table.put([_raw(1, 1)]) == set() and table.facts(CHAT, 1) == (False, None, 0)
    other.execute("COMMIT")
    table.put([_raw(2, 2)])
    assert [row["id"] for row in table.open_rows()] == [2]
    assert alarms and not list(tmp_path.glob("door.db.damaged-*"))


def test_bad_row_cannot_block_delivery_or_acknowledgements(tmp_path):
    alarms = []
    table = UpdateTable(tmp_path / "door.db", "1", alarms.append)
    table.put([_raw(1, 1), _raw(2, 2)])
    table._conn.execute("UPDATE telegram SET raw='{', came='broken' WHERE id=1")
    assert table.facts(CHAT, 1) == (False, None, 0) and alarms
    assert table.facts(CHAT, 2)[1] is not None
    assert table.done_messages(CHAT, [2], "turn_began")
    assert [r["id"] for r in table.open_rows()] == [1]


async def test_busy_ack_is_retried_without_blocking_the_loop(config, tmp_path):
    bot = _bot(config, tmp_path)
    table = bot._update_table
    table.put([_raw(1, 1)])
    assert table._conn.execute("PRAGMA busy_timeout").fetchone()[0] == 0
    other = sqlite3.connect(tmp_path / "u.sqlite3", isolation_level=None)
    other.execute("BEGIN EXCLUSIVE")
    try:
        bot._updates_done(CHAT, [1], "turn_began")
        assert bot._detached_wake_tasks
    finally:
        other.close()
    await asyncio.wait_for(asyncio.gather(*bot._detached_wake_tasks), 2)
    assert table.is_done(1)


def test_a_healthy_file_the_binary_just_made_is_not_moved(tmp_path):
    table = UpdateTable(tmp_path / "door.db", "1")
    table.put([_raw(1, 1)])
    table._put_aside(sqlite3.DatabaseError("seen before the binary replaced it"))
    assert not list(tmp_path.glob("door.db.damaged-*"))
    assert len(table.open_rows()) == 1


def test_a_dropped_table_is_made_again(tmp_path):
    table = UpdateTable(tmp_path / "door.db", "1")
    table._conn.execute("DROP TABLE telegram")
    table.put([_raw(1, 1)])
    assert [row["id"] for row in table.open_rows()] == [1]


async def test_the_alarm_reaches_the_inbox_of_the_agents(config, tmp_path, monkeypatch):
    routes = tmp_path / "routes.json"
    routes.write_text('{"trunk": {"team": "t", "agent": "a"}}')
    monkeypatch.setenv("OBS_ALERT_ROUTES", str(routes))
    append = AsyncMock()
    monkeypatch.setattr("obs_agent.tools.append_inbox_entry_once", append)
    bot = _bot(config, tmp_path)
    bot._update_table_trouble("full")
    bot._update_table_trouble("full")
    await asyncio.sleep(0)
    assert append.call_count == 1 and append.call_args.args[:2] == ("t", "a")


def test_the_table_is_written_before_the_position_moves(tmp_path):
    table = UpdateTable(tmp_path / "u.sqlite3", "1")
    assert table._conn.execute("PRAGMA synchronous").fetchone()[0] == 2  # FULL
    assert table.put([_raw(1, 1), {"update_id": 2, "edited_message": {}}]) == set()
    assert table.put([_raw(1, 1)]) == {1}
    assert [row["id"] for row in table.open_rows()] == [1]


def test_a_damaged_file_is_put_aside(tmp_path):
    (tmp_path / "door.db").write_bytes(b"not a database" * 100)
    assert UpdateTable(tmp_path / "door.db", "1").open_rows() == []
    assert list(tmp_path.glob("door.db.damaged-*"))
    assert (tmp_path / "door.damaged").read_text().startswith("door.db.damaged-"), "the binary mends from it"


def _shape(sql: str) -> tuple:
    db = sqlite3.connect(":memory:")
    db.executescript(sql)
    columns = db.execute("PRAGMA table_xinfo(telegram)").fetchall()
    indexes = db.execute(
        "SELECT sql FROM sqlite_master WHERE tbl_name='telegram' AND type='index' AND sql IS NOT NULL ORDER BY name"
    ).fetchall()
    return columns, [" ".join(row[0].split()) for row in indexes]


def _binary_source() -> str | None:
    """obs-cli's base.rs: a given file, else main's or the fetched 2d branch's."""
    given = os.environ.get("OBS_TEST_CORE_BASE_RS")
    if given:
        return Path(given).read_text()
    for ref in ("origin/main:", "origin/obs-137-2d-turns:"):
        try:
            found = subprocess.run(
                ["git", "-C", "/workspace/obs-cli", "show", f"{ref}crates/core/src/base.rs"],
                capture_output=True, text=True, timeout=20,
            )
        except (OSError, subprocess.TimeoutExpired):
            return None
        if found.returncode == 0:
            return found.stdout
    return None


def test_the_table_is_the_new_binarys():
    source = _binary_source()
    if source is None:
        pytest.skip("obs-cli is not here; give its base.rs in OBS_TEST_CORE_BASE_RS")
    tables = source.split('const TABLES: &str = "', 1)[1].split('\n";', 1)[0].replace('\\"', '"')
    assert _shape(SCHEMA) == _shape(tables)


def test_stop_scopes(tmp_path):
    table = UpdateTable(tmp_path / "u.sqlite3", "1")
    other = _raw(2, 2)
    other["message"]["message_thread_id"] = 9
    table.put([_raw(1, 1), other, _raw(5, 5)])
    table.stop(chat=CHAT, topic=None, before=3)
    assert {r["id"]: r["state"] for r in table.open_rows()} == {1: "stopped", 2: "new", 5: "new"}


def test_a_message_from_before_an_agent_task_stop_does_not_lift_it(config, tmp_path, monkeypatch):
    (tmp_path / "mode").write_text("on")
    monkeypatch.setenv("OBS_UPDATE_TABLE_MODE_FILE", str(tmp_path / "mode"))
    bot = _bot(config, tmp_path)
    bot._update_table.put([_raw(1, 100)])
    state = bot._get_state(tg.TelegramRoute(CHAT, None))
    state.hook_state.stop_latched_at = 4e9  # stopped after the message came
    assert bot._update_history(state, 100)[0] is True
    state.hook_state.stop_latched_at = 1.0
    assert bot._update_history(state, 100)[0] is False


def test_a_held_message_starts_no_turn(config, tmp_path):
    bot = _bot(config, tmp_path)
    state = bot._get_state(tg.TelegramRoute(CHAT, None))
    held = QueuedMessage("a", telegram_message_id=1, stopped=True)
    assert not tg.TelegramBot._is_wake_worthy(state, [held])
    assert tg.TelegramBot._is_wake_worthy(state, [held, QueuedMessage("b", telegram_message_id=2)])


async def test_a_deleted_topic_leaves_nothing_to_resend(config, tmp_path):
    bot = _bot(config, tmp_path)
    update = _raw(1, 100)
    update["message"]["message_thread_id"] = 7
    bot._update_table.put([update])
    await bot._drop_route_state(tg.TelegramRoute(CHAT, 7))
    assert _states(bot) == {1: "done"}
