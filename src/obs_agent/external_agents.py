"""Provider-neutral contracts for external OBS agents.

A provider session is not an OBS session. Capabilities and operation results
must describe what the provider actually supports, rather than inventing fork,
interrupt or delivery guarantees on its behalf.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from types import MappingProxyType
from typing import Any, Awaitable, Callable, Mapping, Protocol


class AgentTier(str, Enum):
    """How an agent is integrated with OBS; not a measure of intelligence or trust."""
    NATIVE = "native"              # OBS-managed session: OBS tools, lineage, inbox wake, fork/resume
    TOOL_ENABLED = "tool-enabled"  # external provider that calls OBS-hosted tools through a real tool interface
    CHAT_ONLY = "chat-only"        # reached only through the provider's chat surface


CAPABILITIES = ("send", "wake", "reply", "resume", "fork", "stop", "native_tools", "obs_tools",
                "attachments", "unsolicited_messages")
CAPABILITY_STATES = ("supported", "unsupported", "unknown")


@dataclass(frozen=True)
class CapabilityManifest:
    """Declared, evidence-qualified capabilities. A tier never implies a capability."""
    kind: str
    tier: AgentTier
    capabilities: Mapping[str, str]
    evidence: Mapping[str, str]

    def __post_init__(self) -> None:
        if set(self.capabilities) != set(CAPABILITIES):
            raise ValueError(f"{self.kind}: every capability must be declared exactly once")
        if any(state not in CAPABILITY_STATES for state in self.capabilities.values()):
            raise ValueError(f"{self.kind}: capability states are supported, unsupported or unknown")
        if set(self.evidence) != set(CAPABILITIES):
            raise ValueError(f"{self.kind}: every capability needs its evidence or reason")
        # Daniel 2026-12-10 08:03Z (transcript f009a8a7:9deb5f83): forking is out of the question for
        # external agents, even where the provider offers it natively.
        if self.tier is not AgentTier.NATIVE and self.capabilities["fork"] != "unsupported":
            raise ValueError(f"{self.kind}: external agents never declare fork")
        object.__setattr__(self, "capabilities", MappingProxyType(dict(self.capabilities)))
        object.__setattr__(self, "evidence", MappingProxyType(dict(self.evidence)))

    def supports(self, capability: str) -> bool:
        return self.capabilities[capability] == "supported"


def _manifest(kind: str, tier: AgentTier, **declared: tuple[str, str]) -> CapabilityManifest:
    return CapabilityManifest(kind, tier, {name: value[0] for name, value in declared.items()},
                              {name: value[1] for name, value in declared.items()})


NO_FORK = "external agents never fork (Daniel 2026-12-10 08:03Z)"

MANIFESTS: Mapping[str, CapabilityManifest] = MappingProxyType({
    "obs-native": _manifest(
        "obs-native", AgentTier.NATIVE,
        send=("supported", "SendInboxMessage"), wake=("supported", "inbox wake of an idle route"),
        reply=("supported", "SendInboxMessage back to the sender"), resume=("supported", "AgentTask resume"),
        fork=("supported", "AgentTask fork=true"), stop=("supported", "AgentTaskStop and /stop"),
        native_tools=("supported", "the runtime's own tools"), obs_tools=("supported", "obs-agent MCP tools"),
        attachments=("supported", "Telegram media into the session"),
        unsolicited_messages=("supported", "an agent may message any teammate"),
    ),
    "antigravity": _manifest(
        "antigravity", AgentTier.TOOL_ENABLED,
        send=("supported", "OBS route of an ACP session (acp_client)"),
        wake=("supported", "the same OBS route wakes the ACP session; E2E 20261210T064724Z-e41431"),
        reply=("supported", "SendInboxMessage through agy_mcp, E2E 20261210T080644Z-9c3b8e"),
        resume=("supported", "session/load under the stored id across an OBS restart, E2E 20261210T064724Z-e41431"),
        fork=("unsupported", NO_FORK + "; AgentTask from Antigravity refuses fork (OBS 8532626)"),
        stop=("unknown", "cancel then process stop is implemented (acp_client.interrupt) but /stop is not live-tested"),
        native_tools=("supported", "Antigravity's own read/edit/command tools under OBS permission answers"),
        obs_tools=("supported", "agy_mcp: SendInboxMessage, ReadInbox, search_team, session_lineage, AgentTask*, Cron*"),
        attachments=("unknown", "not tested"),
        unsolicited_messages=("supported", "SendInboxMessage during its own turn"),
    ),
    "antigravity-flash": _manifest(
        "antigravity-flash", AgentTier.CHAT_ONLY,
        send=("supported", "OBS route of the headless agy CLI"),
        wake=("unknown", "an inbox message to an idle Flash route is not tested"),
        reply=("unknown", "it answers in its own topic; a reply to the asking agent is not tested"),
        resume=("unsupported", "session.py refuses resume for the headless CLI"),
        fork=("unsupported", NO_FORK), stop=("unknown", "not tested"),
        native_tools=("unsupported", "reasoning-only route"), obs_tools=("unsupported", "no tool server on this route"),
        attachments=("unknown", "not tested"), unsolicited_messages=("unsupported", "no tools to send with"),
    ),
    "dot": _manifest(
        "dot", AgentTier.CHAT_ONLY,
        send=("supported", "the existing dot-web UI route (one account mutex); never the Telegram receiver"),
        wake=("supported", "a message placed in the one existing Dot thread is the wake"),
        reply=("supported", "collect binds the answer to the owner turn and marker; delivered to the originating job's sender"),
        resume=("supported", "always the one existing thread; there is no new Dot session to create"),
        fork=("unsupported", NO_FORK + "; Dot is a singleton that cannot be spawned"),
        stop=("unknown", "Dot's in-UI stop is not verified"),
        native_tools=("supported", "Dot's own cloud computer, browser and connectors; not OBS-controlled"),
        obs_tools=("unsupported", "no verified MCP bridge; the chat-text tool adapter is not built"),
        attachments=("unknown", "not tested"),
        unsolicited_messages=("unknown", "proactive Dot messages are not routed to OBS"),
    ),
})


@dataclass(frozen=True)
class ProviderIdentity:
    provider: str
    external_id: str


@dataclass(frozen=True)
class AgentBinding:
    identity: ProviderIdentity
    team: str
    agent: str
    session_id: str | None = None
    requested_model: str | None = None
    route_generation: int | None = None
    requested_effort: str | None = None


@dataclass(frozen=True)
class AgentMessage:
    message_id: str
    correlation_id: str
    sender_team: str
    sender_agent: str
    content: str
    continuation_of: str | None = None


@dataclass(frozen=True)
class ProviderEvent:
    kind: str
    message_id: str
    correlation_id: str
    payload: dict[str, Any] = field(default_factory=dict)
    event_id: str | None = None


@dataclass(frozen=True)
class ProviderResult:
    state: str
    payload: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class InboxDelivery:
    delivery_id: str
    message_id: str
    correlation_id: str
    from_team: str
    from_agent: str
    to_team: str
    to_agent: str
    content: str
    created_at: float


class InboxTransport(Protocol):
    async def deliver(self, delivery: InboxDelivery) -> ProviderResult: ...


@dataclass(frozen=True)
class RepairRequest:
    event_id: str
    provider: str
    external_id: str
    message_id: str
    correlation_id: str
    sender_team: str
    sender_agent: str
    details: dict[str, Any]


class RepairTransport(Protocol):
    async def assign(self, request: RepairRequest) -> ProviderResult: ...


@dataclass(frozen=True)
class BudgetCheckRequest:
    team: str
    agent: str
    lifetime_id: str
    request_id: str
    wake_class: str
    provider: str
    model: str | None
    metering: str


@dataclass(frozen=True)
class BudgetDecision:
    state: str
    reason: str
    grant_id: str | None = None
    measurement: float | None = None
    units: str | None = None
    provenance: str | None = None
    policy_version: str | None = None
    verified_at_cap: bool = False


BudgetChecker = Callable[[BudgetCheckRequest], Awaitable[BudgetDecision]]
EventSink = Callable[[ProviderEvent], Awaitable[None]]


class ExternalAgentProvider(Protocol):
    async def capabilities(self, binding: AgentBinding) -> dict[str, str]: ...

    async def create(self, config: dict[str, Any]) -> ProviderResult: ...

    async def attach(self, binding: AgentBinding) -> ProviderResult: ...

    async def resume(self, binding: AgentBinding) -> ProviderResult: ...

    async def send(
        self, binding: AgentBinding, message: AgentMessage, emit: EventSink
    ) -> ProviderResult: ...

    async def collect(
        self, binding: AgentBinding, message: AgentMessage, emit: EventSink
    ) -> ProviderResult: ...

    async def interrupt(self, binding: AgentBinding, message_id: str) -> ProviderResult: ...

    async def invoke(
        self, binding: AgentBinding, operation: str, arguments: dict[str, Any], emit: EventSink
    ) -> ProviderResult: ...
