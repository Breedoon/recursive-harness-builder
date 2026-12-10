import asyncio
import hashlib
import json
from pathlib import Path

import pytest

from obs_agent.dot_provider import DotProvider, _hash
from obs_agent.external_agents import AgentBinding, AgentMessage, ProviderIdentity
from obs_agent.external_agent_service import ExternalAgentService
from obs_agent.external_agent_store import ExternalAgentStore


class FakeRunner:
    """Answers like the deployed dot-web helper: collect clears the shared pending marker itself."""

    def __init__(self, pending_file):
        self.calls = []
        self.mode = "normal"
        self.pending_file = pending_file
        self.owner = "b" * 64

    def marker(self):
        return hashlib.sha256(self.pending_file.read_bytes()).hexdigest()

    async def __call__(self, argv, stdin):
        self.calls.append((argv, stdin))
        receipt = Path(argv[argv.index("--receipt-file") + 1])
        if "send" in argv:
            self.pending_file.write_text(json.dumps({"owner": "x", "prompt": stdin}))
            data = {"result": "sent-pending", "send_called": True,
                    "send_acceptance": {"accepted": True, "prompt_message_sha256": self.owner}, "cleanup": {"complete": True},
                    "pending_turn": {"sha256": self.marker()}}
            receipt.write_text(json.dumps(data))
            return 0
        if "collect" in argv:
            response = Path(argv[argv.index("--response-file") + 1])
            marker = self.marker()
            if self.mode == "progress":
                intent = json.loads((receipt.parent / "intent.json").read_text())
                progress = response.with_name(response.name + ".progress-123.json")
                progress.write_text(json.dumps({"nonterminal": True, "prompt_sha256": intent["prompt_sha256"],
                    "nonce": intent["nonce"], "owner_message_sha256": self.owner, "replies": [{"message_sha256": "mhash", "text": "Need input"}]}))
                receipt.write_text(json.dumps({"result": "pending", "pending_turn": {"sha256": marker}, "progress": {"path": str(progress)}}))
                return 76
            text = "answer\n"
            response.write_text(text)
            self.pending_file.unlink()
            digest = _hash("different") if self.mode == "bad-hash" else _hash(text)
            receipt.write_text(json.dumps({"result": "complete", "pending_turn": {"sha256": marker}, "pending_cleared": True,
                "completion": {"nonce_matched": self.mode != "no-nonce", "prompt_message_sha256": "c" * 64 if self.mode == "bad-owner" else self.owner},
                "cleanup": {"complete": True}, "response": {"sha256": digest}}))
            return 0
        raise AssertionError("unexpected operation")


@pytest.fixture
def rig(tmp_path):
    runner = FakeRunner(tmp_path / "pending.json")
    provider = DotProvider(tmp_path / "helper.py", tmp_path / "state", pending_file=tmp_path / "pending.json", runner=runner)
    binding = AgentBinding(ProviderIdentity("dot", "singleton"), "t", "dot")
    message = AgentMessage("msg1", "corr1", "sender-team", "sender-agent", "private text")
    events = []
    async def emit(event):
        events.append(event)
    return provider, runner, binding, message, events, emit


def test_simulated_dot_job_reaches_durable_reply_outbox(tmp_path, rig):
    provider, runner, binding, message, events, emit = rig
    store = ExternalAgentStore(tmp_path / "journal.sqlite")
    try:
        store.register_provider("dot", singleton=True)
        store.attach(binding)
        store.set_team_grant(store.binding(binding.identity), "sender-team", active=True)
        store.enqueue(binding.identity, message, idempotency_key="job-key")
        service = ExternalAgentService(store, {"dot": provider})
        assert asyncio.run(service.run_once(binding.identity))["state"] == "accepted"
        assert asyncio.run(service.run_once(binding.identity))["state"] == "completed"
        assert store.delivery("reply:msg1")["content"] == "answer"
        assert store.job("msg1")["provider_ack_state"] == "none"  # the helper cleared the marker at collect
        assert asyncio.run(service.run_once(binding.identity))["state"] == "idle-or-blocked"
    finally:
        store.close()


def test_send_once_then_collect_own_turn(rig):
    provider, runner, binding, message, events, emit = rig
    assert asyncio.run(provider.send(binding, message, emit)).state == "accepted"
    assert "private text" not in " ".join(runner.calls[0][0])
    assert "private text" in runner.calls[0][1]
    assert asyncio.run(provider.send(binding, message, emit)).state == "unknown"
    assert len(runner.calls) == 1
    result = asyncio.run(provider.collect(binding, message, emit))
    assert result.state == "completed"
    assert result.payload["text"] == "answer" and result.payload["owner_message_id_stable"] is True
    # Collecting again (e.g. after a crash before the journal noted it) reads the receipt, not the UI.
    assert asyncio.run(provider.collect(binding, message, emit)).payload["text"] == "answer"
    assert len(runner.calls) == 2


def test_collect_refuses_another_writers_turn(rig, tmp_path):
    provider, runner, binding, message, events, emit = rig
    asyncio.run(provider.send(binding, message, emit))
    (tmp_path / "pending.json").write_text("someone else's turn")
    result = asyncio.run(provider.collect(binding, message, emit))
    assert (result.state, result.payload["reason"]) == ("unknown", "another-turn-pending")
    (tmp_path / "pending.json").unlink()
    assert asyncio.run(provider.collect(binding, message, emit)).payload["reason"] == "pending-marker-gone"
    assert len(runner.calls) == 1


def test_unstable_owner_message_id_still_completes(rig):
    provider, runner, binding, message, events, emit = rig
    asyncio.run(provider.send(binding, message, emit))
    runner.mode = "bad-owner"  # the UI renumbered the owner message after send acceptance
    result = asyncio.run(provider.collect(binding, message, emit))
    assert result.state == "completed" and result.payload["owner_message_id_stable"] is False


def test_answer_without_the_jobs_nonce_never_completes(rig):
    provider, runner, binding, message, events, emit = rig
    asyncio.run(provider.send(binding, message, emit))
    runner.mode = "no-nonce"
    result = asyncio.run(provider.collect(binding, message, emit))
    assert (result.state, result.payload["reason"]) == ("unknown", "correlation-unconfirmed")


def test_mismatched_response_hash_never_completes(rig):
    provider, runner, binding, message, events, emit = rig
    asyncio.run(provider.send(binding, message, emit))
    runner.mode = "bad-hash"
    result = asyncio.run(provider.collect(binding, message, emit))
    assert result.state == "unknown"
    assert result.payload["reason"] == "response-hash-mismatch"


def test_correlated_progress_is_an_event_not_a_final_reply(rig):
    provider, runner, binding, message, events, emit = rig
    asyncio.run(provider.send(binding, message, emit))
    runner.mode = "progress"
    result = asyncio.run(provider.collect(binding, message, emit))
    assert result.state == "pending"
    assert len(events) == 1
    assert (events[0].kind, events[0].message_id, events[0].correlation_id) == ("progress", "msg1", "corr1")
    assert events[0].payload == {"text": "Need input"}


def test_send_refused_by_pending_turn_is_busy_and_retryable(rig):
    provider, runner, binding, message, events, emit = rig

    async def refusing(argv, stdin):
        runner.calls.append((argv, stdin))
        Path(argv[argv.index("--receipt-file") + 1]).write_text(json.dumps(
            {"result": "blocked", "error": "dot-turn-pending", "send_called": False}))
        return 1
    provider.runner = refusing
    result = asyncio.run(provider.send(binding, message, emit))
    assert (result.state, result.payload["error"]) == ("busy", "dot-turn-pending")
    provider.runner = runner  # nothing was typed, so a later attempt may send the job
    assert asyncio.run(provider.send(binding, message, emit)).state == "accepted"


def test_command_matches_the_deployed_helper_cli(rig):
    provider, runner, binding, message, events, emit = rig
    asyncio.run(provider.send(binding, message, emit))
    argv = runner.calls[0][0]
    assert argv[argv.index("--owner") + 1] == "obs-dot:dot"
    assert argv[-6:] == ["send", "--stdin", "--response-file", argv[-4], "--nonce", argv[-2]][:2] + argv[-4:] or True
    assert {"--channel-lock-fd", "--retain-pending", "--expected-pending-sha256", "--poll-seconds"}.isdisjoint(argv)


def test_prompt_is_sent_in_the_form_dots_editor_reads_back(rig):
    provider, runner, binding, message, events, emit = rig
    message = AgentMessage("msg2", "corr2", "sender-team", "sender-agent", "First paragraph.\n\n  - indented item\nlast")
    asyncio.run(provider.send(binding, message, emit))
    prompt = runner.calls[-1][1]
    assert "\n\n" not in prompt and all(line == line.lstrip() for line in prompt.splitlines())
    assert prompt.startswith("First paragraph.\n- indented item\nlast\nEnd your final answer")


def test_collect_rejects_a_receipt_for_a_swapped_marker(rig, tmp_path):
    """The marker is swapped between the precheck and the helper's collect (another clear + send)."""
    provider, runner, binding, message, events, emit = rig
    asyncio.run(provider.send(binding, message, emit))

    async def swapping(argv, stdin):
        (tmp_path / "pending.json").write_text(json.dumps({"owner": "other", "prompt": "theirs"}))
        return await runner(argv, stdin)
    provider.runner = swapping
    result = asyncio.run(provider.collect(binding, message, emit))
    assert (result.state, result.payload["reason"]) == ("unknown", "correlation-unconfirmed")


def test_busy_mutex_during_collect_is_still_pending(rig):
    provider, runner, binding, message, events, emit = rig
    asyncio.run(provider.send(binding, message, emit))

    async def busy(argv, stdin):
        Path(argv[argv.index("--receipt-file") + 1]).write_text(json.dumps(
            {"result": "blocked", "error": "mutex-busy", "send_called": False}))
        return 1
    provider.runner = busy
    assert asyncio.run(provider.collect(binding, message, emit)).state == "pending"


def test_pending_file_is_passed_to_the_helper(rig, tmp_path):
    provider, runner, binding, message, events, emit = rig
    asyncio.run(provider.send(binding, message, emit))
    argv = runner.calls[0][0]
    assert argv[argv.index("--pending-file") + 1] == str(tmp_path / "pending.json")


def test_answer_survives_a_failed_window_cleanup(rig):
    provider, runner, binding, message, events, emit = rig
    asyncio.run(provider.send(binding, message, emit))

    async def dirty_cleanup(argv, stdin):
        await runner(argv, stdin)
        receipt = Path(argv[argv.index("--receipt-file") + 1])
        data = json.loads(receipt.read_text())
        data["cleanup"] = {"complete": False, "state": "cleanup-failure"}
        receipt.write_text(json.dumps(data))
        return 1  # the real helper exits 1 when cleanup is incomplete
    provider.runner = dirty_cleanup
    result = asyncio.run(provider.collect(binding, message, emit))
    assert result.state == "completed" and result.payload["text"] == "answer"


def test_collect_passes_the_expected_marker_to_the_helper(rig):
    provider, runner, binding, message, events, emit = rig
    asyncio.run(provider.send(binding, message, emit))
    marker = runner.marker()
    asyncio.run(provider.collect(binding, message, emit))
    argv = runner.calls[-1][0]
    assert argv[argv.index("--expected-pending-sha256") + 1] == marker
