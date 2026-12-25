"""Bot paths keep a conversation's model version (re-check of 1e71aa6, reproductions R1-R4).

Written by the fresh reviewer ea867bbe92-obs-alias-tg-links-release-review-opus; each test
asserts the required behaviour: a running conversation never changes version mid-session
(recovery, reply to an older session, restart, forks), a full id stays pinned, a rollback
and roll-forward follow the model chosen meanwhile.
"""
import pytest

from obs_agent import session as _session_mod


@pytest.fixture(autouse=True)
def _fresh_session_models():
    saved = dict(_session_mod._SESSION_MODELS), set(_session_mod._NO_TRANSCRIPT_MODEL), _session_mod._SESSION_MODEL_SAVER
    _session_mod._SESSION_MODELS.clear(); _session_mod._NO_TRANSCRIPT_MODEL.clear()
    yield
    _session_mod._SESSION_MODELS.clear(); _session_mod._SESSION_MODELS.update(saved[0])
    _session_mod._NO_TRANSCRIPT_MODEL.clear(); _session_mod._NO_TRANSCRIPT_MODEL.update(saved[1])
    _session_mod._SESSION_MODEL_SAVER = saved[2]


import json, os, importlib.util
from unittest.mock import AsyncMock, MagicMock, patch
_s = importlib.util.spec_from_file_location("bp", str(__import__("pathlib").Path(__file__).parent / "test_model_alias_bot_paths.py"))
bp = importlib.util.module_from_spec(_s); _s.loader.exec_module(bp)
_fresh_session_models = bp._fresh_session_models
OLD, NEW = "claude-opus-5-5", "claude-opus-5-6"
mk, running, transcript, fork = bp.mk, bp.running, bp.transcript, bp.fork

def home(monkeypatch, tmp_path): monkeypatch.setattr("pathlib.Path.home", lambda: tmp_path)

async def test_named_alias_fork_keeps_parent_budget(config, tmp_path, monkeypatch):
    home(monkeypatch, tmp_path)
    kid = await fork(config, tmp_path, alias="opus[1m]", version=OLD, model="opus")
    assert kid.effective_model == OLD + "[1m]"

async def test_plain_fork_keeps_parent_budget(config, tmp_path, monkeypatch):
    home(monkeypatch, tmp_path)
    kid = await fork(config, tmp_path, alias="opus[1m]", version=OLD)
    assert kid.effective_model == OLD + "[1m]"

async def test_named_full_id_fork_keeps_parent_budget(config, tmp_path, monkeypatch):
    home(monkeypatch, tmp_path)
    kid = await fork(config, tmp_path, alias="opus[1m]", version=OLD, model=OLD)
    assert kid.effective_model == OLD + "[1m]"

async def test_recovery_with_large_tail_keeps_model(config, tmp_path, monkeypatch):
    # The failed turn carried a 3 MB image/tool result; jsonl_model reads only the last 2 MB.
    home(monkeypatch, tmp_path)
    p = transcript(tmp_path, "s-old", poison=True)
    rows = [json.loads(x) for x in p.read_text().splitlines()]
    rows[2]["message"]["content"] = "x" * 3_000_000
    p.write_text("\n".join(json.dumps(r) for r in rows) + "\n")
    bot = mk(config); st = running(bot, "s-old")
    assert await bot._recover_route_session_if_needed(state=st, source="test")
    assert st.session_manager.effective_model == OLD

async def test_fork_command_from_older_session(config, tmp_path, monkeypatch):
    # What /fork does when it replies to a message of an earlier 5-5 session on a route now on 5-6.
    home(monkeypatch, tmp_path); transcript(tmp_path, "s-old")
    bot = mk(config); st = running(bot, "s-new", version=NEW)
    st.last_bot = MagicMock()
    st.last_bot.create_forum_topic = AsyncMock(return_value=MagicMock(message_thread_id=444))
    st.last_bot.send_message = AsyncMock(side_effect=[MagicMock(message_id=i) for i in range(930, 960)])
    out = await bot._create_child_fork_topic(parent_state=st, bot=st.last_bot, source_session_id="s-old", source_uuid="a1",
        source_route=st.route, source_message_id=None, topic_name="k", child_service_html="fork created",
        notify_on_completion=True, lineage_name="k", lineage_origin="user_fork")
    assert out["child_state"].session_manager.effective_model == OLD

async def _restart_after_remap(config, alias, old_id, new_id):
    from obs_agent import config as c
    with patch.dict(c.MODEL_RESOLUTION, {alias: old_id}):
        bot = mk(config); st = running(bot, "s-1", alias=alias, version=old_id)
        bot._persist_state_for_route(st.route); await bot.shutdown()
    with patch.dict(c.MODEL_RESOLUTION, {alias: new_id}):
        b2 = mk(config)
        if b2._get_state(st.route, create=False) is None: b2._restore_state_from_store()
        m = b2._get_state(st.route, create=False).session_manager
        m.reset()
        return m.requested_model, m.effective_model

async def test_glm_routes_follow_a_new_glm(config):
    new = "local-sparks-glm-5.4-flash"
    assert await _restart_after_remap(config, "glm", "local-sparks-glm-5.3-flash-uncensored", new) == ("glm", new)

async def test_gemini_routes_follow_a_new_gemini(config):
    assert await _restart_after_remap(config, "gemini", "gemini-4-hydrogen", "gemini-5-helium") == ("gemini", "gemini-5-helium")

async def test_opus_routes_follow_a_new_opus(config):
    assert await _restart_after_remap(config, "opus", NEW, "claude-opus-5-7") == ("opus", "claude-opus-5-7")

async def test_running_hydrogen_session_keeps_hydrogen_when_gemini_is_helium(config):
    old = "gemini-4-hydrogen"
    from obs_agent import config as c
    with patch.dict(c.MODEL_RESOLUTION, {"gemini": old}):
        bot = mk(config); st = running(bot, "s-1", alias="gemini", version=old)
        bot._persist_state_for_route(st.route); await bot.shutdown()
    b2 = mk(config)
    if b2._get_state(st.route, create=False) is None: b2._restore_state_from_store()
    m = b2._get_state(st.route, create=False).session_manager
    assert m.effective_model == old
    m.reset(); assert m.effective_model == "gemini-helium"
