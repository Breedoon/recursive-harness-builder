"""obs-76.3: words of a route that reads Daniel's recordings reach hosted models only as a status shape.

Synthetic sentinel strings only; nothing here reads a recording, transcript or PI note.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import stat
from pathlib import Path

import pytest

from obs_agent import r38_gate as r38
from obs_agent.hooks import HookState
from obs_agent.telegram import TelegramBot, TelegramRoute, _ForkTaskRecord

SENTINEL = "ZQX-SENTINEL-7731 the blue heron spoke at the quarry"
LOCAL = "local-sparks-glm-5.3-flash-uncensored"
HOSTED = "claude-opus-4-6"
PARENT = TelegramRoute(chat_id=-100777, thread_id=10)
CHILD = TelegramRoute(chat_id=-100777, thread_id=11)


# ------------------------------------------------------------------ pure gate


@pytest.mark.parametrize("text,mode,expect", [
    ("Done", "status", "Done"),
    ("  done. ", "status", "Done"),
    ("Blocked", "quotes", "Blocked"),
    ("pass", "status", "PASS"),
    ("FAIL.", "status", "FAIL"),
    ("", "status", ""),
    ('Done\n"please book the dentist"', "quotes", 'Done\nDaniel to agents: "please book the dentist"'),
    ('Done\nDaniel to agents: \u201cmove it to Friday\u201d', "quotes", 'Done\nDaniel to agents: "move it to Friday"'),
])
def test_gate_passes_fixed_shape(text, mode, expect):
    result = r38.gate_text(text, mode)
    assert result.passed and result.text == expect


@pytest.mark.parametrize("text,mode", [
    (f"Done. {SENTINEL}", "status"),
    (f"Done\n{SENTINEL}", "status"),
    (f'Done\n"{SENTINEL}"', "status"),  # quotes only when the launcher asked for them
    (f"Done\n{SENTINEL}", "quotes"),
    (f'Done\n"ok" said {SENTINEL}', "quotes"),
    (f'Done\n"a" "b {SENTINEL}"', "quotes"),
    (f"Status: Done — {SENTINEL}", "quotes"),
    (SENTINEL, "status"),
    (f"FAIL: {SENTINEL}", "status"),
    ("Done\n" + "\n".join(f'"q{i}"' for i in range(r38.MAX_QUOTE_LINES + 1)), "quotes"),
])
def test_gate_holds_everything_else(text, mode):
    result = r38.gate_text(text, mode)
    assert not result.passed and result.text == ""


def test_parse_mode_and_stricter():
    assert r38.parse_mode(None) is None and r38.parse_mode("") is None
    assert r38.parse_mode("STATUS") == "status" and r38.parse_mode("true") == "status"
    assert r38.parse_mode("quotes") == "quotes"
    with pytest.raises(ValueError):
        r38.parse_mode("loose")
    assert r38.stricter("quotes", "status") == "status"
    assert r38.stricter(None, "quotes") == "quotes"


def test_store_hold_is_private_and_logs_no_text(tmp_path, caplog):
    store = r38.R38Store(tmp_path)
    with caplog.at_level(logging.DEBUG):
        out = store.filter_outbound(f"Done\n{SENTINEL}", "status", surface="inbox", sender="s", recipient="r")
        again = store.filter_outbound(f"Done\n{SENTINEL}", "status", surface="inbox", sender="s", recipient="r")
    assert SENTINEL not in out and out.startswith("Done. (R38 gate")
    assert again == out  # one hold per distinct text and recipient
    files = list((tmp_path / "r38-held").iterdir())
    assert len(files) == 1
    assert stat.S_IMODE(files[0].stat().st_mode) == 0o600
    assert stat.S_IMODE((tmp_path / "r38-held").stat().st_mode) == 0o700
    assert SENTINEL in json.loads(files[0].read_text())["text"]
    assert SENTINEL not in caplog.text and "SENTINEL" not in caplog.text


def test_store_marks_persist_tighten_and_degrade(tmp_path):
    store = r38.R38Store(tmp_path)
    assert store.mark("1:2", "quotes", reason="t") == "quotes"
    assert store.mark("1:2", "status", reason="t") == "status"
    assert store.mark("1:2", "quotes", reason="t") == "status"  # never loosens
    assert r38.R38Store(tmp_path).mode("1:2") == "status"
    # Another process (the CLI) changes the file: the running store sees it.
    other = r38.R38Store(tmp_path)
    other.mark("3:4", "quotes", reason="cli")
    assert store.mode("3:4") == "quotes"
    (tmp_path / "r38-marks.json").write_text("{not json")
    broken = r38.R38Store(tmp_path)
    assert broken.degraded
    broken.mark("5:6", "status", reason="t")
    assert (tmp_path / "r38-marks.json").read_text() == "{not json"  # never overwritten
    with pytest.raises(RuntimeError):
        broken.clear("5:6")


# ------------------------------------------------------------------ bot surfaces


def _bot(config) -> TelegramBot:
    return TelegramBot(config, fragment_gap=0.05, enable_background_poller=False)


def _setup(config, *, parent_model: str, child_model: str = LOCAL, mark: str | None = "status"):
    bot = _bot(config)
    parent = bot._get_state(PARENT, topic_title="Parent")
    parent.session_manager.model_override = parent_model
    child = bot._get_state(CHILD, topic_title=f"title {SENTINEL}")
    child.session_manager.model_override = child_model
    record = _ForkTaskRecord(
        task_id="t-r38",
        parent_route=PARENT,
        parent_session_id_at_launch="sid-p",
        parent_source_uuid="uuid-p",
        child_route=CHILD,
        child_session_id="sid-c",
        prompt="find it",
        description=None,
        status="completed",
        is_fork=False,
        launch_tool_name="AgentTask",
        team_name="2026-12-10-00-00-team",
        agent_name="abcdef0123-reader",
        result_text=f"Done. Found it: {SENTINEL}",
    )
    bot._fork_tasks_by_id[record.task_id] = record
    if mark:
        bot._r38_mark(CHILD, mark, reason="test")
    return bot, record


def test_completion_to_hosted_parent_is_status_only(config):
    bot, record = _setup(config, parent_model=HOSTED)
    xml = bot._build_fork_task_callback_payload(record)
    assert "SENTINEL" not in xml and "heron" not in xml
    assert "Status withheld. (R38 gate" in xml  # first line is not a bare status word
    assert "Full transcript available" not in xml
    record.status, record.error, record.result_text = "failed", f"Boom {SENTINEL}", None
    xml = bot._build_fork_task_callback_payload(record)
    assert "SENTINEL" not in xml and "Status withheld" in xml


def test_completion_passes_clean_status_and_controls(config):
    bot, record = _setup(config, parent_model=HOSTED)
    record.result_text = "Done"
    assert "<result>\nDone\n" in bot._build_fork_task_callback_payload(record)
    # Unmarked control: ordinary result.
    bot2, record2 = _setup(config, parent_model=HOSTED, mark=None)
    bot2._r38_store().clear(bot2._r38_store().route_key(CHILD.chat_id, CHILD.thread_id))
    assert SENTINEL in bot2._build_fork_task_callback_payload(record2)


def test_completion_to_local_parent_is_full_and_marks_it(config):
    bot, record = _setup(config, parent_model=LOCAL)
    assert SENTINEL in bot._build_fork_task_callback_payload(record)
    assert bot._r38_mode(PARENT) == "status"


async def _output(bot, monkeypatch):
    monkeypatch.setattr(bot, "_caller_team_name", lambda route: "2026-12-10-00-00-team")
    return await bot._fork_task_output(route=PARENT, args={"task_id": "t-r38", "block": False, "timeout": 0})


@pytest.mark.asyncio
async def test_agent_task_output_hosted_caller(config, monkeypatch):
    bot, record = _setup(config, parent_model=HOSTED)
    out = await _output(bot, monkeypatch)
    dumped = json.dumps(out)
    assert "SENTINEL" not in dumped and "Status withheld. (R38 gate" in dumped
    assert "output_file" not in out["tool_use_result"]["task"]
    # While running: no snapshot at all, even if the child's transcript has text.
    monkeypatch.setattr(bot, "_record_output_snapshot", lambda rec: f"snapshot {SENTINEL}")
    record.result_text = None
    running = asyncio.create_task(asyncio.sleep(30))
    bot._fork_task_tasks["t-r38"] = running
    try:
        out = await _output(bot, monkeypatch)
    finally:
        running.cancel()
    assert out["tool_use_result"]["retrieval_status"] == "not_ready"
    assert "SENTINEL" not in json.dumps(out)


@pytest.mark.asyncio
async def test_agent_task_output_local_caller(config, monkeypatch):
    bot, record = _setup(config, parent_model=LOCAL)
    out = await _output(bot, monkeypatch)
    assert SENTINEL in json.dumps(out)
    assert bot._r38_mode(PARENT) == "status"


def test_launch_mode_refuses_hosted_and_strips_marker(config):
    bot, _ = _setup(config, parent_model=HOSTED, mark=None)
    parent = bot._get_state(PARENT, create=False)
    mode, env = bot._r38_launch_mode(parent_state=parent, child_model=LOCAL,
                                     env_override={r38.ENV_MARKER: "quotes", "X": "1"}, source_session_id=None)
    assert mode == "quotes" and env == {"X": "1"}
    with pytest.raises(RuntimeError, match="R38"):
        bot._r38_launch_mode(parent_state=parent, child_model=HOSTED,
                             env_override={r38.ENV_MARKER: "status"}, source_session_id=None)
    assert bot._r38_launch_mode(parent_state=parent, child_model=HOSTED,
                                env_override=None, source_session_id=None) == (None, None)
    # A marked launcher passes its mark on and cannot launch hosted.
    child = bot._get_state(CHILD, create=False)
    bot._r38_mark(CHILD, "status", reason="t")
    assert bot._r38_launch_mode(parent_state=child, child_model=LOCAL, env_override=None,
                                source_session_id=None)[0] == "status"
    with pytest.raises(RuntimeError, match="R38"):
        bot._r38_launch_mode(parent_state=child, child_model=HOSTED, env_override=None, source_session_id=None)


@pytest.mark.asyncio
async def test_send_inbox_message_gate(config, tmp_path, monkeypatch):
    from obs_agent.tools import create_obs_tools

    monkeypatch.setenv("HOME", str(tmp_path))
    bot, record = _setup(config, parent_model=HOSTED)
    team = record.team_name
    hosted_name, local_name = "abcdef0123-hosted-boss", "abcdef0123-local-peer"
    peer_route = TelegramRoute(chat_id=-100777, thread_id=12)
    peer = bot._get_state(peer_route, topic_title="peer")
    peer.session_manager.model_override = LOCAL
    targets = {hosted_name: bot._get_state(PARENT, create=False), local_name: peer}
    monkeypatch.setattr(bot, "_control_agent_state", lambda t, a: targets.get(a) if t == team else None)

    hook_state = HookState()

    async def _validate(_payload):
        return {"deliverable": True}

    hook_state.inbox_recipient_validator = _validate
    hook_state.inbox_content_gate = bot._make_inbox_content_gate(CHILD)
    tools = {t.name: t.handler for t in create_obs_tools(config, lambda: "sid-c", hook_state=hook_state,
                                                           return_tools=True)}

    async def send(recipient, content, summary):
        return await tools["SendInboxMessage"]({"team_name": team, "recipient": recipient, "content": content,
                                                "summary": summary, "sender": "abcdef0123-reader"})

    inbox_dir = tmp_path / ".claude" / "teams" / team / "inboxes"
    await send(hosted_name, f"Done\nOther recordings were {SENTINEL}", f"summary {SENTINEL}")
    hosted_inbox = (inbox_dir / f"{hosted_name}.json").read_text()
    assert "SENTINEL" not in hosted_inbox and "R38 gate" in hosted_inbox
    assert json.loads(hosted_inbox)[-1]["summary"] == "Done"
    await send(hosted_name, "Done", "status")
    assert json.loads((inbox_dir / f"{hosted_name}.json").read_text())[-1]["text"] == "Done"
    # Unknown recipient counts as hosted.
    await send("abcdef0123-nobody", SENTINEL, "x")
    assert "SENTINEL" not in (inbox_dir / "abcdef0123-nobody.json").read_text()
    # Local recipient gets the words and is marked.
    await send(local_name, f"Found {SENTINEL}", "x")
    assert SENTINEL in (inbox_dir / f"{local_name}.json").read_text()
    assert bot._r38_mode(peer_route) == "status"
    # Unmarked sender: unchanged.
    hook_state.inbox_content_gate = bot._make_inbox_content_gate(TelegramRoute(chat_id=-100777, thread_id=99))
    await send(hosted_name, f"plain {SENTINEL}", "plain")
    assert SENTINEL in json.loads((inbox_dir / f"{hosted_name}.json").read_text())[-1]["text"]


# ------------------------------------------------------------------ review fixes (B1-B5)


def test_b1_fork_of_an_old_marked_session_is_marked(config):
    bot, _ = _setup(config, parent_model=HOSTED)
    child = bot._get_state(CHILD, create=False)
    child.session_manager.set_session_id("sid-old")
    bot._r38_note_session(child)
    child.session_manager.set_session_id("sid-new")
    bot._route_by_session_id.pop("sid-old", None)
    parent = bot._get_state(PARENT, create=False)
    mode, _ = bot._r38_launch_mode(parent_state=parent, child_model=LOCAL, env_override=None,
                                   source_session_id="sid-old")
    assert mode == "status"
    # And it survives a restart of the store.
    assert r38.R38Store(bot._state_dir()).mode("session:sid-old") == "status"


@pytest.mark.asyncio
async def test_b2_control_ops_from_a_marked_agent(config, tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    bot, record = _setup(config, parent_model=HOSTED)
    child = bot._get_state(CHILD, create=False)
    hosted_name = "abcdef0123-hosted-boss"
    targets = {record.agent_name: child, hosted_name: bot._get_state(PARENT, create=False)}
    monkeypatch.setattr(bot, "_control_agent_state", lambda t, a: targets.get(a) if t == record.team_name else None)

    async def _notified(**_k):
        return None

    monkeypatch.setattr(bot, "_recipient_delivery_status", lambda **k: {"deliverable": True})
    monkeypatch.setattr(bot, "_recipient_cache_readiness", lambda **k: None)
    monkeypatch.setattr(bot, "_handle_inbox_message_notification", _notified)
    ident = {"_caller_team": record.team_name, "_caller_agent": record.agent_name}
    out = await bot._control_dispatch("message", "script", {
        "team_name": record.team_name, "recipient": hosted_name, "content": f"Done\n{SENTINEL}", **ident})
    inbox = tmp_path / ".claude" / "teams" / record.team_name / "inboxes" / f"{hosted_name}.json"
    assert "SENTINEL" not in inbox.read_text() and "R38 gate" in inbox.read_text(), out
    for op in ("launch", "new_tree"):
        refused = await bot._control_dispatch(op, "script", {"prompt": "x", **ident})
        assert refused["ok"] is False and "R38" in refused["error"]
    refused = await bot._control_new_tree(caller="script", args={
        "title": "t", "prompt": "x", "env": json.dumps({r38.ENV_MARKER: "status"})})
    assert refused["ok"] is False and "R38" in refused["error"]


def test_b3_hosted_agent_cannot_read_a_marked_inbox(config, monkeypatch):
    bot, record = _setup(config, parent_model=HOSTED)
    child = bot._get_state(CHILD, create=False)
    monkeypatch.setattr(bot, "_control_agent_state", lambda t, a: child if a == record.agent_name else None)
    hosted_gate = bot._make_inbox_read_gate(PARENT)
    assert "R38" in hosted_gate({"team_name": record.team_name, "agent": record.agent_name})
    assert hosted_gate({"team_name": record.team_name, "agent": "abcdef0123-other"}) is None
    bot._get_state(PARENT, create=False).session_manager.model_override = LOCAL
    assert bot._make_inbox_read_gate(PARENT)({"team_name": record.team_name, "agent": record.agent_name}) is None


def test_b4_marked_sender_label_is_its_own_identity(config, monkeypatch):
    bot, record = _setup(config, parent_model=HOSTED)
    monkeypatch.setattr(bot, "_state_inbox_projection", lambda state, **k: (record.team_name, record.agent_name))
    gate = bot._make_inbox_content_gate(CHILD)
    out = gate({"team_name": record.team_name, "recipient": "abcdef0123-x", "sender": f"label {SENTINEL}",
                "content": "Done", "summary": "s"})
    assert out["sender"] == record.agent_name and out["content"] == "Done"


@pytest.mark.asyncio
async def test_b5_resume_marker(config):
    bot, record = _setup(config, parent_model=HOSTED, mark=None)
    running = asyncio.create_task(asyncio.sleep(30))
    bot._fork_task_tasks[record.task_id] = running  # returns "already running" after the R38 step
    try:
        args = {"prompt": "again", "env": {r38.ENV_MARKER: "status"}}
        await bot._resume_fork_task(route=PARENT, state=bot._get_state(PARENT, create=False),
                                    args=args, task_id=record.task_id)
        assert bot._r38_mode(CHILD) == "status"
        bot._get_state(CHILD, create=False).session_manager.model_override = HOSTED
        bot._r38_store().clear(bot._r38_store().route_key(CHILD.chat_id, CHILD.thread_id))
        out = await bot._resume_fork_task(route=PARENT, state=bot._get_state(PARENT, create=False),
                                          args=args, task_id=record.task_id)
        assert out.get("is_error") and "R38" in out["content"][0]["text"]
        assert bot._r38_mode(CHILD) is None
    finally:
        running.cancel()


# ------------------------------------------------------------------ verifier fixes (V2 B1, B3)


def test_v2_log_text_withholds_marked_routes(config):
    bot, _ = _setup(config, parent_model=HOSTED)
    assert SENTINEL not in bot._r38_log_text(CHILD, f"x {SENTINEL}", 160)
    assert bot._r38_log_text(CHILD, "abc", 2).startswith("<r38: 3 chars")
    assert bot._r38_log_text(PARENT, "abcdef", 3) == "abc"  # hosted, unmarked
    bot._r38_store().clear(bot._r38_store().route_key(CHILD.chat_id, CHILD.thread_id))
    assert bot._r38_mode(CHILD) is None
    assert SENTINEL not in bot._r38_log_text(CHILD, SENTINEL, 160)  # local, unmarked: also withheld


def test_v2_read_gate_uses_task_record_when_state_not_loaded(config, monkeypatch):
    bot, record = _setup(config, parent_model=HOSTED)
    monkeypatch.setattr(bot, "_control_agent_state", lambda t, a: None)
    monkeypatch.setattr(bot, "_resolve_team_worker_record",
                        lambda team_name, agent_name: record if agent_name == record.agent_name else None)
    gate = bot._make_inbox_read_gate(PARENT)
    assert "R38" in gate({"team_name": record.team_name, "agent": record.agent_name})
    assert gate({"team_name": record.team_name, "agent": "abcdef0123-other"}) is None
