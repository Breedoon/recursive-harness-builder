"""One external-agent worker process for the Dot simulator tests.

Runs bounded worker steps against a journal, with the real DotProvider driving
``dot_web_sim.py`` through a subprocess, and can kill itself (``os._exit``) at a
chosen boundary to model an OBS or adapter crash. Prints one JSON line per step.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from pathlib import Path

from obs_agent.dot_provider import DotProvider
from obs_agent.external_agent_service import ExternalAgentService, NativeInboxTransport
from obs_agent.external_agent_store import ChannelBusy, ExternalAgentStore
from obs_agent.external_agents import ProviderIdentity

SIM = Path(__file__).with_name("dot_web_sim.py")
DOT = ProviderIdentity("dot", "singleton")


class Crashing:
    """Wraps the provider and dies right after the chosen provider call returns."""

    def __init__(self, inner, crash):
        self.inner, self.crash = inner, crash

    def __getattr__(self, name):
        return getattr(self.inner, name)

    async def send(self, *args):
        result = await self.inner.send(*args)
        if self.crash == "after-send":
            os._exit(9)
        return result

    async def collect(self, *args):
        result = await self.inner.collect(*args)
        if self.crash == "after-collect" and result.state == "completed":
            os._exit(9)
        return result


def inbox_path(root: Path):
    return lambda team, agent: root / team / (agent + ".json")


async def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--journal", required=True)
    parser.add_argument("--state", required=True)
    parser.add_argument("--inbox-root", required=True)
    parser.add_argument("--crash", default="none")
    parser.add_argument("--steps", type=int, default=1)
    parser.add_argument("--deliver", action="store_true")
    parser.add_argument("--reconcile", action="store_true")
    parser.add_argument("--reconcile-job")
    args = parser.parse_args()

    store = ExternalAgentStore(Path(args.journal))
    provider = DotProvider(SIM, Path(args.state), python=sys.executable,
                           pending_file=Path(os.environ["DOT_SIM_PENDING"]))
    service = ExternalAgentService(store, {"dot": Crashing(provider, args.crash)})

    async def check_wake(_request):
        if args.crash == "after-inbox-append":
            os._exit(9)
        return {"deliverable": True}

    async def notify(_request):
        return {"delivered": True}

    transport = NativeInboxTransport(inbox_path(Path(args.inbox_root)), check_wake, notify)
    if args.reconcile_job:
        print(json.dumps(await service.reconcile_unknown(DOT, args.reconcile_job)), flush=True)
    for _ in range(args.steps):
        try:
            result = await service.run_once(DOT)
        except ChannelBusy:
            result = {"state": "channel-busy"}
        print(json.dumps(result), flush=True)
    if args.reconcile:
        for delivery_id in store.unknown_delivery_ids():
            print(json.dumps(await service.reconcile_delivery(delivery_id, transport)), flush=True)
    if args.deliver:
        while True:
            result = await service.deliver_once(transport)
            print(json.dumps(result), flush=True)
            if result["state"] != "inbox-persisted":
                break
    store.close()


if __name__ == "__main__":
    asyncio.run(main())
