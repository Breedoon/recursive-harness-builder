"""Chats keep the alias and move to the newest version at a new session, never mid-session.

Daniel 2026-12-12 (dd75f2e6:c2c0a006): "I want default to always be latest model". Trunk
2026-12-23: aliases stay stored, resolve at each new session; an explicitly pinned version
stays pinned; a running conversation keeps its model (a switch re-bills its whole cache).
"""

from unittest.mock import MagicMock, patch

import pytest

from obs_agent.config import MODEL_RESOLUTION, is_floating_alias, model_line, model_request
from obs_agent.session import SessionManager


@pytest.fixture(autouse=True)
def _mock_obs_tools():
    with patch("obs_agent.session.create_obs_tools", return_value=MagicMock()):
        yield


@pytest.fixture(autouse=True)
def _fresh_session_models():
    from obs_agent import session as m

    saved = dict(m._SESSION_MODELS), set(m._NO_TRANSCRIPT_MODEL), m._SESSION_MODEL_SAVER
    m._SESSION_MODELS.clear(); m._NO_TRANSCRIPT_MODEL.clear(); m._SESSION_MODEL_SAVER = None
    yield
    m._SESSION_MODELS.clear(); m._SESSION_MODELS.update(saved[0])
    m._NO_TRANSCRIPT_MODEL.clear(); m._NO_TRANSCRIPT_MODEL.update(saved[1])
    m._SESSION_MODEL_SAVER = saved[2]


def _manager(config, *, override, session_id=None, pinned=None):
    mgr = SessionManager(config=config)
    mgr.model_override = override
    if session_id:
        mgr.set_session_id(session_id)
        mgr.pin_session_model(session_id, pinned)
    return mgr


def test_model_request_keeps_aliases_and_pins():
    assert model_request("Opus") == "opus"
    assert model_request("opus[1m]") == "opus[1m]"
    assert model_request("claude-opus-5-5") == "claude-opus-5-5"
    assert model_request("gpt-6.1-terra[200k]") == "gpt-6.1-terra[200k]"
    assert is_floating_alias("terra[1m]") and not is_floating_alias("claude-opus-5-5")


def test_model_line():
    assert model_line("claude-opus-5-5") == model_line("claude-opus-5-6") == "claude-opus"
    assert model_line("claude-sonnet-5-6") != model_line("claude-opus-5-6")
    assert model_line("gpt-6.1-terra") == model_line("gpt-5.6-terra") == "terra"
    assert model_line("gpt-6.2-sol") != model_line("gpt-6.1-terra")
    assert model_line("local-sparks-glm-5.3-flash-uncensored") == "local-sparks-glm-5.3-flash-uncensored"


def test_new_session_resolves_alias_to_newest(config):
    mgr = _manager(config, override="opus")
    assert mgr.effective_model == MODEL_RESOLUTION["opus"]
    assert mgr.requested_model == "opus"


def test_running_session_keeps_its_older_version(config):
    older = "claude-opus-5-5"
    assert MODEL_RESOLUTION["opus"] != older
    mgr = _manager(config, override="opus", session_id="s-old", pinned=older)
    assert mgr.effective_model == older
    mgr.model_override = "opus[1m]"
    assert mgr.effective_model == older + "[1m]"


def test_cleared_session_moves_to_newest(config):
    mgr = _manager(config, override="opus", session_id="s-old", pinned="claude-opus-5-5")
    assert mgr.effective_model == "claude-opus-5-5"
    mgr.reset()  # /clear, reset or checkpoint: the next session is new
    assert mgr.effective_model == MODEL_RESOLUTION["opus"]


def test_new_session_pins_the_model_it_was_built_with(config):
    mgr = _manager(config, override="opus")
    mgr._built_model = "claude-opus-5-5"  # e.g. built before an alias update
    mgr.set_session_id("s-new")
    assert mgr.effective_model == "claude-opus-5-5"
    mgr.set_session_id("s-new")  # re-reported: unchanged
    assert mgr.effective_model == "claude-opus-5-5"


def test_other_line_does_not_pin(config):
    # A route moved to another tier (e.g. Nala opus -> sonnet) runs the new tier's newest.
    mgr = _manager(config, override="sonnet", session_id="s-x", pinned="claude-opus-5-5")
    assert mgr.effective_model == MODEL_RESOLUTION["sonnet"]


def test_pin_for_another_session_is_ignored(config):
    mgr = _manager(config, override="opus", session_id="s-a", pinned="claude-opus-5-5")
    mgr._session_id = "s-b"
    assert mgr.effective_model == MODEL_RESOLUTION["opus"]


def test_explicit_version_stays_pinned(config):
    assert _manager(config, override="claude-opus-5-5").effective_model == "claude-opus-5-5"
    mgr = _manager(config, override="claude-opus-5-5", session_id="s-p", pinned="claude-opus-5-6")
    assert mgr.effective_model == "claude-opus-5-5"


def test_default_route_requests_the_default_alias(config):
    mgr = SessionManager(config=config)
    mgr.model_override = None
    if getattr(config, "default_model", None) and config.model == MODEL_RESOLUTION.get(config.default_model.lower()):
        assert mgr.requested_model == config.default_model.lower()
    else:
        assert mgr.requested_model == config.model


def test_route_state_keeps_request_and_resolved(tmp_path):
    from obs_agent.telegram_state_store import TelegramStateStore

    store = TelegramStateStore(tmp_path / "state.sqlite3")
    store.initialize()
    store.upsert_route_state(
        chat_id=-100, thread_id=7, session_id="s", topic_title="t", topic_icon_custom_emoji_id=None,
        child_fork_count=0, child_fork_base_title=None, notify_on_completion=False,
        last_inbound_message_id=None, model_override="claude-opus-5-5", model_request="opus",
    )
    (route,) = [r for r in store.load_snapshot().route_states if r.thread_id == 7]
    assert route.model_override == "claude-opus-5-5"
    assert route.model_request == "opus"


def test_one_time_migration_gives_legacy_rows_their_alias(tmp_path):
    import sqlite3

    from obs_agent.telegram_state_store import TelegramStateStore

    db = tmp_path / "state.sqlite3"
    store = TelegramStateStore(db)
    store.initialize()
    conn = sqlite3.connect(db)
    conn.execute("DELETE FROM obs_migration")
    for key, override in [("a", "claude-opus-5-5"), ("b", "claude-opus-5-5[1m]"), ("c", "claude-sonnet-4-6"),
                          ("d", "gpt-6.1-terra"), ("e", None), ("f", "local-sparks-glm-5.3-flash-uncensored[1m]")]:
        conn.execute("INSERT INTO route_state (route_key, chat_id, thread_id, child_fork_count, notify_on_completion,"
                     " model_override, updated_at) VALUES (?, -1, 1, 0, 1, ?, 0)", (key, override))
    conn.execute("UPDATE route_state SET model_request='claude-opus-5-5' WHERE route_key='a'")  # explicit pin stays
    conn.execute("INSERT INTO route_state (route_key, chat_id, thread_id, child_fork_count, notify_on_completion,"
                 " model_override, updated_at) VALUES ('g', -1, 2, 0, 1, 'claude-opus-5-5', 0)")
    conn.commit()
    store.close()
    store = TelegramStateStore(db)
    store.initialize()
    got = dict(sqlite3.connect(db).execute("SELECT route_key, model_request FROM route_state"))
    assert got == {"a": "claude-opus-5-5", "b": "opus[1m]", "c": None, "d": "terra", "e": None,
                   "f": "glm[1m]", "g": "opus"}
    # Once only: a version pinned after the migration stays pinned.
    conn = sqlite3.connect(db)
    conn.execute("UPDATE route_state SET model_request=NULL WHERE route_key='g'")
    conn.commit()
    store.close()
    store = TelegramStateStore(db)
    store.initialize()
    assert dict(sqlite3.connect(db).execute("SELECT route_key, model_request FROM route_state"))["g"] is None
