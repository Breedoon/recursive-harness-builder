import asyncio
import json

import pytest

from obs_agent.external_agents import AgentBinding, AgentMessage, BudgetDecision, ProviderEvent, ProviderIdentity, ProviderResult
from obs_agent.external_agent_service import ExternalAgentService
from obs_agent.external_agent_store import ExternalAgentStore


class FakeProvider:
    def __init__(self):
        self.sends = []
        self.collects = []
        self.acknowledgements = []
        self.send_result = ProviderResult("accepted")
        self.collect_result = ProviderResult("completed", {"text": "answer"})
        self.error = None

    async def send(self, binding, message, emit):
        self.sends.append(message.message_id)
        if self.error:
            raise self.error
        await emit(ProviderEvent("progress", message.message_id, message.correlation_id, {"text": "working"}, "event-" + message.message_id))
        return self.send_result

    async def collect(self, binding, message, emit):
        self.collects.append(message.message_id)
        return self.collect_result

    async def invoke(self, binding, operation, arguments, emit):
        self.acknowledgements.append((operation, arguments))
        return ProviderResult("completed")


@pytest.fixture
def rig(tmp_path):
    store = ExternalAgentStore(tmp_path / "journal.sqlite")
    identity = ProviderIdentity("dot", "singleton")
    store.register_provider("dot", singleton=True)
    store.attach(AgentBinding(identity, "team", "dot"))
    store.set_team_grant(store.binding(identity), "origin-team", active=True)
    fake = FakeProvider()
    yield store, identity, fake, ExternalAgentService(store, {"dot": fake})
    store.close()


def enqueue(store, identity, message_id="m1", content="hello", continuation_of=None):
    message = AgentMessage(message_id, "corr-1", "origin-team", "origin-agent", content, continuation_of)
    store.enqueue(identity, message)


def test_budget_deny_requires_verified_cap_and_stops_before_send(rig):
    store, identity, fake, _ = rig
    enqueue(store, identity)
    observed = []
    async def checker(request):
        observed.append(request)
        return BudgetDecision("deny", "cap", verified_at_cap=True)
    service = ExternalAgentService(store, {"dot": fake}, budget_checker=checker)
    assert asyncio.run(service.run_once(identity))["state"] == "budget-denied"
    assert observed[0].metering == "unknown"
    assert store.job("m1")["state"] == "queued"
    assert fake.sends == []


def test_unknown_budget_is_not_a_fabricated_deny(rig):
    store, identity, fake, _ = rig
    enqueue(store, identity)
    async def checker(request):
        return BudgetDecision("deny", "unverified", verified_at_cap=False)
    service = ExternalAgentService(store, {"dot": fake}, budget_checker=checker)
    result = asyncio.run(service.run_once(identity))
    assert result["state"] == "accepted"
    assert result["budget_state"] == "unknown"
    assert fake.sends == ["m1"]


def test_send_collect_and_persist_final_response(rig):
    store, identity, fake, service = rig
    enqueue(store, identity)
    assert asyncio.run(service.run_once(identity))["state"] == "accepted"
    assert store.job("m1")["state"] == "accepted"
    assert store.delivery("event:event-m1")["content"] == "working"
    assert asyncio.run(service.run_once(identity))["state"] == "completed"
    assert json.loads(store.job("m1")["result"]) == {"text": "answer"}
    delivery = store.delivery("reply:m1")
    assert (delivery["from_team"], delivery["from_agent"]) == ("team", "dot")
    assert (delivery["to_team"], delivery["to_agent"], delivery["content"], delivery["state"]) == ("origin-team", "origin-agent", "answer", "queued")
    assert fake.sends == ["m1"]
    assert fake.collects == ["m1"]
    assert asyncio.run(service.run_once(identity))["state"] == "idle-or-blocked"


def test_delivery_distinguishes_inbox_persistence_from_cold_wake(rig):
    store, identity, fake, service = rig
    enqueue(store, identity)
    asyncio.run(service.run_once(identity))
    class ColdTransport:
        async def deliver(self, delivery):
            assert delivery.delivery_id == "event:event-m1"
            assert (delivery.from_team, delivery.from_agent, delivery.to_team, delivery.to_agent) == ("team", "dot", "origin-team", "origin-agent")
            return ProviderResult("persisted", {"inbox_persisted": True, "wake_state": "cold"})
    result = asyncio.run(service.deliver_once(ColdTransport()))
    assert result["state"] == "inbox-persisted"
    assert result["wake_state"] == "cold"
    assert store.delivery("event:event-m1")["state"] == "persisted"
    assert store.delivery("event:event-m1")["wake_state"] == "cold"


def test_uncertain_inbox_delivery_is_not_blindly_retried(rig):
    store, identity, fake, service = rig
    enqueue(store, identity)
    asyncio.run(service.run_once(identity))
    class UncertainTransport:
        calls = 0
        async def deliver(self, delivery):
            self.calls += 1
            raise OSError("connection lost after possible write")
    transport = UncertainTransport()
    assert asyncio.run(service.deliver_once(transport))["state"] == "delivery-unknown"
    assert store.delivery("event:event-m1")["state"] == "unknown"
    asyncio.run(service.run_once(identity))
    assert asyncio.run(service.deliver_once(transport))["state"] == "idle-or-blocked"
    assert transport.calls == 1
    assert store.delivery("reply:m1")["state"] == "queued"


def test_provider_marker_is_acknowledged_only_after_reply_is_durable(rig):
    store, identity, fake, service = rig
    enqueue(store, identity)
    store.enqueue(identity, AgentMessage("m2", "corr-2", "origin-team", "origin-agent", "next"))
    fake.collect_result = ProviderResult("completed", {"text": "answer", "ack_token": "marker-hash"})
    assert asyncio.run(service.run_once(identity))["state"] == "accepted"
    assert asyncio.run(service.run_once(identity))["state"] == "completed"
    assert store.delivery("reply:m1")["content"] == "answer"
    assert store.job("m1")["provider_ack_state"] == "pending"
    assert asyncio.run(service.run_once(identity))["state"] == "acknowledged"
    assert fake.acknowledgements == [("acknowledge_result", {"message_id": "m1", "token": "marker-hash"})]
    assert store.job("m1")["provider_ack_state"] == "done"
    assert asyncio.run(service.run_once(identity))["state"] == "accepted"
    assert fake.sends == ["m1", "m2"]


def test_uncertain_ack_blocks_next_send_without_losing_reply(rig):
    store, identity, fake, service = rig
    enqueue(store, identity)
    store.enqueue(identity, AgentMessage("m2", "corr-2", "origin-team", "origin-agent", "next"))
    fake.collect_result = ProviderResult("completed", {"text": "answer", "ack_token": "marker-hash"})
    asyncio.run(service.run_once(identity))
    asyncio.run(service.run_once(identity))
    async def failed_ack(binding, operation, arguments, emit):
        raise OSError("acknowledgement uncertain")
    fake.invoke = failed_ack
    assert asyncio.run(service.run_once(identity))["state"] == "acknowledgement-unknown"
    assert store.job("m1")["provider_ack_state"] == "unknown"
    assert store.delivery("reply:m1")["content"] == "answer"
    assert asyncio.run(service.run_once(identity))["state"] == "idle-or-blocked"
    assert fake.sends == ["m1"]


def test_send_exception_is_unknown_and_never_resent(rig):
    store, identity, fake, service = rig
    enqueue(store, identity)
    fake.error = OSError("private provider error")
    assert asyncio.run(service.run_once(identity))["state"] == "send-unknown"
    assert store.job("m1")["state"] == "send-unknown"
    assert asyncio.run(service.run_once(identity))["state"] == "idle-or-blocked"
    assert fake.sends == ["m1"]


def test_pending_collection_does_not_repeat_send(rig):
    store, identity, fake, service = rig
    enqueue(store, identity)
    asyncio.run(service.run_once(identity))
    fake.collect_result = ProviderResult("pending")
    assert asyncio.run(service.run_once(identity))["state"] == "accepted"
    assert store.job("m1")["state"] == "accepted"
    assert fake.sends == ["m1"]


def test_permission_can_be_resolved_while_provider_send_is_in_flight(rig):
    store, identity, fake, service = rig
    enqueue(store, identity)

    async def scenario():
        requested = asyncio.Event()
        accepted = asyncio.Event()
        async def send(binding, message, emit):
            await emit(ProviderEvent("permission_request", message.message_id, message.correlation_id,
                {"request_id": "p1", "options": [{"optionId": "allow"}]}, "p1"))
            requested.set()
            await accepted.wait()
            return ProviderResult("completed", {"text": "done"})
        async def invoke(binding, operation, arguments, emit):
            assert operation == "permission.respond"
            assert arguments == {"request_id": "p1", "option_id": "allow"}
            accepted.set()
            return ProviderResult("completed")
        fake.send = send
        fake.invoke = invoke
        task = asyncio.create_task(service.run_once(identity))
        await asyncio.wait_for(requested.wait(), timeout=2)
        assert store.delivery("event:p1")["state"] == "queued"
        result = await service.respond_permission(identity, "m1", "p1", "allow", sender_team="origin-team", sender_agent="origin-agent")
        assert result["state"] == "completed"
        assert (await asyncio.wait_for(task, timeout=2))["state"] == "completed"
        replay = await service.respond_permission(identity, "m1", "p1", "allow", sender_team="origin-team", sender_agent="origin-agent")
        assert replay["replayed"] is True
    asyncio.run(scenario())


def test_provider_question_then_same_job_continuation(rig):
    store, identity, fake, service = rig
    enqueue(store, identity)
    fake.send_result = ProviderResult("awaiting-input", {"question": "which?"})
    assert asyncio.run(service.run_once(identity))["state"] == "awaiting-input"
    store.set_team_grant(store.binding(identity), "another", active=True)
    store.enqueue(identity, AgentMessage("other", "corr-2", "another", "agent", "other job"))
    assert asyncio.run(service.run_once(identity))["state"] == "idle-or-blocked"
    enqueue(store, identity, "follow", content="this", continuation_of="m1")
    fake.send_result = ProviderResult("accepted")
    assert asyncio.run(service.run_once(identity))["state"] == "accepted"
    assert store.job("m1")["state"] == "accepted"
    assert store.job("follow")["state"] == "completed"
    assert store.job("other")["state"] == "queued"
    assert asyncio.run(service.run_once(identity))["state"] == "completed"
    assert fake.sends == ["m1", "follow"]


def test_invalid_completed_payload_is_unknown_and_never_queued_as_reply(rig):
    store, identity, fake, service = rig
    enqueue(store, identity)
    fake.send_result = ProviderResult("completed", {"unrelated": "not a reply"})
    assert asyncio.run(service.run_once(identity))["state"] == "send-unknown"
    assert store.job("m1")["state"] == "send-unknown"
    assert store.delivery("reply:m1") is None


def test_unmatched_provider_event_does_not_deliver_or_retry(rig):
    store, identity, fake, service = rig
    enqueue(store, identity)
    async def bad_send(binding, message, emit):
        await emit(ProviderEvent("progress", "different", message.correlation_id, {}, "bad"))
        return ProviderResult("completed", {"text": "wrong"})
    fake.send = bad_send
    assert asyncio.run(service.run_once(identity))["state"] == "send-unknown"
    assert store.job("m1")["result"] is None
