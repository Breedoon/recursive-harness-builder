"""Bot paths keep a conversation's model version (review of ff006e8, reproductions F1-F5).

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


import json, sqlite3
from unittest.mock import AsyncMock, MagicMock, patch
import obs_agent
from obs_agent.telegram import TelegramBot, TelegramRoute

OLD = "claude-opus-5-5"
def mk(config): return TelegramBot(config, fragment_gap=0.01, enable_background_poller=False)

def transcript(tmp_path, sid, model=OLD, poison=False):
    d = tmp_path / ".claude" / "projects" / "-fixture"; d.mkdir(parents=True, exist_ok=True)
    def row(kind, uid, parent, content, **x):
        m = {"role": kind, "content": content}
        if kind == "assistant":
            m["model"] = x.pop("model", model); m["id"] = "msg_" + uid
            if "stop_reason" in x: m["stop_reason"] = x.pop("stop_reason")
        return json.dumps({"type": kind, "uuid": uid, "parentUuid": parent, "sessionId": sid, "message": m, **x})
    rows = [row("user", "u1", None, "start"),
            row("assistant", "a1", "u1", [{"type": "text", "text": "ok"}], stop_reason="end_turn")]
    if poison:
        rows += [row("user", "u2", "a1", "next"),
                 row("assistant", "e1", "u2", [{"type": "text", "text": "Request timed out"}], model="<synthetic>", isApiErrorMessage=True)]
    p = d / f"{sid}.jsonl"; p.write_text("\n".join(rows) + "\n"); return p

def running(bot, sid, thread=7, alias="opus", version=OLD):
    st = bot._get_state(TelegramRoute(chat_id=-10067890, thread_id=thread), topic_title="T")
    st.session_manager.model_override = alias
    st.session_manager.set_session_id(sid)
    st.session_manager.pin_session_model(sid, version)
    bot._bind_state_session(st)
    return st

async def test_run_start_recovery_keeps_model(config, tmp_path, monkeypatch):
    monkeypatch.setattr("pathlib.Path.home", lambda: tmp_path)
    transcript(tmp_path, "s-old", poison=True)
    bot = mk(config); st = running(bot, "s-old")
    assert st.session_manager.effective_model == OLD
    assert await bot._recover_route_session_if_needed(state=st, source="test")
    assert st.session_manager.create_options().model.startswith(OLD)

async def test_reply_back_to_old_session_keeps_model(config, tmp_path, monkeypatch):
    monkeypatch.setattr("pathlib.Path.home", lambda: tmp_path)
    transcript(tmp_path, "s-old")
    bot = mk(config); st = running(bot, "s-new", version="claude-opus-5-6")
    await bot._activate_route_session(st, "s-old")
    assert st.session_manager.effective_model == OLD

async def test_restart_keeps_default_route_model(config):
    # A default route (no override) whose session began before the default alias moved.
    from obs_agent.config import resolve_model
    assert resolve_model(config.default_model) == config.model == "gpt-6.1-terra"
    bot = mk(config); st = running(bot, "s-d", alias=None, version="gpt-5.6-terra")
    assert st.session_manager.effective_model == "gpt-5.6-terra"
    bot._persist_state_for_route(st.route); await bot.shutdown()
    b2 = mk(config)
    b2._restore_state_from_store() if b2._get_state(st.route, create=False) is None else None
    assert b2._get_state(st.route, create=False).session_manager.effective_model == "gpt-5.6-terra"

async def test_restart_keeps_alias_route_model(config):
    bot = mk(config); st = running(bot, "s-d")
    bot._persist_state_for_route(st.route); await bot.shutdown()
    b2 = mk(config)
    b2._restore_state_from_store() if b2._get_state(st.route, create=False) is None else None
    assert b2._get_state(st.route, create=False).session_manager.effective_model == OLD

async def fork(config, tmp_path, *, alias, version, model=None, source=None):
    bot = mk(config); transcript(tmp_path, "parent-sid", model=version)
    st = running(bot, "parent-sid", alias=alias, version=version)
    st.last_bot = MagicMock()
    st.last_bot.create_forum_topic = AsyncMock(return_value=MagicMock(message_thread_id=444))
    st.last_bot.send_message = AsyncMock(side_effect=[MagicMock(message_id=i) for i in range(930, 960)])
    bot._prime_obs_bootstrap(st, lineage=("Root",), origin="user_thread", is_fork=False, session_id="parent-sid")
    bot._set_session_head(session_id="parent-sid", jsonl_uuid="a1")
    args = {"prompt": "x", "display_name": "Kid", "fork": True, "task_tool_name": "AgentTask", "allow_cold_wake": True}
    if model: args["model"] = model
    if source: args["session_source"] = str(source)
    with patch.object(bot, "_execute_fork_task", new_callable=AsyncMock):
        await bot._launch_fork_task(route=st.route, args=args)
    kid = bot._get_state(TelegramRoute(chat_id=-10067890, thread_id=444), create=False).session_manager
    return kid

async def test_fork_plain(config, tmp_path, monkeypatch):
    monkeypatch.setattr("pathlib.Path.home", lambda: tmp_path)
    kid = await fork(config, tmp_path, alias="opus", version=OLD)
    assert (kid.effective_model, kid.requested_model) == (OLD, "opus")

async def test_fork_with_same_alias_named(config, tmp_path, monkeypatch):
    monkeypatch.setattr("pathlib.Path.home", lambda: tmp_path)
    kid = await fork(config, tmp_path, alias="opus", version=OLD, model="opus")
    assert (kid.effective_model, kid.requested_model) == (OLD, "opus")

async def test_fork_explicit_pin_stays_pinned(config, tmp_path, monkeypatch):
    monkeypatch.setattr("pathlib.Path.home", lambda: tmp_path)
    kid = await fork(config, tmp_path, alias="opus", version="claude-opus-5-6", model="claude-opus-5-5")
    assert kid.requested_model == "claude-opus-5-5"

async def test_session_source_other_tier_follows_alias_later(config, tmp_path, monkeypatch):
    monkeypatch.setattr("pathlib.Path.home", lambda: tmp_path)
    src = transcript(tmp_path, "src-sid", model=OLD)
    kid = await fork(config, tmp_path, alias="sonnet", version="claude-sonnet-5-6", source=src)
    assert kid.effective_model == OLD
    kid.reset()
    assert kid.effective_model == "claude-opus-5-6"

async def test_rollback_then_forward_uses_model_chosen_under_old_code(config):
    # Under the base release the route was cleared and /model glm chosen: base writes model_override only.
    glm = "local-sparks-glm-5.3-flash-uncensored"
    bot = mk(config); st = running(bot, "s-1", version="claude-opus-5-6")
    bot._persist_state_for_route(st.route)
    bot._state_store._require_conn().execute("UPDATE route_state SET model_override=?, session_id='s-2'", (glm,))
    await bot.shutdown()
    b2 = mk(config)
    b2._restore_state_from_store() if b2._get_state(st.route, create=False) is None else None
    assert b2._get_state(st.route, create=False).session_manager.effective_model == glm
