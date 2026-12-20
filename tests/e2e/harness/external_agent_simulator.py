"""Lane-only, synthetic Dot UI and ACP-provider integration vehicle.

This invokes the candidate Dot helper with an in-process fake browser, not the
real browser or Dot. Its local inbox transport is not OBS's native inbox.
"""
from __future__ import annotations

import argparse
import asyncio
import contextlib
import io
import json
import os
import re
import socket
import sys
import time
from pathlib import Path
from unittest.mock import patch

from obs_agent.dot_provider import DotProvider
from obs_agent.external_agents import AgentBinding, AgentMessage, ProviderEvent, ProviderIdentity, ProviderResult
from obs_agent.external_agent_service import ExternalAgentService
from obs_agent.external_agent_store import ExternalAgentStore

HELPER_ROOT = Path(__file__).parent / "dot_candidate"
sys.path.insert(0, str(HELPER_ROOT))
import dot_web as helper


class FakeClock:
    def __init__(self):
        self.current = 0.0

    def monotonic(self):
        self.current += 1.0
        return self.current

    def sleep(self, seconds):
        self.current += seconds

    def time_ns(self):
        return time.time_ns()


class FakeMutex:
    def __init__(self, *_args):
        self.previous = None

    def acquire(self):
        return None

    def write_state(self, *_args, **_kwargs):
        return None

    def release(self, _cleanup):
        return None

    def receipt(self):
        return {"mode": "simulated-account-mutex"}


def snapshot(thread_path: Path):
    messages = json.loads(thread_path.read_text(encoding="utf-8")) if thread_path.exists() else []
    return {"href": helper.DOT_HOME, "dot_thread_sha256": helper.sha256_text("synthetic-thread"),
            "messages": messages, "approvals": [], "composer_present": True, "composer_editable": True,
            "composer_text": "", "send_present": True, "send_disabled": False,
            "reconnecting": False, "paused": False, "stop_present": False}


class FakeBrowser:
    window_id = 1
    start_session_sha256 = "f" * 64
    route = "ubuntu-primary"
    thread_path: Path
    mode = "normal"

    def __init__(self, _route):
        self.passive_status = False

    def recover_previous_cleanup(self, _previous):
        return None

    def assert_session_unchanged(self):
        return None

    def dot_snapshot(self):
        return snapshot(self.thread_path)

    def close_window(self):
        return {"complete": True, "state": "simulated-closed"}

    def disconnect(self):
        return None


def fake_prepare(flow, _url, mutex=None):
    return flow.snapshot(), {"matched": True, "plan_label": "simulated"}


def fake_fill(flow, prompt):
    flow.owned_prompt = prompt
    flow.send_attempted = True
    flow.send_confirmed = True
    thread = flow.browser.thread_path
    messages = json.loads(thread.read_text(encoding="utf-8")) if thread.exists() else []
    nonce = re.search(r"OBS-DOT-[A-F0-9]{64}", prompt)
    if nonce is None:
        raise AssertionError("correlation marker missing")
    owner_id = "owner-" + helper.sha256_text(prompt)
    messages.append({"id": owner_id, "role": "user", "text": prompt, "order": len(messages)})
    if flow.browser.mode == "intervened":
        messages.append({"id": "human-intervention", "role": "user", "text": "unrelated human text", "order": len(messages)})
    messages.append({"id": "answer-" + helper.sha256_text(prompt), "role": "assistant",
                     "text": "SIMULATED " + nonce.group(), "order": len(messages)})
    thread.write_text(json.dumps(messages), encoding="utf-8")
    return {"exact_match": True, "transport": "synthetic-browser"}


class FakeHelperRunner:
    def __init__(self, root: Path):
        self.root = root

    async def __call__(self, argv, input_text):
        if input_text is not None and input_text in " ".join(argv):
            raise AssertionError("prompt leaked into process arguments")
        FakeBrowser.thread_path = self.root / "thread.json"
        mode = self.root / "mode.txt"
        FakeBrowser.mode = mode.read_text(encoding="utf-8") if mode.exists() else "normal"
        clock = FakeClock()
        output = io.StringIO()
        with patch.object(helper, "MissionMutex", FakeMutex), patch.object(helper, "DotBrowser", FakeBrowser), \
             patch.object(helper.DotFlow, "prepare", fake_prepare), patch.object(helper.DotFlow, "fill_and_send", fake_fill), \
             patch.object(helper, "load_json", return_value={"profile_display_sha256": "a" * 64, "expected_model_label": "simulated", "plan_label": "simulated"}), patch.object(helper, "time", clock), \
             patch("sys.stdin", io.StringIO(input_text or "")), contextlib.redirect_stdout(output):
            return helper.main(["--pending-file", str(self.root / "pending.json"), *argv[2:]])


class SimulatedInbox:
    def __init__(self, root):
        self.root = root

    async def deliver(self, delivery):
        path = self.root / "simulated-inbox.jsonl"
        with path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps({"id": delivery.delivery_id, "from_team": delivery.from_team,
                                     "from_agent": delivery.from_agent, "to_team": delivery.to_team,
                                     "to_agent": delivery.to_agent, "text": delivery.content}) + "\n")
        return ProviderResult("persisted", {"inbox_persisted": True, "wake_state": "woken"})


def service(root: Path):
    store = ExternalAgentStore(root / "journal.sqlite")
    identity = ProviderIdentity("dot", "singleton")
    provider = DotProvider(HELPER_ROOT / "dot_web.py", root / "dot-jobs", runner=FakeHelperRunner(root))
    return store, identity, ExternalAgentService(store, {"dot": provider})


async def dot_start(root: Path):
    store, identity, worker = service(root)
    try:
        store.register_provider("dot", singleton=True)
        store.attach(AgentBinding(identity, "dot-team", "dot-agent"))
        original = AgentMessage("dot-m1", "corr-1", "team-a", "agent-a", "Synthetic first request")
        first = store.enqueue(identity, original, idempotency_key="request-1")
        duplicate = store.enqueue(identity, AgentMessage("dot-duplicate", "corr-1", "team-a", "agent-a", "Synthetic first request"), idempotency_key="request-1")
        store.enqueue(identity, AgentMessage("dot-m2", "corr-2", "team-b", "agent-b", "Synthetic second request"))
        outcome = await worker.run_once(identity)
        assert first == ("dot-m1", True) and duplicate == ("dot-m1", False)
        assert outcome["state"] == "accepted" and store.job("dot-m2")["state"] == "queued"
        return {"phase": "start", "state": outcome["state"], "send_count": len(json.loads((root / "thread.json").read_text())) // 2}
    finally:
        store.close()


async def dot_resume(root: Path):
    store, identity, worker = service(root)
    try:
        assert store.binding(identity) == AgentBinding(identity, "dot-team", "dot-agent")
        result = await worker.run_once(identity)
        if (root / "mode.txt").exists():
            assert result["state"] == "send-unknown" and store.delivery("reply:dot-m1") is None
            assert (root / "pending.json").exists()
            assert (await worker.run_once(identity))["state"] == "idle-or-blocked"
            return {"phase": "resume", "state": "intervention-quarantined", "reply_delivered": False}
        assert result["state"] == "completed"
        reply = store.delivery("reply:dot-m1")
        assert reply["to_team"] == "team-a" and reply["to_agent"] == "agent-a"
        assert reply["from_team"] == "dot-team" and reply["from_agent"] == "dot-agent"
        assert store.job("dot-m1")["provider_ack_state"] == "pending"
        assert (await worker.run_once(identity))["state"] == "acknowledged"
        assert not (root / "pending.json").exists()
        delivered = await worker.deliver_once(SimulatedInbox(root))
        assert delivered["state"] == "inbox-persisted" and delivered["wake_state"] == "woken"
        assert (await worker.run_once(identity))["state"] == "accepted"
        assert store.job("dot-m2")["state"] == "accepted"
        return {"phase": "resume", "state": "simulated-inbox-delivered", "second_team_queued_then_sent": True,
                "real_obs_inbox_used": False, "real_dot_used": False}
    finally:
        store.close()


async def acp_permission(root: Path):
    store = ExternalAgentStore(root / "acp.sqlite")
    identity = ProviderIdentity("acp", "synthetic-session")
    store.register_provider("acp", singleton=False)
    store.attach(AgentBinding(identity, "acp-team", "acp-agent", "synthetic-session", "synthetic-model"))
    store.enqueue(identity, AgentMessage("acp-m1", "acp-c1", "team-a", "agent-a", "Synthetic ACP task"))
    requested, approved = asyncio.Event(), asyncio.Event()
    class SyntheticACP:
        async def send(self, binding, message, emit):
            await emit(ProviderEvent("permission_request", message.message_id, message.correlation_id,
                                     {"request_id": "permission-1", "options": [{"optionId": "allow"}]}, "permission-1"))
            requested.set()
            await approved.wait()
            return ProviderResult("completed", {"text": "SIMULATED ACP result"})

        async def invoke(self, binding, operation, arguments, emit):
            assert operation == "permission.respond" and arguments == {"request_id": "permission-1", "option_id": "allow"}
            approved.set()
            return ProviderResult("completed")

    worker = ExternalAgentService(store, {"acp": SyntheticACP()})
    try:
        task = asyncio.create_task(worker.run_once(identity))
        await asyncio.wait_for(requested.wait(), 2)
        assert store.delivery("event:permission-1")["state"] == "queued"
        decision = await worker.respond_permission(identity, "acp-m1", "permission-1", "allow", sender_team="team-a", sender_agent="agent-a")
        result = await asyncio.wait_for(task, 2)
        assert decision["state"] == "completed" and result["state"] == "completed"
        assert store.delivery("reply:acp-m1")["content"] == "SIMULATED ACP result"
        return {"phase": "acp", "state": "simulated-permission-complete", "real_acp_used": False}
    finally:
        store.close()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("phase", choices=["start", "resume", "acp"])
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--intervene", action="store_true")
    args = parser.parse_args()
    run_dir = os.environ.get("OBS_E2E_RUN_DIR")
    if not os.environ.get("OBS_E2E_LANE") or not run_dir or not args.root.resolve().is_relative_to(Path(run_dir).resolve()):
        raise SystemExit("simulator requires an isolated E2E lane and run-owned path")
    args.root.mkdir(parents=True, mode=0o700, exist_ok=True)
    if args.intervene:
        (args.root / "mode.txt").write_text("intervened", encoding="utf-8")
    async def run():
        with patch.object(socket.socket, "connect", side_effect=AssertionError("network forbidden in simulator")):
            return await {"start": dot_start, "resume": dot_resume, "acp": acp_permission}[args.phase](args.root)
    print(json.dumps(asyncio.run(run()), sort_keys=True))


if __name__ == "__main__":
    main()
