"""External agents inside the OBS daemon (ops-826.5 milestone 2).

The runtime owns one journal (``external_agent_store``), routes an agent's
``SendInboxMessage`` to an attached external projection (for example ``dot``),
paces the provider worker in the background and hands each reply to the
daemon's own inbox writer. It never creates a provider identity: an
administrator attaches one (``python -m obs_agent.external_agent_admin``), and
without a journal file the runtime is off.
"""
from __future__ import annotations

import asyncio
import logging
import os
import sqlite3
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Awaitable, Callable

from obs_agent.external_agent_service import ExternalAgentService
from obs_agent.external_agent_store import (
    ChannelBusy, ExternalAgentError, ExternalAgentStore, IdentityConflict, StateConflict,
)
from obs_agent.external_agents import MANIFESTS, AgentBinding, AgentMessage, InboxDelivery, ProviderIdentity, ProviderResult

logger = logging.getLogger(__name__)

JOURNAL_ENV = "OBS_EXTERNAL_AGENTS_JOURNAL"
DEFAULT_JOURNAL = Path("/workspace/runtime/state/external-agents/journal.sqlite")
MAX_CONTENT = 60_000

Deliver = Callable[[InboxDelivery], Awaitable[ProviderResult]]
Contains = Callable[[InboxDelivery], Awaitable[bool]]


def journal_path() -> Path:
    return Path(os.environ.get(JOURNAL_ENV) or DEFAULT_JOURNAL)


def daemon_journal() -> Path | None:
    """The journal this daemon may run, or None.

    The default journal drives the real Dot UI, so only the production daemon (started by
    deploy/obs-telegram-prod-wrapper.sh, which sets OBS_KILLSWITCH_SENTINEL) uses it; any other
    daemon (live-test lanes, E2E, a test bot) runs external agents only when its launcher names a
    journal explicitly.
    """
    if os.environ.get(JOURNAL_ENV):
        return Path(os.environ[JOURNAL_ENV])
    return DEFAULT_JOURNAL if os.environ.get("OBS_KILLSWITCH_SENTINEL") else None


def default_providers(journal: Path) -> dict[str, Any]:
    from obs_agent.dot_provider import DotProvider

    return {"dot": DotProvider(state_root=journal.parent / "dot", owner="obs-dot")}


@dataclass
class _Pace:
    due: float = 0.0
    busy_streak: int = 0
    busy_warned: bool = False
    next_reconcile: float = 0.0


@dataclass
class ExternalAgentRuntime:
    store: ExternalAgentStore
    providers: dict[str, Any]
    deliver: Deliver
    contains: Contains
    tick: float = 10.0  # idle check interval
    poll: float = 30.0  # between collects while a provider turn is open
    max_backoff: float = 600.0  # longest wait while the provider is busy with someone else's work
    busy_warn_after: int = 20
    reconcile_every: float = 300.0
    clock: Callable[[], float] = time.monotonic
    _pace: dict[ProviderIdentity, _Pace] = field(default_factory=dict)
    _task: asyncio.Task | None = None

    @classmethod
    def from_environment(cls, deliver: Deliver, contains: Contains) -> "ExternalAgentRuntime | None":
        journal = daemon_journal()
        if journal is None or not journal.exists():
            return None
        store = ExternalAgentStore(journal)
        return cls(store, default_providers(journal), deliver, contains)

    @property
    def service(self) -> ExternalAgentService:
        return ExternalAgentService(self.store, self.providers)

    # --- routing (called from the SendInboxMessage tool) -------------------------------------

    def route(self, team_name: str, recipient: str) -> AgentBinding | None:
        try:
            return self.store.route(team_name, recipient)
        except Exception:
            logger.warning("external agent route lookup failed", exc_info=True)
            return None

    def enqueue(self, binding: AgentBinding, *, sender_team: str, sender_agent: str, content: str) -> dict[str, Any]:
        """Accept one message for the external agent; ``delivered`` stays false until it is in the provider's UI."""
        if len(content) > MAX_CONTENT:
            return {"success": False, "delivered": False, "outcome": "rejected",
                    "reason": f"message longer than {MAX_CONTENT} characters"}
        message_id = "ext-" + uuid.uuid4().hex
        message = AgentMessage(message_id, "corr-" + message_id[4:], sender_team, sender_agent, content)
        grant = self.store.team_grant(binding, sender_team)
        if grant is None:
            return {"success": False, "delivered": False, "outcome": "rejected",
                    "reason": f"team {sender_team} has no grant to message {binding.agent}"}
        try:
            self.store.enqueue(binding.identity, message, expected_binding=binding, expected_grant=grant)
        except (ExternalAgentError, sqlite3.Error) as exc:
            return {"success": False, "delivered": False, "outcome": "rejected", "reason": str(exc)}
        pace = self._pace.setdefault(binding.identity, _Pace())
        if pace.busy_streak == 0:  # while the provider is busy with another turn, keep backing off
            pace.due = 0.0
        self.wake()
        manifest = MANIFESTS.get(binding.identity.provider)
        return {"success": True, "delivered": False, "outcome": "queued", "message_id": message_id,
                "correlation_id": message.correlation_id, "team_name": binding.team, "recipient": binding.agent,
                "tier": manifest.tier.value if manifest else "unknown",
                "note": (f"{binding.agent} is an external agent. Your message is queued for it; its reply arrives "
                         f"in your inbox from {binding.agent}, usually within minutes; you do not need to poll. If you are idle long enough to go cold, it waits unread in your inbox instead of waking you.")}

    def directory(self, sender_team: str) -> list[dict[str, Any]]:
        """External agents this team may message, with their tier and declared capabilities."""
        out = []
        for binding in self.store.attached_bindings():
            if self.store.team_grant(binding, sender_team) is None:
                continue
            manifest = MANIFESTS.get(binding.identity.provider)
            out.append({"agent_name": binding.agent, "team_name": binding.team, "provider": binding.identity.provider,
                        "tier": manifest.tier.value if manifest else "unknown",
                        "capabilities": dict(manifest.capabilities) if manifest else {},
                        "send": f'SendInboxMessage(team_name="{binding.team}", recipient="{binding.agent}", content=...)'})
        return out

    # --- background worker ----------------------------------------------------------------------

    def wake(self) -> None:
        event = getattr(self, "_wake_event", None)
        if event is not None:
            event.set()

    def start(self) -> None:
        if self._task is None or self._task.done():
            self._wake_event = asyncio.Event()
            self._task = asyncio.create_task(self.run_forever(), name="external-agents")

    async def stop(self) -> None:
        task, self._task = self._task, None
        if task is not None:
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass
        self.store.close()

    async def run_forever(self) -> None:
        while True:
            try:
                await self.step()
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.warning("external agent step failed", exc_info=True)
            self._wake_event.clear()
            try:
                await asyncio.wait_for(self._wake_event.wait(), timeout=self.tick)
            except asyncio.TimeoutError:
                pass

    async def step(self) -> list[dict[str, Any]]:
        """One bounded pass: reconcile, advance each due provider channel once, then deliver replies."""
        results: list[dict[str, Any]] = []
        now = self.clock()
        service = self.service
        for identity in self.store.runnable_identities():
            if identity.provider not in self.providers:
                continue
            try:
                await self._advance(identity, now, service, results)
            except asyncio.CancelledError:
                raise
            except Exception:
                # One poisoned job must not stop other providers or the delivery of finished replies.
                logger.warning("external agent %s/%s step failed", identity.provider, identity.external_id, exc_info=True)
                self._pace.setdefault(identity, _Pace()).due = now + self.tick
        results.extend(await self._deliver_all())
        return results

    async def _advance(self, identity: ProviderIdentity, now: float, service: ExternalAgentService,
                       results: list[dict[str, Any]]) -> None:
        pace = self._pace.setdefault(identity, _Pace())
        if now >= pace.next_reconcile:
            pace.next_reconcile = now + self.reconcile_every
            for message_id in self.store.unknown_jobs(identity):
                try:
                    outcome = await service.reconcile_unknown(identity, message_id)
                except (ChannelBusy, StateConflict):
                    continue
                results.append(outcome)
                if outcome["state"] != "send-unknown":
                    logger.info("external agent job %s reconciled: %s", message_id, outcome["state"])
        if now < pace.due:
            return
        try:
            outcome = await service.run_once(identity)
        except ChannelBusy:
            outcome = {"state": "channel-busy"}
        results.append(outcome)
        self._schedule(identity, pace, outcome, now)

    def _schedule(self, identity: ProviderIdentity, pace: _Pace, outcome: dict[str, Any], now: float) -> None:
        state = outcome.get("state")
        if state == "busy":
            pace.busy_streak += 1
            pace.due = now + min(self.max_backoff, self.tick * (2 ** min(pace.busy_streak, 10)))
            if pace.busy_streak >= self.busy_warn_after and not pace.busy_warned:
                pace.busy_warned = True
                logger.warning("external agent %s/%s still busy after %d tries; job %s stays queued",
                               identity.provider, identity.external_id, pace.busy_streak, outcome.get("message_id"))
            return
        pace.busy_streak, pace.busy_warned = 0, False
        if state == "accepted":
            pace.due = now + self.poll
        elif state in {"completed", "failed-before-send", "failed", "interrupted", "acknowledged"}:
            pace.due = now  # the next queued job may go at once
        else:
            pace.due = now + self.tick

    async def _deliver_all(self) -> list[dict[str, Any]]:
        results = []
        # A delivery left unknown by a crash is checked against the inbox: found means done, absent means
        # it was never written (this daemon is the only writer), so it is queued again.
        for delivery_id in self.store.unknown_delivery_ids():
            row = self.store.delivery(delivery_id)
            delivery = InboxDelivery(**{key: row[key] for key in InboxDelivery.__dataclass_fields__})
            try:
                present = await self.contains(delivery)
            except Exception:
                logger.warning("external agent delivery check failed for %s", delivery_id, exc_info=True)
                continue
            self.store.finish_delivery(delivery_id, outcome="persisted" if present else "failed-before-write")
        service = self.service
        for _ in range(100):
            outcome = await service.deliver_once(_Transport(self.deliver))
            if outcome["state"] == "idle-or-blocked":
                break
            results.append(outcome)
            if outcome["state"] != "inbox-persisted":
                break
        return results


@dataclass
class _Transport:
    deliver_fn: Deliver

    async def deliver(self, delivery: InboxDelivery) -> ProviderResult:
        return await self.deliver_fn(delivery)
