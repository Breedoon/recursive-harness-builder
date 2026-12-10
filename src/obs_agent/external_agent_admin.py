"""Administer external agents in OBS (ops-826.5): attach Dot, grant teams, inspect and repair jobs.

    python -m obs_agent.external_agent_admin attach-dot --team TEAM [--agent dot] [--grant TEAM|*]...
    python -m obs_agent.external_agent_admin grant --team TEAM --agent dot --sender-team TEAM|* [--revoke]
    python -m obs_agent.external_agent_admin detach --provider dot --team TEAM --agent dot
    python -m obs_agent.external_agent_admin status [--limit N]
    python -m obs_agent.external_agent_admin cancel MESSAGE_ID
    python -m obs_agent.external_agent_admin reconcile MESSAGE_ID

The daemon starts its worker only when the journal exists, so attach before the OBS restart that
should pick it up. Status never prints message text.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import sys

from obs_agent import external_agent_runtime
from obs_agent.external_agent_runtime import journal_path
from obs_agent.external_agent_service import ExternalAgentService
from obs_agent.external_agent_store import ExternalAgentStore
from obs_agent.external_agents import AgentBinding, ProviderIdentity

DOT = ProviderIdentity("dot", "singleton")


def _binding(store: ExternalAgentStore, team: str, agent: str) -> AgentBinding:
    binding = store.route(team, agent)
    if binding is None:
        raise SystemExit(f"no attached external agent {agent} in team {team}")
    return binding


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="obs_agent.external_agent_admin")
    sub = parser.add_subparsers(dest="command", required=True)
    attach = sub.add_parser("attach-dot")
    attach.add_argument("--team", required=True)
    attach.add_argument("--agent", default="dot")
    attach.add_argument("--grant", action="append", default=[], help="sender team, or * for every team")
    grant = sub.add_parser("grant")
    grant.add_argument("--team", required=True)
    grant.add_argument("--agent", default="dot")
    grant.add_argument("--sender-team", required=True)
    grant.add_argument("--revoke", action="store_true")
    detach = sub.add_parser("detach")
    detach.add_argument("--provider", default="dot")
    detach.add_argument("--team", required=True)
    detach.add_argument("--agent", default="dot")
    status = sub.add_parser("status")
    status.add_argument("--limit", type=int, default=20)
    cancel = sub.add_parser("cancel")
    cancel.add_argument("message_id")
    reconcile = sub.add_parser("reconcile")
    reconcile.add_argument("message_id")
    args = parser.parse_args(argv)

    journal = journal_path()
    if args.command != "attach-dot" and not journal.exists():
        raise SystemExit(f"no external-agent journal at {journal}; run attach-dot first")
    store = ExternalAgentStore(journal)
    try:
        if args.command == "attach-dot":
            store.register_provider("dot", singleton=True)
            store.attach(AgentBinding(DOT, args.team, args.agent))
            binding = _binding(store, args.team, args.agent)
            for sender_team in args.grant or [args.team]:
                store.set_team_grant(binding, sender_team, active=True)
            print(json.dumps({"journal": str(journal), "attached": [args.team, args.agent],
                              "granted": args.grant or [args.team]}))
        elif args.command == "grant":
            store.set_team_grant(_binding(store, args.team, args.agent), args.sender_team, active=not args.revoke)
            print(json.dumps({"team": args.team, "agent": args.agent, "sender_team": args.sender_team,
                              "active": not args.revoke}))
        elif args.command == "detach":
            store.detach(ProviderIdentity(args.provider, "singleton" if args.provider == "dot" else args.agent),
                         team=args.team, agent=args.agent)
            print(json.dumps({"detached": [args.team, args.agent]}))
        elif args.command == "status":
            grants = [dict(row) for row in store.db.execute(
                "SELECT provider,team,agent,sender_team,active FROM external_team_grants ORDER BY team,agent,sender_team")]
            print(json.dumps({"journal": str(journal),
                              "attached": [{"provider": b.identity.provider, "team": b.team, "agent": b.agent}
                                           for b in store.attached_bindings()],
                              "grants": grants, "jobs": store.jobs(limit=args.limit),
                              "undelivered": [dict(row) for row in store.db.execute(
                                  "SELECT delivery_id,to_team,to_agent,state FROM deliveries WHERE state<>'persisted'")]},
                             indent=2))
        elif args.command == "cancel":
            job = store.job(args.message_id)
            if not job:
                raise SystemExit("no such job")
            with store.channel(ProviderIdentity(job["provider"], job["external_id"])) as lease:
                store.cancel_queued(lease, args.message_id)
            print(json.dumps({"cancelled-before-send": args.message_id}))
        elif args.command == "reconcile":
            job = store.job(args.message_id)
            if not job:
                raise SystemExit("no such job")
            service = ExternalAgentService(store, external_agent_runtime.default_providers(journal))
            print(json.dumps(asyncio.run(service.reconcile_unknown(
                ProviderIdentity(job["provider"], job["external_id"]), args.message_id))))
    finally:
        store.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
