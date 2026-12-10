"""One bounded external-agent worker step over a provider-neutral interface.

The caller schedules steps and controls pacing. This module does not start a
service, wake an OBS agent or claim that a stored answer reached an inbox.
"""
from __future__ import annotations

import asyncio
import json
from contextlib import ExitStack
from datetime import datetime, timezone
from typing import Any

from obs_agent.external_agents import (
    AgentBinding, AgentMessage, BudgetChecker, BudgetCheckRequest, BudgetDecision,
    ExternalAgentProvider, InboxDelivery, InboxTransport, ProviderEvent, ProviderIdentity, ProviderResult,
    RepairRequest, RepairTransport,
)
from obs_agent.external_agent_store import ExternalAgentStore, IdentityConflict, StateConflict
from obs_agent.inbox_file import append_external_once, external_inbox_contains


class NativeInboxTransport:
    def __init__(self, path_for, check_wake, notify):
        self.path_for = path_for
        self.check_wake = check_wake
        self.notify = notify

    @staticmethod
    def _message(delivery: InboxDelivery) -> dict:
        return {"from": delivery.from_agent, "from_team": delivery.from_team, "text": delivery.content,
                "summary": "", "timestamp": datetime.fromtimestamp(delivery.created_at, timezone.utc).isoformat().replace("+00:00", "Z"),
                "read": False, "message_id": delivery.message_id, "correlation_id": delivery.correlation_id}

    async def contains(self, delivery: InboxDelivery) -> bool:
        path = self.path_for(delivery.to_team, delivery.to_agent)
        return await asyncio.to_thread(external_inbox_contains, path, delivery.delivery_id, self._message(delivery))

    async def deliver(self, delivery: InboxDelivery) -> ProviderResult:
        path = self.path_for(delivery.to_team, delivery.to_agent)
        created = await asyncio.to_thread(append_external_once, path, delivery.delivery_id, self._message(delivery))
        if not created:
            return ProviderResult("persisted", {"inbox_persisted": True, "wake_state": "unknown"})
        try:
            status = await self.check_wake({"team_name": delivery.to_team, "recipient": delivery.to_agent,
                                            "allow_cold_wake": False})
            if not isinstance(status, dict):
                wake = "unknown"
            elif status.get("cold"):
                wake = "cold"
            elif not status.get("deliverable"):
                wake = "failed"
            else:
                result = await self.notify({"team_name": delivery.to_team, "recipient": delivery.to_agent,
                                            "sender": delivery.from_agent, "sender_team": delivery.from_team,
                                            "content": delivery.content, "summary": "", "_direct_send": True})
                wake = "failed" if isinstance(result, dict) and result.get("delivered") is False else "unknown"
        except Exception:
            wake = "unknown"
        return ProviderResult("persisted", {"inbox_persisted": True, "wake_state": wake})


class ExternalAgentService:
    def __init__(self, store: ExternalAgentStore, providers: dict[str, ExternalAgentProvider], *,
                 budget_checker: BudgetChecker | None = None, metering: dict[str, str] | None = None):
        self.store = store
        self.providers = providers
        self.budget_checker = budget_checker
        self.metering = metering or {}

    def _record_repair(self, message: AgentMessage, phase: str, code: str) -> None:
        self.store.record_event(message.message_id, event_id=f"runtime-error:{message.message_id}:{phase}",
            correlation_id=message.correlation_id, kind="provider.error",
            payload={"code": code, "phase": phase, "retryable": False})

    async def assign_repair_once(self, transport: RepairTransport) -> dict[str, Any]:
        row = self.store.begin_next_repair()
        if row is None:
            return {"state": "idle-or-blocked"}
        request = RepairRequest(row["event_id"], row["provider"], row["external_id"], row["message_id"],
                                row["correlation_id"], row["sender_team"], row["sender_agent"], json.loads(row["payload"]))
        try:
            result = await transport.assign(request)
        except Exception as exc:
            return {"state": "assignment-unknown", "event_id": request.event_id, "error_type": type(exc).__name__}
        if isinstance(result, ProviderResult) and result.state == "assigned" and isinstance(result.payload.get("agent"), str) and result.payload["agent"]:
            self.store.finish_repair_assignment(request.event_id, result.payload["agent"])
            return {"state": "assigned", "event_id": request.event_id, "agent": result.payload["agent"]}
        return {"state": "assignment-unknown", "event_id": request.event_id}

    async def deliver_once(self, transport: InboxTransport) -> dict[str, Any]:
        row = self.store.begin_next_delivery()
        if row is None:
            return {"state": "idle-or-blocked"}
        delivery = InboxDelivery(**{key: row[key] for key in InboxDelivery.__dataclass_fields__})
        try:
            result = await transport.deliver(delivery)
        except Exception as exc:
            return {"state": "delivery-unknown", "delivery_id": delivery.delivery_id, "error_type": type(exc).__name__}
        if isinstance(result, ProviderResult) and result.state == "persisted" and result.payload.get("inbox_persisted") is True:
            wake = result.payload.get("wake_state", "unknown")
            if wake not in {"woken", "queued-for-active", "cold", "failed", "unknown"}:
                wake = "unknown"
            self.store.finish_delivery(delivery.delivery_id, outcome="persisted", wake_state=wake)
            return {"state": "inbox-persisted", "wake_state": wake, "delivery_id": delivery.delivery_id}
        if isinstance(result, ProviderResult) and result.state == "failed-before-write":
            self.store.finish_delivery(delivery.delivery_id, outcome="failed-before-write")
            return {"state": "delivery-retryable", "delivery_id": delivery.delivery_id}
        return {"state": "delivery-unknown", "delivery_id": delivery.delivery_id}

    async def reconcile_delivery(self, delivery_id: str, transport: NativeInboxTransport) -> dict[str, Any]:
        row = self.store.delivery(delivery_id)
        if row is None or row["state"] != "unknown":
            raise StateConflict("delivery is not awaiting reconciliation")
        delivery = InboxDelivery(**{key: row[key] for key in InboxDelivery.__dataclass_fields__})
        try:
            present = await transport.contains(delivery)
        except Exception as exc:
            return {"state": "delivery-unknown", "delivery_id": delivery_id, "error_type": type(exc).__name__}
        if not present:
            return {"state": "delivery-unknown", "delivery_id": delivery_id}
        self.store.finish_delivery(delivery_id, outcome="persisted", wake_state="unknown")
        return {"state": "inbox-persisted", "wake_state": "unknown", "delivery_id": delivery_id}

    async def respond_permission(self, identity: ProviderIdentity, message_id: str, request_id: str,
                                 option_id: str, *, sender_team: str, sender_agent: str) -> dict[str, Any]:
        job = self.store.job(message_id)
        binding = self.store.route(job["recipient_team"], job["recipient_agent"]) if job else None
        if (not job or not binding or binding.identity != identity or
                (job["provider"], job["external_id"]) != (identity.provider, identity.external_id)):
            raise StateConflict("permission does not match an attached provider job")
        with self.store.grant_fence(binding):
            return await self._respond_permission_fenced(identity, binding, job, message_id, request_id, option_id,
                                                         sender_team=sender_team, sender_agent=sender_agent)

    async def _respond_permission_fenced(self, identity, binding, job, message_id, request_id, option_id, *, sender_team, sender_agent):
        created, state = self.store.begin_permission_response(message_id, request_id, option_id,
            sender_team=sender_team, sender_agent=sender_agent)
        if not created:
            return {"state": state, "request_id": request_id, "replayed": True}

        async def emit(event: ProviderEvent) -> None:
            if event.message_id != message_id or event.correlation_id != job["correlation_id"] or not event.event_id:
                raise StateConflict("provider event is not bound to this message")
            self.store.record_event(message_id, event_id=event.event_id, correlation_id=event.correlation_id,
                                    kind=event.kind, payload=event.payload)
        try:
            result = await self.providers[identity.provider].invoke(binding, "permission.respond",
                {"request_id": request_id, "option_id": option_id}, emit)
        except Exception as exc:
            return {"state": "unknown", "request_id": request_id, "error_type": type(exc).__name__}
        if isinstance(result, ProviderResult) and result.state in {"completed", "unsupported"}:
            self.store.finish_permission_response(request_id, state=result.state)
            return {"state": result.state, "request_id": request_id}
        return {"state": "unknown", "request_id": request_id}

    async def reconcile_unknown(self, identity: ProviderIdentity, message_id: str) -> dict[str, Any]:
        """Resolve one send-unknown job from the provider's own evidence of that turn; never resend it.

        Only a verified, correlated answer completes the job (queueing its reply to the original sender);
        anything else leaves it send-unknown for a person or repair agent.
        """
        provider = self.providers[identity.provider]
        with self.store.channel(identity) as lease:
            row = self.store.job(message_id)
            if not row or (row["provider"], row["external_id"]) != (identity.provider, identity.external_id) or row["state"] != "send-unknown":
                raise StateConflict("job is not an uncertain turn on this provider")
            physical = self.store.physical_binding(identity)
            binding = AgentBinding(identity, row["recipient_team"], row["recipient_agent"], physical.session_id,
                                   physical.requested_model, row["route_generation"], physical.requested_effort)
            message = AgentMessage(row["message_id"], row["correlation_id"], row["sender_team"],
                                   row["sender_agent"], row["content"], row["continuation_of"])

            async def emit(event: ProviderEvent) -> None:
                if event.message_id != message.message_id or event.correlation_id != message.correlation_id or not event.event_id:
                    raise StateConflict("provider event is not bound to this message")
                self.store.record_event(event.message_id, event_id=event.event_id,
                    correlation_id=event.correlation_id, kind=event.kind, payload=event.payload)
            try:
                result = await provider.collect(binding, message, emit)
            except Exception as exc:
                return {"state": "send-unknown", "message_id": message_id, "error_type": type(exc).__name__}
            if isinstance(result, ProviderResult) and result.state == "completed":
                self.store.transition(lease, message_id, expected="send-unknown", target="completed",
                                      result=json.dumps(result.payload, ensure_ascii=False, sort_keys=True))
                return {"state": "completed", "message_id": message_id, "reconciled": True}
            return {"state": "send-unknown", "message_id": message_id,
                    "provider_state": getattr(result, "state", None), "reason": getattr(result, "payload", {}).get("reason")}

    async def run_once(self, identity: ProviderIdentity) -> dict[str, Any]:
        provider = self.providers[identity.provider]
        with self.store.channel(identity) as lease, ExitStack() as stack:
            self.store.recover_uncertain_sends(lease)
            binding = self.store.physical_binding(identity)
            if binding is None:
                return {"state": "unknown-identity"}
            action = self.store.next_action(lease)
            if action is None:
                return {"state": "idle-or-blocked"}
            operation, row = action
            binding = AgentBinding(identity, row["recipient_team"], row["recipient_agent"],
                                   binding.session_id, binding.requested_model, row["route_generation"], binding.requested_effort)
            message = AgentMessage(
                row["message_id"], row["correlation_id"], row["sender_team"],
                row["sender_agent"], row["content"], row["continuation_of"],
            )
            budget_state = "not-applicable"
            if operation == "send":
                budget_state = "unknown"
                if self.budget_checker:
                    request = BudgetCheckRequest(binding.team, binding.agent, binding.session_id or identity.external_id,
                        message.message_id, "message", identity.provider, binding.requested_model,
                        self.metering.get(identity.provider, "unknown"))
                    try:
                        decision = await self.budget_checker(request)
                    except Exception:
                        decision = BudgetDecision("unknown", "checker-error")
                    if isinstance(decision, BudgetDecision):
                        if decision.state == "deny" and decision.verified_at_cap:
                            return {"state": "budget-denied", "message_id": message.message_id,
                                    "reason": decision.reason, "grant_id": decision.grant_id}
                        if decision.state == "allow":
                            budget_state = "allow"
                try:
                    fence = getattr(provider, "send_authorization_fence", None)
                    if fence is not None:
                        stack.enter_context(fence(self.store, binding))
                    self.store.begin_send(lease, message.message_id)
                except IdentityConflict:
                    self._record_repair(message, "admission", "identity-or-grant-changed")
                    return {"state": "admission-blocked", "message_id": message.message_id, "budget_state": budget_state}

            async def emit(event: ProviderEvent) -> None:
                if event.message_id != message.message_id or event.correlation_id != message.correlation_id or not event.event_id:
                    raise StateConflict("provider event is not bound to this message")
                self.store.record_event(event.message_id, event_id=event.event_id,
                    correlation_id=event.correlation_id, kind=event.kind, payload=event.payload)

            if operation == "acknowledge":
                token = self.store.begin_acknowledgement(lease, message.message_id)
                try:
                    acknowledgement = await provider.invoke(binding, "acknowledge_result",
                        {"message_id": message.message_id, "token": token}, emit)
                except Exception as exc:
                    self._record_repair(message, operation, type(exc).__name__)
                    return {"state": "acknowledgement-unknown", "message_id": message.message_id, "error_type": type(exc).__name__}
                if isinstance(acknowledgement, ProviderResult) and acknowledgement.state in {"completed", "already-completed"}:
                    self.store.finish_acknowledgement(lease, message.message_id)
                    return {"state": "acknowledged", "message_id": message.message_id}
                self._record_repair(message, operation, "acknowledgement-unknown")
                return {"state": "acknowledgement-unknown", "message_id": message.message_id}

            try:
                result = await (provider.send(binding, message, emit) if operation == "send"
                                else provider.collect(binding, message, emit))
            except asyncio.CancelledError:
                self.store.transition(lease, message.message_id, expected="sending" if operation == "send" else "accepted", target="send-unknown")
                self._record_repair(message, operation, "interrupted-uncertain")
                raise
            except Exception as exc:
                self.store.transition(lease, message.message_id, expected="sending" if operation == "send" else "accepted", target="send-unknown")
                self._record_repair(message, operation, type(exc).__name__)
                return {"state": "send-unknown", "message_id": message.message_id, "error_type": type(exc).__name__, "budget_state": budget_state}
            if not isinstance(result, ProviderResult):
                self.store.transition(lease, message.message_id, expected="sending" if operation == "send" else "accepted", target="send-unknown")
                self._record_repair(message, operation, "invalid-provider-result")
                return {"state": "send-unknown", "message_id": message.message_id, "budget_state": budget_state}
            try:
                outcome = self._record_result(lease, row, operation, result)
                if outcome["state"] in {"send-unknown", "failed-before-send", "failed"}:
                    self._record_repair(message, operation, outcome["state"])
                outcome["budget_state"] = budget_state
                return outcome
            except (TypeError, ValueError, StateConflict) as exc:
                current = self.store.job(message.message_id)
                if current and current["state"] in {"sending", "accepted"}:
                    self.store.transition(lease, message.message_id, expected=current["state"], target="send-unknown")
                self._record_repair(message, operation, type(exc).__name__)
                return {"state": "send-unknown", "message_id": message.message_id, "error_type": type(exc).__name__, "budget_state": budget_state}

    def _record_result(self, lease, row: dict, operation: str, result: ProviderResult) -> dict[str, Any]:
        message_id = row["message_id"]
        encoded = json.dumps(result.payload, ensure_ascii=False, sort_keys=True)
        state = result.state
        if operation == "collect" and state in {"pending", "accepted"}:
            return {"state": "accepted", "message_id": message_id}
        allowed = {"accepted", "awaiting-input", "completed", "interrupted", "failed"}
        if operation == "send" and state == "busy":
            self.store.transition(lease, message_id, expected="sending", target="queued")
            return {"state": "busy", "message_id": message_id}
        if operation == "send" and state == "failed-before-send":
            self.store.transition(lease, message_id, expected="sending", target=state, result=encoded)
        elif state in allowed:
            if operation == "send" and row["continuation_of"]:
                self.store.accept_continuation(lease, message_id, outcome=state, result=encoded)
            elif operation == "collect" and state == "accepted":
                pass
            else:
                self.store.transition(lease, message_id, expected="sending" if operation == "send" else "accepted", target=state, result=encoded)
        else:
            self.store.transition(lease, message_id, expected="sending" if operation == "send" else "accepted", target="send-unknown", result=encoded)
            state = "send-unknown"
        return {"state": state, "message_id": message_id}
