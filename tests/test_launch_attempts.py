"""vault-6dmhk.1: exact launch-attempt identifiers and restore provenance for the limits audit.

The admission hook logs the CLI's tool_use_id (agent calls) or the control request's
idempotency key (obs-agentctl). OBS persists the same identifier with the handle it
created, so the audit joins decisions to launches exactly, and a restart that restores
a handle is recorded apart from a launch.
"""
from __future__ import annotations

import inspect
import time
from unittest.mock import AsyncMock, patch

from obs_agent import control
from obs_agent.telegram import TelegramBot, TelegramRoute, _ForkTaskRecord
from obs_agent.telegram_state_store import TelegramStateStore
from tests.test_cache_readiness import _jsonl
from tests import test_control as _tc
from tests.test_telegram import _TEST_GAP, _state


def _store(tmp_path):
    store = TelegramStateStore(tmp_path / "state.sqlite3")
    store.initialize()
    return store


def _rows(store, table):
    return [dict(r) for r in store._require_conn().execute(f"SELECT * FROM {table} ORDER BY rowid").fetchall()]


def test_attempt_is_recorded_once_and_the_first_binding_stays(tmp_path):
    store = _store(tmp_path)
    assert store.record_launch_attempt(attempt_key="toolu_A", key_kind="tool_use_id", task_id="t1",
                                       launch_kind="new", requested_model="sonnet", effective_model="claude-sonnet")
    # a retried or duplicated call carrying the same key never rebinds it to another handle
    assert not store.record_launch_attempt(attempt_key="toolu_A", key_kind="tool_use_id", task_id="t2",
                                           launch_kind="new")
    rows = _rows(store, "launch_attempt")
    assert [(r["attempt_key"], r["task_id"], r["requested_model"], r["effective_model"]) for r in rows] == [
        ("toolu_A", "t1", "sonnet", "claude-sonnet")]


def test_same_text_in_the_two_key_kinds_is_two_attempts_and_empty_keys_are_ignored(tmp_path):
    store = _store(tmp_path)
    assert store.record_launch_attempt(attempt_key="k1", key_kind="tool_use_id", task_id="t1", launch_kind="new")
    assert store.record_launch_attempt(attempt_key="k1", key_kind="idempotency_key", task_id="t1", launch_kind="new")
    assert not store.record_launch_attempt(attempt_key="  ", key_kind="tool_use_id", task_id="t1", launch_kind="new")
    assert len(_rows(store, "launch_attempt")) == 2


def test_resumes_of_one_handle_are_separate_attempts(tmp_path):
    store = _store(tmp_path)
    for key, kind in (("toolu_1", "new"), ("toolu_2", "resume"), ("toolu_3", "resume")):
        store.record_launch_attempt(attempt_key=key, key_kind="tool_use_id", task_id="t1", launch_kind=kind)
    assert [r["launch_kind"] for r in _rows(store, "launch_attempt")] == ["new", "resume", "resume"]


def test_prune_drops_old_attempts_and_restores(tmp_path):
    store = _store(tmp_path)
    store.record_launch_attempt(attempt_key="old", key_kind="tool_use_id", task_id="t1", launch_kind="new")
    store.record_launch_attempt(attempt_key="new", key_kind="tool_use_id", task_id="t2", launch_kind="new")
    store._require_conn().execute("UPDATE launch_attempt SET recorded_at = ? WHERE attempt_key = 'old'",
                                  (time.time() - 40 * 86400,))
    store.record_task_handle_restore(task_id="t1", restored_at=time.time() - 40 * 86400)
    store.record_task_handle_restore(task_id="t2")
    store.prune(retention_days=30)
    assert [r["attempt_key"] for r in _rows(store, "launch_attempt")] == ["new"]
    assert [r["task_id"] for r in _rows(store, "task_handle_restore")] == ["t2"]


def test_schema_is_added_to_an_existing_database(tmp_path):
    path = tmp_path / "state.sqlite3"
    first = TelegramStateStore(path)
    first.initialize()
    first._require_conn().execute("DROP TABLE launch_attempt")
    first._require_conn().execute("DROP TABLE task_handle_restore")
    second = TelegramStateStore(path)
    second.initialize()
    assert second.record_launch_attempt(attempt_key="k", key_kind="tool_use_id", task_id="t", launch_kind="new")


def _bot(config):
    return TelegramBot(config, fragment_gap=_TEST_GAP, enable_background_poller=False)


def _record(child, task_id="task-1"):
    return _ForkTaskRecord(task_id=task_id, parent_route=TelegramRoute(chat_id=1, thread_id=9),
                           parent_session_id_at_launch="sid-parent", parent_source_uuid="u",
                           child_route=child.route, child_session_id=f"sid-{task_id}", prompt="p",
                           description="Fixer", team_name=_tc.TEAM, agent_name=f"0123456789-{task_id}")


def test_launch_records_both_identifiers_and_the_models(config):
    bot = _bot(config)
    record = _record(_state(bot, thread_id=60))
    bot._record_launch_attempt(record, {"tool_use_id": "toolu_X", "launch_idempotency_key": "idem-1",
                                        "model": "sonnet"}, launch_kind="new")
    rows = _rows(bot._state_store, "launch_attempt")
    assert {(r["attempt_key"], r["key_kind"]) for r in rows} == {("toolu_X", "tool_use_id"), ("idem-1", "idempotency_key")}
    assert {r["task_id"] for r in rows} == {"task-1"} and {r["requested_model"] for r in rows} == {"sonnet"}
    assert {r["parent_session_id"] for r in rows} == {"sid-parent"} and {r["display_name"] for r in rows} == {"Fixer"}


def test_call_without_an_identifier_records_nothing(config):
    bot = _bot(config)
    bot._record_launch_attempt(_record(_state(bot, thread_id=61)), {"model": "sonnet"}, launch_kind="new")
    assert _rows(bot._state_store, "launch_attempt") == []


def test_a_failing_store_never_fails_the_launch(config):
    bot = _bot(config)
    record = _record(_state(bot, thread_id=62))
    with patch.object(bot._state_store, "record_launch_attempt", side_effect=RuntimeError("disk")):
        bot._record_launch_attempt(record, {"tool_use_id": "toolu_Y"}, launch_kind="new")  # must not raise


def test_restart_restores_a_recent_handle_as_a_restore_not_a_launch(config):
    bot = _bot(config)
    recent = _record(_state(bot, thread_id=63), "recent")
    old = _record(_state(bot, thread_id=64), "old")
    old.created_at = time.time() - 3 * 86400
    bot._record_launch_attempt(recent, {"tool_use_id": "toolu_R"}, launch_kind="new")
    bot._persist_task_handle_record(recent)
    bot._persist_task_handle_record(old)
    restarted = _bot(config)
    restarted._restore_state_from_store()
    assert [r["task_id"] for r in _rows(restarted._state_store, "task_handle_restore")] == ["recent"]
    # the restore added no attempt and kept the original one
    assert [(r["attempt_key"], r["task_id"]) for r in _rows(restarted._state_store, "launch_attempt")] == [("toolu_R", "recent")]


async def test_control_launch_carries_the_request_key_to_the_handler(config, tmp_path):
    bot = _bot(config)
    _tc.TestBotDispatchReusesAgentTools()._parent(bot).last_bot = object()
    bot._launch_fork_task = AsyncMock(return_value={"content": [{"type": "text", "text": "AgentTask launched."}]})
    path = _jsonl(tmp_path, model="claude-opus-5-5", age_seconds=60)
    with patch("obs_agent.telegram.find_session_jsonl", return_value=path):
        result = await bot._control_dispatch("launch", "cron", {
            "parent_team": _tc.TEAM, "parent_agent": "parent-agent", "display_name": "Fixer", "prompt": "fix",
            "fork": False, "_idempotency_key": "watchdog-2026-12-13T14"})
    assert result["ok"] is True, result
    assert bot._launch_fork_task.await_args.kwargs["args"]["launch_idempotency_key"] == "watchdog-2026-12-13T14"


async def test_control_launch_without_a_key_passes_none(config, tmp_path):
    bot = _bot(config)
    _tc.TestBotDispatchReusesAgentTools()._parent(bot).last_bot = object()
    bot._launch_fork_task = AsyncMock(return_value={"content": [{"type": "text", "text": "ok"}]})
    path = _jsonl(tmp_path, model="claude-opus-5-5", age_seconds=60)
    with patch("obs_agent.telegram.find_session_jsonl", return_value=path):
        await bot._control_dispatch("launch", "cron", {
            "parent_team": _tc.TEAM, "parent_agent": "parent-agent", "display_name": "Fixer", "prompt": "fix", "fork": False})
    assert bot._launch_fork_task.await_args.kwargs["args"]["launch_idempotency_key"] is None


def test_the_server_hands_the_request_key_to_launches_only():
    src = inspect.getsource(control.ControlServer._respond)
    assert 'op in ("launch", "new_tree")' in src and 'args["_idempotency_key"] = key' in src
