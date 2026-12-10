"""Milestone 1 of the Dot relay (ops-826.5): an offline simulator proves

1. one writer: concurrent workers and other dot-web writers never put two turns in Dot's thread;
2. each reply goes back to the job (sender, team, correlation id) that asked for it;
3. a crash and restart at every boundary never sends a message twice.

Workers run as separate processes with the real DotProvider and subprocess runner,
driving ``fixtures/dot_web_sim.py``, which keeps the deployed helper's CLI and
pending-turn contract. No real Dot, browser or Telegram is involved.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from obs_agent.external_agent_store import ExternalAgentStore
from obs_agent.external_agents import MANIFESTS, AgentBinding, AgentMessage, AgentTier, ProviderIdentity

FIXTURES = Path(__file__).parent / "fixtures"
SRC = Path(__file__).resolve().parents[1] / "src"
DOT = ProviderIdentity("dot", "singleton")


class Rig:
    def __init__(self, root: Path, reply_after: int = 1):
        self.root = root
        self.sim = root / "dot"
        self.sim.mkdir()
        self.journal = root / "journal" / "journal.sqlite"
        self.state = root / "provider"
        self.inboxes = root / "inboxes"
        self.env = {**os.environ, "PYTHONPATH": str(SRC), "DOT_SIM_DIR": str(self.sim),
                    "DOT_SIM_PENDING": str(self.sim / "dot-pending.json"), "DOT_SIM_REPLY_AFTER": str(reply_after)}
        store = ExternalAgentStore(self.journal)
        store.register_provider("dot", singleton=True)
        store.attach(AgentBinding(DOT, "dot-home", "dot"))
        for team in ("team-a", "team-b"):
            store.set_team_grant(store.binding(DOT), team, active=True)
        store.close()

    def enqueue(self, message_id: str, team: str, agent: str, content: str) -> None:
        store = ExternalAgentStore(self.journal)
        try:
            store.enqueue(DOT, AgentMessage(message_id, "corr-" + message_id, team, agent, content),
                          idempotency_key="key-" + message_id)
        finally:
            store.close()

    def worker(self, *extra: str, env: dict | None = None, background: bool = False):
        command = [sys.executable, str(FIXTURES / "dot_sim_worker.py"), "--journal", str(self.journal),
                   "--state", str(self.state), "--inbox-root", str(self.inboxes), *extra]
        if background:
            return subprocess.Popen(command, env=env or self.env, stdout=subprocess.PIPE, text=True)
        done = subprocess.run(command, env=env or self.env, capture_output=True, text=True, timeout=120)
        return done.returncode, [json.loads(line) for line in done.stdout.splitlines() if line.strip()]

    def direct_send(self, prompt: str):
        """Another dot-web writer (a sitter using the helper directly)."""
        receipt = self.root / "direct-receipt.json"
        done = subprocess.run([sys.executable, str(FIXTURES / "dot_web_sim.py"), "--owner", "sitter",
                               "--receipt-file", str(receipt), "send", "--stdin", "--response-file",
                               str(self.root / "direct.txt"), "--nonce", "N1", "--detach"],
                              input=prompt, env=self.env, capture_output=True, text=True, timeout=60)
        return done.returncode, json.loads(receipt.read_text())

    def sends(self) -> list[dict]:
        path = self.sim / "sends.log"
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []

    def thread(self) -> list[dict]:
        return json.loads((self.sim / "thread.json").read_text())

    def job(self, message_id: str) -> dict:
        store = ExternalAgentStore(self.journal)
        try:
            return store.job(message_id)
        finally:
            store.close()

    def inbox(self, team: str, agent: str) -> list[dict]:
        path = self.inboxes / team / (agent + ".json")
        return json.loads(path.read_text()) if path.exists() else []


@pytest.fixture
def rig(tmp_path):
    return Rig(tmp_path)


def states(results):
    return [r["state"] for r in results]


# 1. One writer -------------------------------------------------------------

def test_two_concurrent_workers_send_once(tmp_path):
    rig = Rig(tmp_path, reply_after=3)
    rig.enqueue("m1", "team-a", "asker", "first question")
    rig.enqueue("m2", "team-b", "asker", "second question")
    slow = {**rig.env, "DOT_SIM_SEND_SLEEP": "1.5"}
    workers = [rig.worker("--steps", "1", env=slow, background=True) for _ in range(2)]
    outputs = [json.loads(w.communicate(timeout=120)[0].strip()) for w in workers]
    assert sorted(o["state"] for o in outputs) == ["accepted", "channel-busy"]
    assert len(rig.sends()) == 1
    # While m1's turn is open, further workers collect it and never start m2.
    code, results = rig.worker("--steps", "3")
    assert code == 0 and states(results) == ["accepted", "accepted", "completed"]
    assert len(rig.sends()) == 1 and rig.job("m2")["state"] == "queued"


def test_other_dot_web_writers_cannot_interleave(rig):
    rig.enqueue("m1", "team-a", "asker", "adapter question")
    code, results = rig.worker("--steps", "1")
    assert states(results) == ["accepted"]
    # A sitter using dot-web directly is refused while the adapter's turn is pending ...
    code, receipt = rig.direct_send("sitter question")
    assert code == 1 and receipt["error"] == "dot-turn-pending" and receipt["send_called"] is False
    assert len(rig.sends()) == 1
    code, results = rig.worker("--steps", "1", "--deliver")
    assert states(results)[:2] == ["completed", "inbox-persisted"]
    # ... and while the sitter's turn is pending, the adapter waits without sending, then sends once it closes.
    assert rig.direct_send("sitter question")[0] == 0
    rig.enqueue("m2", "team-a", "asker", "second adapter question")
    code, results = rig.worker("--steps", "1")
    assert states(results) == ["busy"] and rig.job("m2")["state"] == "queued"
    assert len(rig.sends()) == 2  # m1 and the sitter, not m2
    (rig.sim / "dot-pending.json").unlink()  # the sitter collected its turn
    code, results = rig.worker("--steps", "1")
    assert states(results) == ["accepted"] and len(rig.sends()) == 3


# 2. Each reply returns to the job that asked ------------------------------

def test_replies_return_to_their_originating_jobs(rig):
    rig.enqueue("a1", "team-a", "alice", "Question from team A\n\n  with a second paragraph")
    rig.enqueue("b1", "team-b", "bob", "Question from team B")
    code, results = rig.worker("--steps", "4", "--deliver")
    assert code == 0
    assert states(results) == ["accepted", "completed", "accepted", "completed",
                               "inbox-persisted", "inbox-persisted", "idle-or-blocked"]
    alice, bob = rig.inbox("team-a", "alice"), rig.inbox("team-b", "bob")
    assert len(alice) == 1 and len(bob) == 1
    assert (alice[0]["message_id"], alice[0]["correlation_id"]) == ("a1", "corr-a1")
    assert (bob[0]["message_id"], bob[0]["correlation_id"]) == ("b1", "corr-b1")
    assert "Question from team A" in alice[0]["text"] and "team B" not in alice[0]["text"]
    assert "OBS-DOT-" not in alice[0]["text"]  # the correlation marker is not part of the reply
    assert "Question from team B" in bob[0]["text"] and "team A" not in bob[0]["text"]
    assert alice[0]["from"] == bob[0]["from"] == "dot"  # the one Dot, under its own identity
    assert len(rig.sends()) == 2


def test_an_answer_to_another_turn_is_never_delivered(rig):
    rig.enqueue("a1", "team-a", "alice", "Question from team A")
    rig.worker("--steps", "1")
    # Someone clears a1's turn and starts their own; a1's collect must not take that answer.
    marker = json.loads((rig.sim / "dot-pending.json").read_text())
    (rig.sim / "dot-pending.json").unlink()
    assert rig.direct_send("sitter question")[0] == 0
    code, results = rig.worker("--steps", "1", "--deliver")
    assert states(results)[0] == "send-unknown"
    code, results = rig.worker("--steps", "0", "--reconcile-job", "a1", "--deliver")
    assert states(results)[0] == "send-unknown"  # repair does not take the other turn's answer either
    assert rig.inbox("team-a", "alice") == []
    assert marker["owner"] == "obs-dot:dot"


# 3. Restart without a duplicate send ---------------------------------------

def test_crash_after_ui_send_never_resends(rig):
    rig.enqueue("m1", "team-a", "alice", "Question")
    code, _ = rig.worker("--steps", "1", "--crash", "after-send")
    assert code == 9 and rig.job("m1")["state"] == "sending" and len(rig.sends()) == 1
    code, results = rig.worker("--steps", "3", "--deliver")
    assert states(results)[:3] == ["idle-or-blocked"] * 3
    assert rig.job("m1")["state"] == "send-unknown"  # reported for repair, not retried
    assert len(rig.sends()) == 1
    # Repair reads Dot's answer to that same turn and delivers it once; still one send.
    code, results = rig.worker("--steps", "1", "--reconcile-job", "m1", "--deliver")
    assert states(results) == ["completed", "idle-or-blocked", "inbox-persisted", "idle-or-blocked"]
    assert len(rig.sends()) == 1 and len(rig.inbox("team-a", "alice")) == 1


def test_an_uncertain_job_blocks_the_channel_until_reconciled(rig):
    rig.enqueue("m1", "team-a", "alice", "Question")
    rig.worker("--steps", "1", "--crash", "after-send")
    rig.enqueue("m2", "team-b", "bob", "Next question")
    assert states(rig.worker("--steps", "2")[1]) == ["idle-or-blocked"] * 2  # m2 waits behind the unknown turn
    rig.worker("--steps", "0", "--reconcile-job", "m1")
    code, results = rig.worker("--steps", "2", "--deliver")
    assert states(results)[:2] == ["accepted", "completed"]
    assert len(rig.sends()) == 2 and len(rig.inbox("team-b", "bob")) == 1


def test_helper_dying_mid_send_never_resends(rig):
    rig.enqueue("m1", "team-a", "alice", "Question")
    code, results = rig.worker("--steps", "1", env={**rig.env, "DOT_SIM_CRASH": "after-render"})
    assert states(results) == ["send-unknown"] and len(rig.sends()) == 1
    code, results = rig.worker("--steps", "2")
    assert states(results) == ["idle-or-blocked"] * 2 and len(rig.sends()) == 1
    # No pending marker was written, so there is no answer to recover: reconciliation leaves it unknown.
    code, results = rig.worker("--steps", "0", "--reconcile-job", "m1")
    assert states(results) == ["send-unknown"] and len(rig.sends()) == 1


def test_restart_between_send_and_answer_collects_without_resending(tmp_path):
    rig = Rig(tmp_path, reply_after=2)
    rig.enqueue("m1", "team-a", "alice", "Question")
    assert states(rig.worker("--steps", "2")[1]) == ["accepted", "accepted"]  # Dot still working
    code, results = rig.worker("--steps", "1", "--deliver")  # a fresh process after "restart"
    assert states(results)[:2] == ["completed", "inbox-persisted"]
    assert len(rig.sends()) == 1 and len(rig.inbox("team-a", "alice")) == 1


def test_crash_after_answer_collected_recovers_it_without_resending(rig):
    rig.enqueue("m1", "team-a", "alice", "Question")
    rig.worker("--steps", "1")
    code, _ = rig.worker("--steps", "1", "--crash", "after-collect")
    assert code == 9 and rig.job("m1")["state"] == "accepted"
    assert not (rig.sim / "dot-pending.json").exists()  # the helper already cleared the shared marker
    collects = int((rig.sim / "collects").read_text())
    code, results = rig.worker("--steps", "2", "--deliver")
    assert states(results)[:3] == ["completed", "idle-or-blocked", "inbox-persisted"]
    assert int((rig.sim / "collects").read_text()) == collects  # recovered from the receipt, not re-collected
    assert len(rig.sends()) == 1 and len(rig.inbox("team-a", "alice")) == 1


def test_crash_during_inbox_delivery_neither_loses_nor_duplicates(rig):
    rig.enqueue("m1", "team-a", "alice", "Question")
    rig.worker("--steps", "2")
    code, _ = rig.worker("--steps", "0", "--deliver", "--crash", "after-inbox-append")
    assert code == 9 and len(rig.inbox("team-a", "alice")) == 1
    code, results = rig.worker("--steps", "0", "--deliver")
    assert states(results) == ["idle-or-blocked"]  # an uncertain delivery is not blindly redone
    code, results = rig.worker("--steps", "0", "--reconcile", "--deliver")
    assert states(results) == ["inbox-persisted", "idle-or-blocked"]
    assert len(rig.inbox("team-a", "alice")) == 1 and len(rig.sends()) == 1


# Capability tiers -----------------------------------------------------------

def test_capability_tiers_are_declared_accurately():
    assert MANIFESTS["obs-native"].tier is AgentTier.NATIVE and MANIFESTS["obs-native"].supports("fork")
    assert MANIFESTS["antigravity"].tier is AgentTier.TOOL_ENABLED
    assert MANIFESTS["antigravity"].supports("obs_tools") and not MANIFESTS["antigravity"].supports("fork")
    assert MANIFESTS["antigravity-flash"].tier is AgentTier.CHAT_ONLY
    dot = MANIFESTS["dot"]
    assert dot.tier is AgentTier.CHAT_ONLY
    assert {name for name, state in dot.capabilities.items() if state == "supported"} == {
        "send", "wake", "reply", "resume", "native_tools"}
    assert dot.capabilities["fork"] == dot.capabilities["obs_tools"] == "unsupported"
    for manifest in MANIFESTS.values():
        if manifest.tier is not AgentTier.NATIVE:
            assert manifest.capabilities["fork"] == "unsupported"


def test_an_external_manifest_cannot_declare_fork():
    from obs_agent.external_agents import CAPABILITIES, CapabilityManifest
    declared = {name: "unknown" for name in CAPABILITIES} | {"fork": "supported"}
    with pytest.raises(ValueError):
        CapabilityManifest("x", AgentTier.TOOL_ENABLED, declared, {name: "" for name in CAPABILITIES})


def test_a_busy_account_mutex_never_fails_or_duplicates_a_job(rig):
    import fcntl
    rig.enqueue("m1", "team-a", "alice", "Question")
    with open(rig.sim / "account.lock", "a+") as held:  # another ChatGPT/Dot step is running
        fcntl.flock(held, fcntl.LOCK_EX)
        assert states(rig.worker("--steps", "1")[1]) == ["busy"]
        assert rig.job("m1")["state"] == "queued" and rig.sends() == []
    assert states(rig.worker("--steps", "1")[1]) == ["accepted"]
    with open(rig.sim / "account.lock", "a+") as held:
        fcntl.flock(held, fcntl.LOCK_EX)
        assert states(rig.worker("--steps", "1")[1]) == ["accepted"]  # collect just waits
    code, results = rig.worker("--steps", "1", "--deliver")
    assert states(results)[:2] == ["completed", "inbox-persisted"] and len(rig.sends()) == 1
