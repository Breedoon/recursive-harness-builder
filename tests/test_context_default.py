"""obs-115: the 500K default budget, and sessions begun before it keeping theirs."""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

import pytest

from obs_agent import context_default
from obs_agent.config import OBSConfig
from obs_agent.context_jsonl import _encode_project_path
from obs_agent.session import SessionManager


@pytest.fixture
def env(tmp_path, monkeypatch):
    home = tmp_path / "home"
    monkeypatch.setenv("HOME", str(home))
    vault = tmp_path / "vault"
    vault.mkdir()
    state = tmp_path / "state"
    state.mkdir()
    (state / "telegram-state.sqlite3").write_bytes(b"")
    config = OBSConfig(vault_path=vault, telegram_state_db_path=state / "telegram-state.sqlite3")
    projects = home / ".claude" / "projects" / _encode_project_path(vault)
    projects.mkdir(parents=True)
    context_default._scan.cache_clear()
    return config, state, projects


def _iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, timezone.utc).isoformat().replace("+00:00", "Z")


def _transcript(projects: Path, session_id: str, born: float, *, ctx: int = 50_000, compacted: float | None = None) -> None:
    rows = [
        {"type": "queue-operation", "operation": "enqueue"},
        {"type": "user", "timestamp": _iso(born), "message": {"role": "user", "content": "x"}},
        {"type": "assistant", "timestamp": _iso(born + 1), "message": {"id": "m1", "role": "assistant",
         "usage": {"input_tokens": 10, "cache_read_input_tokens": ctx - 10, "cache_creation_input_tokens": 0}}},
    ]
    if compacted is not None:
        rows.append({"type": "system", "subtype": "compact_boundary", "timestamp": _iso(compacted)})
        rows.append({"type": "assistant", "timestamp": _iso(compacted + 1), "message": {"id": "m2", "role": "assistant",
                     "usage": {"input_tokens": 10, "cache_read_input_tokens": 30_000, "cache_creation_input_tokens": 0}}})
    (projects / f"{session_id}.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows))


def _cutover(state: Path, ts: float) -> None:
    (state / context_default.CUTOVER_FILENAME).write_text(json.dumps({"cutover": _iso(ts)}))


def _build(config, model, session_id=None):
    manager = SessionManager(config=config)
    manager.model_override = model
    if session_id:
        manager.set_session_id(session_id)
    with patch("obs_agent.cache_proxy_lifecycle.should_use_proxy", return_value=True):
        options = manager.create_options()
    return manager, options


def test_cutover_is_recorded_once_and_never_moved(tmp_path):
    first = context_default.cutover_timestamp(tmp_path, now=1_000_000.0)
    assert first == 1_000_000.0
    assert context_default.cutover_timestamp(tmp_path, now=2_000_000.0) == 1_000_000.0


def test_fresh_session_gets_500k_and_keeps_the_1m_selector(env):
    config, state, _projects = env
    manager, options = _build(config, "opus")
    assert options.env["OBS_CONTEXT_WINDOW_ESTIMATE_TOKENS"] == "500000"
    assert manager.hook_state.effective_model == "claude-opus-5-5[500k]"
    # Cache safety: the CLI selector is the same as under the old 1M default.
    assert options.model == "claude-opus-5-5[1m]"
    # The first plan of any session records the cutover.
    assert (state / context_default.CUTOVER_FILENAME).exists()


def test_session_born_before_cutover_keeps_the_model_window(env):
    config, state, projects = env
    _cutover(state, 2_000_000_000.0)
    _transcript(projects, "old-session", 1_900_000_000.0)
    manager, options = _build(config, "opus", "old-session")
    assert options.env["OBS_CONTEXT_WINDOW_ESTIMATE_TOKENS"] == "1000000"
    assert manager.hook_state.effective_model == "claude-opus-5-5[1m]"
    assert options.model == "claude-opus-5-5[1m]"
    old_pct = float(options.env["CLAUDE_AUTOCOMPACT_PCT_OVERRIDE"])

    _transcript(projects, "new-session", 2_100_000_000.0)
    _manager, new_options = _build(config, "opus", "new-session")
    assert new_options.env["OBS_CONTEXT_WINDOW_ESTIMATE_TOKENS"] == "500000"
    assert new_options.model == options.model
    assert float(new_options.env["CLAUDE_AUTOCOMPACT_PCT_OVERRIDE"]) < old_pct / 2 + 1


def test_old_gpt_session_keeps_its_872k_window(env):
    config, state, projects = env
    _cutover(state, 2_000_000_000.0)
    _transcript(projects, "old-gpt", 1_900_000_000.0)
    _manager, options = _build(config, "terra", "old-gpt")
    assert options.env["OBS_CONTEXT_WINDOW_ESTIMATE_TOKENS"] == "872000"


def test_explicit_budget_wins_for_old_and_new_sessions(env):
    config, state, projects = env
    _cutover(state, 2_000_000_000.0)
    _transcript(projects, "old-explicit", 1_900_000_000.0)
    _m, options = _build(config, "opus[300k]", "old-explicit")
    assert options.env["OBS_CONTEXT_WINDOW_ESTIMATE_TOKENS"] == "300000"
    _m, options = _build(config, "opus[1m]")
    assert options.env["OBS_CONTEXT_WINDOW_ESTIMATE_TOKENS"] == "1000000"


def test_unknown_birth_means_new_default(env):
    config, state, _projects = env
    _cutover(state, 2_000_000_000.0)
    _m, options = _build(config, "opus", "no-transcript")
    assert options.env["OBS_CONTEXT_WINDOW_ESTIMATE_TOKENS"] == "500000"


def test_missing_state_dir_never_blocks_a_launch(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    vault = tmp_path / "vault"
    vault.mkdir()
    config = OBSConfig(vault_path=vault, telegram_state_db_path=tmp_path / "absent" / "db.sqlite3")
    _m, options = _build(config, "opus", "whatever")
    assert options.env["OBS_CONTEXT_WINDOW_ESTIMATE_TOKENS"] == "500000"
    assert not (tmp_path / "absent").exists()


@pytest.mark.parametrize("child,parent,expected", [
    ("claude-sonnet-5-5", "claude-opus-5-5[1m]", "claude-sonnet-5-5[1m]"),
    ("claude-sonnet-5-5", "claude-opus-5-5", "claude-sonnet-5-5"),
    ("claude-sonnet-5-5[300k]", "claude-opus-5-5[1m]", "claude-sonnet-5-5[300k]"),
    ("claude-haiku-4-5", "claude-opus-5-5[1m]", "claude-haiku-4-5"),  # 200K window: nothing to carry
    ("gpt-6.1-terra", "gpt-6.2-sol[1m]", "gpt-6.1-terra[872k]"),
    ("claude-sonnet-5-5", None, "claude-sonnet-5-5"),
])
def test_fork_keeps_a_larger_explicit_parent_budget(child, parent, expected):
    from obs_agent.telegram import _fork_keeps_parent_budget

    assert _fork_keeps_parent_budget(child, parent) == expected


def test_post_cutover_session_above_the_new_line_keeps_the_window(env):
    """A fork of a [1m] session (suffix not in the transcript) with 700K copied history."""
    config, state, projects = env
    _cutover(state, 2_000_000_000.0)
    _transcript(projects, "big-fork", 2_100_000_000.0, ctx=700_000)
    _m, options = _build(config, "glm", "big-fork")
    assert options.env["OBS_CONTEXT_WINDOW_ESTIMATE_TOKENS"] == "1048576"


def test_old_session_moves_to_500k_after_a_native_compaction(env):
    config, state, projects = env
    _cutover(state, 2_000_000_000.0)
    _transcript(projects, "old-compacted", 1_900_000_000.0, ctx=800_000, compacted=2_050_000_000.0)
    _m, options = _build(config, "opus", "old-compacted")
    assert options.env["OBS_CONTEXT_WINDOW_ESTIMATE_TOKENS"] == "500000"
    _transcript(projects, "old-compacted-before", 1_900_000_000.0, ctx=800_000, compacted=1_950_000_000.0)
    _m, options = _build(config, "opus", "old-compacted-before")
    assert options.env["OBS_CONTEXT_WINDOW_ESTIMATE_TOKENS"] == "1000000"


def test_unreadable_cutover_fails_toward_the_window_for_a_session_with_history(env):
    config, state, projects = env
    (state / context_default.CUTOVER_FILENAME).write_text("{not json")
    _transcript(projects, "has-history", 2_100_000_000.0)
    _m, options = _build(config, "opus", "has-history")
    assert options.env["OBS_CONTEXT_WINDOW_ESTIMATE_TOKENS"] == "1000000"
    _m, options = _build(config, "opus")
    assert options.env["OBS_CONTEXT_WINDOW_ESTIMATE_TOKENS"] == "500000"
