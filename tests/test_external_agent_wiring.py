"""Milestone 2 of the Dot relay (ops-826.5): Dot inside the OBS daemon.

An agent's SendInboxMessage to the attached ``dot`` projection is queued in the journal under the
agent's own bootstrap identity; the daemon's worker sends it through the (simulated) dot-web helper
and writes Dot's reply once into the asking agent's real inbox file, waking it only if it is warm.
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import pytest

from obs_agent.dot_provider import DotProvider
from obs_agent.external_agent_admin import main as admin
from obs_agent.external_agent_runtime import ExternalAgentRuntime
from obs_agent.external_agent_store import ExternalAgentStore
from obs_agent.external_agents import InboxDelivery, ProviderResult
from obs_agent.lineage import build_obs_bootstrap_xml
from obs_agent.telegram import TelegramBot, TelegramRoute
from obs_agent.tools import append_inbox_entry_once, create_obs_tools, inbox_has_delivery

FIXTURES = Path(__file__).parent / "fixtures"
TEAM = "team-a"
ASKER = "asker-agent"


@pytest.fixture
def journal(tmp_path, monkeypatch):
    path = tmp_path / "external-agents" / "journal.sqlite"
    monkeypatch.setenv("OBS_EXTERNAL_AGENTS_JOURNAL", str(path))
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    sim = tmp_path / "dot-sim"
    sim.mkdir()
    monkeypatch.setenv("DOT_SIM_DIR", str(sim))
    monkeypatch.setenv("DOT_SIM_PENDING", str(sim / "dot-pending.json"))
    # Never reach the real dot-web helper from a test: the daemon's providers drive the simulator.
    import obs_agent.external_agent_runtime as runtime_module
    monkeypatch.setattr(runtime_module, "default_providers", lambda journal: {"dot": DotProvider(
        FIXTURES / "dot_web_sim.py", journal.parent / "dot", python=sys.executable,
        pending_file=sim / "dot-pending.json", owner="obs-dot")})
    return path


def runtime_with_sim(journal: Path, deliveries: list) -> ExternalAgentRuntime:
    provider = DotProvider(FIXTURES / "dot_web_sim.py", journal.parent / "dot", python=sys.executable,
                           pending_file=Path(os.environ["DOT_SIM_PENDING"]), owner="obs-dot")

    async def deliver(delivery: InboxDelivery) -> ProviderResult:
        deliveries.append(delivery)
        return ProviderResult("persisted", {"inbox_persisted": True, "wake_state": "woken"})

    async def contains(delivery: InboxDelivery) -> bool:
        return any(d.delivery_id == delivery.delivery_id for d in deliveries)

    return ExternalAgentRuntime(ExternalAgentStore(journal), {"dot": provider}, deliver, contains, poll=0.0, tick=0.0)


def bootstrap(team: str = TEAM, agent: str = ASKER) -> str:
    return build_obs_bootstrap_xml(lineage=[team, agent], origin="agent_task_fresh", is_fork=False, session_id="s1",
                                   root_team_key=team, agent_name=agent)


def test_admin_attach_and_grant(journal, capsys):
    assert admin(["attach-dot", "--team", "external-agents", "--grant", "*"]) == 0
    store = ExternalAgentStore(journal)
    binding = store.route("external-agents", "dot")
    assert binding is not None and store.team_grant(binding, "any-team") is not None
    store.close()
    assert admin(["grant", "--team", "external-agents", "--sender-team", "*", "--revoke"]) == 0
    store = ExternalAgentStore(journal)
    assert store.team_grant(store.route("external-agents", "dot"), "any-team") is None
    store.close()


async def test_runtime_round_trip_and_directory(journal):
    admin(["attach-dot", "--team", "external-agents", "--grant", TEAM])
    deliveries: list[InboxDelivery] = []
    runtime = runtime_with_sim(journal, deliveries)
    binding = runtime.route("external-agents", "dot")
    queued = runtime.enqueue(binding, sender_team=TEAM, sender_agent=ASKER, content="Question\n\n  two")
    assert (queued["success"], queued["delivered"], queued["outcome"], queued["tier"]) == (True, False, "queued", "chat-only")
    refused = runtime.enqueue(binding, sender_team="other-team", sender_agent="x", content="hi")
    assert refused["success"] is False and "no grant" in refused["reason"]
    for _ in range(4):
        await runtime.step()
    assert len(deliveries) == 1
    reply = deliveries[0]
    assert (reply.to_team, reply.to_agent, reply.from_agent, reply.from_team) == (TEAM, ASKER, "dot", "external-agents")
    assert reply.message_id == queued["message_id"] and reply.correlation_id == queued["correlation_id"]
    assert reply.content.startswith("Dot answer to: Question") and "OBS-DOT-" not in reply.content
    assert [d["agent_name"] for d in runtime.directory(TEAM)] == ["dot"]
    assert runtime.directory("other-team") == []
    assert runtime.directory(TEAM)[0]["capabilities"]["fork"] == "unsupported"
    runtime.store.close()


async def test_busy_backs_off_and_keeps_the_job(journal):
    import fcntl
    admin(["attach-dot", "--team", "external-agents", "--grant", "*"])
    deliveries: list[InboxDelivery] = []
    runtime = runtime_with_sim(journal, deliveries)
    runtime.tick = 1.0
    now = [1000.0]
    runtime.clock = lambda: now[0]
    runtime.enqueue(runtime.route("external-agents", "dot"), sender_team=TEAM, sender_agent=ASKER, content="Q")
    with open(Path(os.environ["DOT_SIM_DIR"]) / "account.lock", "a+") as held:
        fcntl.flock(held, fcntl.LOCK_EX)
        assert [r["state"] for r in await runtime.step()] == ["busy"]
        assert await runtime.step() == []  # backing off: not due yet
        now[0] += 1.9
        assert await runtime.step() == []
        now[0] += 0.2
        assert [r["state"] for r in await runtime.step()] == ["busy"]  # second try after 2 s, then 4 s ...
    now[0] += 10
    assert [r["state"] for r in await runtime.step()] == ["accepted"]
    runtime.store.close()


async def test_a_crashed_delivery_is_written_once(journal):
    admin(["attach-dot", "--team", "external-agents", "--grant", "*"])
    written: list[str] = []
    runtime = runtime_with_sim(journal, [])

    async def crash_after_write(delivery):
        written.append(delivery.delivery_id)
        raise RuntimeError("daemon died after writing")

    async def contains(delivery):
        return delivery.delivery_id in written

    runtime.deliver, runtime.contains = crash_after_write, contains
    runtime.enqueue(runtime.route("external-agents", "dot"), sender_team=TEAM, sender_agent=ASKER, content="Q")
    results = [r["state"] for _ in range(3) for r in await runtime.step()]
    assert "delivery-unknown" in results
    store = runtime.store
    assert store.unknown_delivery_ids() == []  # reconciled as persisted from the inbox check
    assert written == [d for d in written if d.startswith("reply:")] and len(written) == 1
    store.close()


async def test_inbox_append_is_idempotent_and_shares_the_inbox_lock(journal):
    entry = {"from": "dot", "text": "hello", "read": False}
    assert await append_inbox_entry_once(TEAM, ASKER, entry, delivery_id="reply:m1") is True
    assert await append_inbox_entry_once(TEAM, ASKER, entry, delivery_id="reply:m1") is False
    assert await inbox_has_delivery(TEAM, ASKER, "reply:m1") is True
    inbox = Path(os.environ["HOME"]) / ".claude" / "teams" / TEAM / "inboxes" / f"{ASKER}.json"
    assert len(json.loads(inbox.read_text())) == 1


async def test_send_inbox_message_routes_to_dot_under_the_callers_identity(journal, config):
    admin(["attach-dot", "--team", "external-agents", "--grant", TEAM])
    bot = TelegramBot(config, enable_background_poller=False)
    bot._start_external_agents()
    assert bot._external_agents is not None
    bot._external_agents.stop = _noop_stop(bot._external_agents)
    state = bot._get_state(TelegramRoute(chat_id=-100123, thread_id=7))
    state.hook_state.pending_obs_bootstrap_xml = bootstrap()
    tools = {t.name: t.handler for t in create_obs_tools(config, lambda: None, hook_state=state.hook_state, return_tools=True)}
    result = await tools["SendInboxMessage"]({"team_name": "external-agents", "recipient": "dot",
                                              "content": "hello Dot", "sender": "someone-else"})
    meta = result["tool_use_result"]
    assert (meta["success"], meta["delivered"], meta["outcome"]) == (True, False, "queued")
    job = bot._external_agents.store.job(meta["message_id"])
    assert (job["sender_team"], job["sender_agent"]) == (TEAM, ASKER)  # the model's sender label is ignored
    # An agent of an ungranted team is refused, and nothing is queued.
    state.hook_state.pending_obs_bootstrap_xml = bootstrap(team="other-team", agent="x")
    refused = (await tools["SendInboxMessage"]({"team_name": "external-agents", "recipient": "dot", "content": "hi"}))
    assert refused["tool_use_result"]["success"] is False and refused.get("is_error")
    assert len(bot._external_agents.store.jobs()) == 1
    await bot.shutdown()


async def test_reply_reaches_the_real_inbox_without_waking_an_unknown_route(journal, config):
    admin(["attach-dot", "--team", "external-agents", "--grant", TEAM])
    bot = TelegramBot(config, enable_background_poller=False)
    delivery = InboxDelivery("reply:m1", "m1", "corr-m1", "external-agents", "dot", TEAM, ASKER, "the answer", 1.0)
    result = await bot._deliver_external_reply(delivery)
    assert result.state == "persisted" and result.payload["wake_state"] in {"failed", "unknown"}
    again = await bot._deliver_external_reply(delivery)
    assert again.payload["wake_state"] == "unknown"  # already there: not written twice
    inbox = Path(os.environ["HOME"]) / ".claude" / "teams" / TEAM / "inboxes" / f"{ASKER}.json"
    entries = json.loads(inbox.read_text())
    assert len(entries) == 1
    assert {k: entries[0][k] for k in ("from", "from_team", "text", "message_id", "correlation_id")} == {
        "from": "dot", "from_team": "external-agents", "text": "the answer", "message_id": "m1", "correlation_id": "corr-m1"}
    await bot.shutdown()


async def test_without_a_journal_nothing_changes(tmp_path, monkeypatch, config):
    monkeypatch.setenv("OBS_EXTERNAL_AGENTS_JOURNAL", str(tmp_path / "absent" / "journal.sqlite"))
    bot = TelegramBot(config, enable_background_poller=False)
    bot._start_external_agents()
    assert bot._external_agents is None
    state = bot._get_state(TelegramRoute(chat_id=-100123, thread_id=8))
    assert state.hook_state.external_agent_router.route("external-agents", "dot") is None
    assert not (tmp_path / "absent").exists()
    await bot.shutdown()


def _noop_stop(runtime):
    async def stop():
        if runtime._task is not None:
            runtime._task.cancel()
        runtime.store.close()
    return stop


async def test_a_cold_asker_is_not_woken_later_by_the_inbox_poller(journal, config):
    import time
    from unittest.mock import AsyncMock

    bot = TelegramBot(config, enable_background_poller=False)
    route = TelegramRoute(chat_id=-100123, thread_id=9)
    bot._get_state(route)
    bot._route_inbox_targets[(TEAM, ASKER)] = route

    def cold_validator(_route):
        async def validate(_payload):
            return {"deliverable": False, "cold": True, "reason": "idle past its cache lifetime"}
        return validate

    bot._make_inbox_recipient_validator = cold_validator
    bot._handle_inbox_message_notification = AsyncMock()
    delivery = InboxDelivery("reply:m9", "m9", "corr-m9", "external-agents", "dot", TEAM, ASKER, "the answer\n", time.time())
    result = await bot._deliver_external_reply(delivery)
    assert result.payload["wake_state"] == "cold"
    assert bot._cached_latest_unread_team_inbox_message(team_name=TEAM, agent_name=ASKER) is not None  # it is unread
    await bot._poll_team_worker_inbox_wakes()
    bot._handle_inbox_message_notification.assert_not_awaited()
    await bot.shutdown()


async def test_one_failing_job_does_not_stop_reply_delivery(journal):
    admin(["attach-dot", "--team", "external-agents", "--grant", "*"])
    deliveries: list[InboxDelivery] = []
    runtime = runtime_with_sim(journal, deliveries)
    runtime.enqueue(runtime.route("external-agents", "dot"), sender_team=TEAM, sender_agent=ASKER, content="Q")
    for _ in range(2):
        await runtime.step()
    assert len(deliveries) == 1
    deliveries.clear()
    # A reply is queued but the provider channel now raises on every step.
    store = runtime.store
    job = store.jobs()[0]["message_id"]
    store.db.execute("UPDATE deliveries SET state='queued' WHERE message_id=?", (job,))

    async def broken(*_a, **_k):
        raise RuntimeError("poisoned")
    runtime._advance = broken
    await runtime.step()
    assert len(deliveries) == 1
    store.close()


async def test_enqueue_while_busy_keeps_the_backoff(journal):
    admin(["attach-dot", "--team", "external-agents", "--grant", "*"])
    runtime = runtime_with_sim(journal, [])
    binding = runtime.route("external-agents", "dot")
    runtime.enqueue(binding, sender_team=TEAM, sender_agent=ASKER, content="first")
    pace = runtime._pace[binding.identity]
    pace.busy_streak, pace.due = 3, 500.0
    runtime.enqueue(binding, sender_team=TEAM, sender_agent=ASKER, content="second")
    assert pace.due == 500.0
    runtime.store.close()


def test_admin_never_creates_the_journal_except_attach(journal):
    with pytest.raises(SystemExit):
        admin(["status"])
    assert not journal.exists()


def test_only_the_production_daemon_uses_the_default_journal(monkeypatch):
    from obs_agent import external_agent_runtime as rt
    monkeypatch.delenv("OBS_EXTERNAL_AGENTS_JOURNAL", raising=False)
    monkeypatch.delenv("OBS_KILLSWITCH_SENTINEL", raising=False)
    assert rt.daemon_journal() is None
    monkeypatch.setenv("OBS_KILLSWITCH_SENTINEL", "/x")
    assert rt.daemon_journal() == rt.DEFAULT_JOURNAL


async def test_a_recording_marked_agent_reaches_dot_only_as_status(journal, config):
    """obs-76.3 + ops-826.5: Dot is hosted, so an R38-marked sender's words are gated before they are queued."""
    admin(["attach-dot", "--team", "external-agents", "--grant", TEAM])
    bot = TelegramBot(config, enable_background_poller=False)
    bot._start_external_agents()
    bot._external_agents.stop = _noop_stop(bot._external_agents)
    route = TelegramRoute(chat_id=-100123, thread_id=10)
    state = bot._get_state(route)
    state.hook_state.pending_obs_bootstrap_xml = bootstrap()
    bot._r38_mark(route, "status", reason="test")
    tools = {t.name: t.handler for t in create_obs_tools(config, lambda: None, hook_state=state.hook_state, return_tools=True)}
    result = await tools["SendInboxMessage"]({"team_name": "external-agents", "recipient": "dot",
                                              "content": "Done\nThe recording said SECRET-WORDS"})
    meta = result["tool_use_result"]
    assert meta["outcome"] == "queued"
    store = bot._external_agents.store
    content = store.db.execute("SELECT content FROM jobs WHERE message_id=?", (meta["message_id"],)).fetchone()[0]
    assert "SECRET-WORDS" not in content
    await bot.shutdown()
