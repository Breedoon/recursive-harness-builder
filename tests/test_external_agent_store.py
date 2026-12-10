import dataclasses
import multiprocessing
import os
from pathlib import Path

import pytest

from obs_agent.external_agents import AgentBinding, AgentMessage, ProviderIdentity
from obs_agent.external_agent_store import (
    ChannelBusy,
    ExternalAgentStore,
    IdempotencyConflict,
    IdentityConflict,
    StateConflict,
)


def message(message_id="m1", content="hello", correlation_id="c1", **kwargs):
    return AgentMessage(message_id, correlation_id, "sender-team", "sender-agent", content, **kwargs)


@pytest.fixture
def store(tmp_path):
    obj = ExternalAgentStore(tmp_path / "private" / "journal.sqlite")
    yield obj
    obj.close()


@pytest.fixture
def dot(store):
    store.register_provider("dot", singleton=True)
    identity = ProviderIdentity("dot", "singleton")
    store.attach(AgentBinding(identity, "dot-team", "dot-agent"))
    store.set_team_grant(store.binding(identity), "sender-team", active=True)
    return identity


def test_singleton_detach_reattach_preserves_identity_and_jobs(store, dot):
    store.enqueue(dot, message(), idempotency_key="request-1")
    with pytest.raises(IdentityConflict):
        store.attach(AgentBinding(ProviderIdentity("dot", "another"), "t", "a"))
    # A second team projection points at the same physical Dot; it is not a new identity.
    store.attach(AgentBinding(dot, "new-team", "new-agent"))
    assert {(b.team, b.agent) for b in store.attached_bindings()} == {("dot-team", "dot-agent"), ("new-team", "new-agent")}
    with pytest.raises(IdentityConflict):
        store.detach(dot)  # ambiguous: two projections are attached
    store.detach(dot, team="dot-team", agent="dot-agent")
    assert store.binding(dot).team == "new-team"
    with store.channel(dot) as lease, pytest.raises(IdentityConflict):
        store.begin_send(lease, "m1")
    store.attach(AgentBinding(dot, "dot-team", "dot-agent"))
    # Reattaching bumps the route generation, so the old job needs reconciliation rather than a silent send.
    with store.channel(dot) as lease, pytest.raises(IdentityConflict):
        store.begin_send(lease, "m1")
    assert store.job("m1")["state"] == "queued"


def test_non_singleton_provider_binds_distinct_sessions(store):
    store.register_provider("ag", singleton=False)
    first = AgentBinding(ProviderIdentity("ag", "one"), "t", "one", "s1", "requested-model")
    second = AgentBinding(ProviderIdentity("ag", "two"), "t", "two", "s2")
    store.attach(first)
    store.attach(second)
    with pytest.raises(IdentityConflict):
        store.attach(AgentBinding(ProviderIdentity("ag", "three"), "t", "three", "s1"))
    with pytest.raises(IdentityConflict):
        store.attach(AgentBinding(first.identity, "t", "one", "s2"))
    with pytest.raises(IdentityConflict):
        store.attach(AgentBinding(first.identity, "t", "one", "s1", "other-model"))
    assert store.binding(first.identity) == dataclasses.replace(first, route_generation=1)
    assert store.binding(second.identity) == dataclasses.replace(second, route_generation=1)


def test_idempotency_key_is_sender_scoped_and_content_bound(store, dot):
    assert store.enqueue(dot, message(), idempotency_key="key") == ("m1", True)
    assert store.enqueue(dot, message("m2"), idempotency_key="key") == ("m1", False)
    with pytest.raises(IdempotencyConflict):
        store.enqueue(dot, message("m3", content="different"), idempotency_key="key")
    assert store.enqueue(dot, message("m4")) == ("m4", True)
    assert store.enqueue(dot, message("m5")) == ("m5", True)


def test_queue_prevents_second_send_until_first_completes(store, dot):
    store.enqueue(dot, message("m1"))
    store.enqueue(dot, message("m2", correlation_id="c2"))
    with store.channel(dot) as lease:
        store.begin_send(lease, "m1")
        store.transition(lease, "m1", expected="sending", target="accepted")
        with pytest.raises(ChannelBusy):
            store.begin_send(lease, "m2")
        store.transition(lease, "m1", expected="accepted", target="completed", result='{"text":"answer"}')
        store.begin_send(lease, "m2")


def test_continuation_keeps_original_turn_and_blocks_other_jobs(store, dot):
    store.enqueue(dot, message("m1"))
    with store.channel(dot) as lease:
        store.begin_send(lease, "m1")
        store.transition(lease, "m1", expected="sending", target="accepted")
        store.transition(lease, "m1", expected="accepted", target="awaiting-input")
        store.enqueue(dot, message("other", correlation_id="c2"))
        store.set_team_grant(store.binding(dot), "other-team", active=True)
        with pytest.raises(StateConflict):
            store.enqueue(dot, AgentMessage("bad", "c1", "other-team", "other-agent", "reply", "m1"))
        store.enqueue(dot, message("follow", content="reply", continuation_of="m1"))
        with pytest.raises(ChannelBusy):
            store.begin_send(lease, "other")
        store.begin_send(lease, "follow")
        store.accept_continuation(lease, "follow")
        assert store.job("follow")["state"] == "completed"
        assert store.job("m1")["state"] == "accepted"
        with pytest.raises(ChannelBusy):
            store.begin_send(lease, "other")
        store.transition(lease, "m1", expected="accepted", target="completed", result='{"text":"answer"}')
        store.begin_send(lease, "other")


def test_unknown_send_survives_restart_and_is_not_resent(tmp_path, store, dot):
    store.enqueue(dot, message())
    with store.channel(dot) as lease:
        store.begin_send(lease, "m1")
    second = ExternalAgentStore(store.path)
    try:
        with second.channel(dot) as lease:
            assert second.recover_uncertain_sends(lease) == 1
            assert second.job("m1")["state"] == "send-unknown"
            with pytest.raises(StateConflict):
                second.begin_send(lease, "m1")
    finally:
        second.close()


def _attempt_lock(path, output):
    store = ExternalAgentStore(Path(path))
    try:
        with store.channel(ProviderIdentity("dot", "singleton")):
            output.put("acquired")
    except ChannelBusy:
        output.put("busy")
    finally:
        store.close()


def test_os_channel_lock_prevents_concurrent_worker(store, dot):
    output = multiprocessing.Queue()
    with store.channel(dot):
        proc = multiprocessing.Process(target=_attempt_lock, args=(str(store.path), output))
        proc.start()
        proc.join(10)
        assert proc.exitcode == 0
        assert output.get(timeout=2) == "busy"
    output.close()


def test_event_ids_are_correlated_and_idempotent(store, dot):
    store.enqueue(dot, message())
    assert store.record_event("m1", event_id="e1", correlation_id="c1", kind="progress", payload={"text": "hi"})
    assert not store.record_event("m1", event_id="e1", correlation_id="c1", kind="progress", payload={"text": "hi"})
    with pytest.raises(IdempotencyConflict):
        store.record_event("m1", event_id="e1", correlation_id="c1", kind="progress", payload={"text": "changed"})
    with pytest.raises(StateConflict):
        store.record_event("m1", event_id="e2", correlation_id="other", kind="progress", payload={})


def test_database_and_channel_lock_are_private(store, dot):
    assert os.stat(store.path).st_mode & 0o777 == 0o600
    with store.channel(dot) as lease:
        assert os.fstat(lease.handle.fileno()).st_mode & 0o777 == 0o600
