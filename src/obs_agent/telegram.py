"""Telegram bot for OBS Agent.

Receives messages from Telegram, processes them through ConversationRunner,
and sends chronological per-turn updates. Key behavior:
- FragmentBuffer batches rapid same-user messages and reassembles Telegram auto-split long user text
- Per-turn flush: text + status events are interleaved in arrival order
- Per-chat lock serialization (keeps replies ordered within a chat)
- Background queue poller auto-delivers queued results every 3 seconds
- Final idle context summary is sent with notification enabled once the queue is empty
"""

from __future__ import annotations

import asyncio
import contextvars
import hashlib
import html
import json
import logging
import os
import signal
import random
import re
import shlex
import time
import uuid
import weakref
from dataclasses import dataclass, field, replace as _dc_replace
from datetime import datetime, timedelta, timezone
from html.parser import HTMLParser
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, Awaitable, Callable
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

try:
    from croniter import croniter
except Exception:  # pragma: no cover - optional import error surfaced on cron create
    croniter = None

from telegram import Bot, MessageEntity, Update, User
from telegram.constants import ChatAction, ParseMode
from telegram.error import BadRequest, Conflict, Forbidden, NetworkError, RetryAfter, TelegramError, TimedOut
from telegram.ext import Application, ApplicationHandlerStop, CommandHandler, ContextTypes, MessageHandler, TypeHandler, filters
from telegram.request import HTTPXRequest

from obs_agent import token_savings
from obs_agent.context_stats import (
    build_context_snapshot,
    format_context_snapshot_compact,
)
from obs_agent.config import (
    alias_for_line,
    is_floating_alias,
    model_line,
    model_request,
    normalize_model_for_claude_code,
    parse_context_suffix,
    resolve_model,
    split_context_suffix,
)
from obs_agent import event_tap as _event_tap
from obs_agent.events import StatusEvent
from obs_agent.hooks import HookState
from obs_agent import core_door, core_rollout, core_runner
from obs_agent.context_jsonl import committed_lines, find_session_jsonl, session_jsonl_has_conversation
from obs_agent.jsonl_health import (
    JsonlSessionHealth,
    futile_refusal_streak,
    is_stale_session_head,
    record_refusal_streak,
    resolve_safe_jsonl_target,
)
from obs_agent.jsonl_fork import fork_session_jsonl, resolve_session_source
from obs_agent import maintenance_restart as _maint
from obs_agent.lineage import (
    AgentIdentity,
    ConversationBranch,
    agent_name_for_lineage,
    build_obs_bootstrap_xml,
    find_latest_obs_bootstrap_for_session,
    format_root_display_name,
    normalize_lineage_name,
    parse_obs_bootstrap_xml,
    root_team_key_for_lineage,
    slugify_projection_label,
)
from obs_agent.queueing import QueuedMessage, coerce_queued_message, first_routing_group
from obs_agent import update_table as _updates
from obs_agent.runner import ConversationRunner, DoneEvent, ResponseEndEvent, TextEvent, TurnEndEvent
from obs_agent.session import SessionConnectStopped, SessionManager
from obs_agent import session as _session_mod
from obs_agent.session_info import (
    SessionViewContext, build_session_info, format_session_info_lines, session_context_window,
)
from obs_agent.telegram_format import MAX_MESSAGE_LENGTH, md_to_telegram_html, split_message, pack_html
from obs_agent.telegram_outbox import Outbox, WrongTopic
from obs_agent import schedule_scope as _schedule_scope
from obs_agent import cache_readiness as _cache_readiness
from obs_agent import cache_gate as _cache_gate
from obs_agent import freeze_guard as _freeze_guard
from obs_agent import credit_limit as _credit_limit
from obs_agent import fork_model as _fork_model
from obs_agent import fleet_health as _fleet_health
from obs_agent import held_texts
from obs_agent import r38_gate as _r38
from obs_agent import r38_title as _r38_title
from obs_agent.telegram_ingest import (
    LONG_VOICE_SECONDS, NormalizedInbound, TelegramInboundNormalizer, voice_seconds,
)
from obs_agent.telegram_state_store import TelegramStateStore
from obs_agent.telegram_userbot import TelegramUserbotProvisioner

if TYPE_CHECKING:
    from obs_agent.config import OBSConfig

logger = logging.getLogger("obs_agent.telegram")


class _VisibleMentions(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.hidden_depth = 0
        self.link_depth = 0
        self.visible = []
        self.user_ids = set()

    def handle_starttag(self, tag, attrs):
        if tag in {"code", "pre"}:
            self.hidden_depth += 1
        elif tag == "a":
            if not self.hidden_depth:
                href = dict(attrs).get("href", "") or ""
                match = re.fullmatch(r"tg://user\?id=(\d+)", href, re.IGNORECASE)
                if match:
                    self.user_ids.add(int(match.group(1)))
            self.link_depth += 1

    def handle_endtag(self, tag):
        if tag in {"code", "pre"} and self.hidden_depth:
            self.hidden_depth -= 1
        elif tag == "a" and self.link_depth:
            self.link_depth -= 1

    def handle_data(self, data):
        if not self.hidden_depth and not self.link_depth:
            self.visible.append(data)


def _visible_mentions(text: str, *, is_html: bool) -> tuple[set[str], set[int]]:
    parser = _VisibleMentions()
    if is_html:
        parser.feed(text)
        visible = "".join(parser.visible)
        user_ids = parser.user_ids
    else:
        visible, user_ids = text, set()
    # URL paths and email addresses are not Telegram username mentions.
    visible = re.sub(r"\b(?:https?://|www\.)\S+", " ", visible, flags=re.IGNORECASE)
    names = {name.casefold() for name in re.findall(r"(?<![\w@])@([A-Za-z0-9_]{5,32})\b", visible)}
    return names, user_ids

_MENTION_CANDIDATE = re.compile(r"(?<![\w@])@([A-Za-z0-9_]{5,32})\b")
_TEXT_MENTION_LINK = re.compile(r'<a\s+href="tg://user\?id=(\d+)"\s*>(.*?)</a>', re.IGNORECASE | re.DOTALL)


def _redact_mentions(text: str, *, names: set[str], digests: set[str], user_ids: set[int], is_html: bool) -> str:
    """obs-143: keep a person's handle readable but stop it notifying them.

    A fullwidth at sign keeps the length unchanged (the text is already packed
    to Telegram's limit) and is not parsed as a mention. Only text outside HTML
    tags changes, so links and attributes survive. Names are matched by value
    or by the stored digest, so no handle is ever written in code or config.
    """
    def name(match):
        word = match[1].casefold()
        if word in names or hashlib.sha256(word.encode()).hexdigest() in digests:
            return "\uff20" + match[1]
        return match[0]

    if not is_html:
        return _MENTION_CANDIDATE.sub(name, text)
    text = _TEXT_MENTION_LINK.sub(lambda m: m[2] if int(m[1]) in user_ids else m[0], text)
    parts = re.split(r"(<[^>]*>)", text)
    return "".join(p if p.startswith("<") else _MENTION_CANDIDATE.sub(name, p) for p in parts)


_TRANSPORT_BASE_CHAT_INTERVAL_SECONDS = 0.35
_TRANSPORT_MAX_CHAT_INTERVAL_SECONDS = 5.0
_TYPING_ACTION_INTERVAL_SECONDS = 4.0

# Inbound batching quiet period. Hold delivery until no new same-chat/user
# message arrives within this window so forwarded multi-message batches are
# injected together.
_FRAGMENT_MAX_GAP_SECONDS = 1.0

# Only near-limit chunks should be considered Telegram auto-split fragments.
_FRAGMENT_MIN_PART_LENGTH = 4000

# Buffer gap for Telegram media groups/albums.
_MEDIA_GROUP_GAP_SECONDS = 0.75

# Background queue polling interval
_BACKGROUND_POLL_SECONDS = 3.0
# obs-54: the inbox wake poller reuses a parsed inbox while its file is
# unchanged, but only once the file is older than this (coarse fs clocks).
_INBOX_CACHE_SETTLE_SECONDS = 2.0
# obs-54: long synchronous sweeps hand the event loop back this often.
_LOOP_YIELD_EVERY = 256
# obs-54: an unchanged team-config member entry is rewritten at most this often.
_TEAM_PROJECTION_REFRESH_SECONDS = 30.0

# One-shot reminder for the root/main session age.
_MAIN_SESSION_WARNING_SECONDS = 50 * 60.0

# AgentTask lifecycle visibility cadence (parent-topic notifications).
_SUPER_TASK_HEARTBEAT_SECONDS = 15.0
_SUPER_TASK_IDLE_SECONDS = 30.0
_SUPER_TASK_MONITOR_TICK_SECONDS = 1.0
_SCHEDULE_STOP_SUPPRESS_SECONDS = 3.0
_SCHEDULE_IN_PROGRESS_PREFIX = "run in progress, started "
_SCHEDULE_INTERRUPTED_PREFIX = "interrupted: run started "
_SCHEDULE_STOP_MAX_DEFERS = 5
_TASK_OUTPUT_MAX_CHARS = 12_000
_TASK_OUTPUT_SCAN_BYTES = 96_000
_TASK_OUTPUT_MAX_RECORDS = 48
_TASK_OUTPUT_MAX_TEXTS_PER_RECORD = 8
_TASK_OUTPUT_MAX_RECORD_CHARS = 4_000
_TASK_IDENTITY_MAX_CHARS = 256
_SAFE_TEAM_IDENTITY_RE = re.compile(
    r"^\d{4}-\d{2}-\d{2}-\d{2}-\d{2}-[a-z0-9][a-z0-9_-]{0,127}$"
)
_SAFE_AGENT_IDENTITY_RE = re.compile(
    r"^(?:\d{4}-\d{2}-\d{2}-\d{2}-\d{2}-[a-z0-9][a-z0-9_-]{0,127}|[0-9a-f]{10}-[a-z0-9][a-z0-9-]{0,117})$"
)

# Prompt used when auto-delivering queued background results while user is idle.
# obs-121: the fork task whose own run is executing this _run_and_send call (if any).
_FORK_TURN_TASK_ID: contextvars.ContextVar[str | None] = contextvars.ContextVar("_FORK_TURN_TASK_ID", default=None)
_LIMIT_RESUME_MAX_ATTEMPTS = 3
_LIMIT_RESUME_BACKOFF_SECONDS = 600.0
_LIMIT_RESUME_STALE_SECONDS = 600.0
_LIMIT_RESUME_GAVE_UP_SAME_LIMIT = (
    "This agent's turn ended on a usage limit, and {attempts} automatic resumes after the stated reset "
    "hit the same limit again. It is idle with its work unfinished: send it a message to continue."
)
_LIMIT_RESUME_GAVE_UP_NO_TURN = (
    "This agent's turn ended on a usage limit. After the reset it was resumed {attempts} times, but "
    "the resumed turn never ran to its end (refused or failed before finishing). It is idle with its "
    "work unfinished: send it a message to continue."
)
_LIMIT_RESUME_PROMPT = (
    "(System: your previous turn ended on a usage-limit message. The limit has "
    "reset; continue where you left off.)"
)
_AUTO_DELIVERY_PROMPT = (
    "(System: queued updates arrived while idle. Process and summarize them.)"
)

_TELEGRAM_HELP_TEXT = """Usage:
/help — show this help
/priority [telegram|local|cap|all] [topic number or exact agent name] — promote pending work here or in this forum without waking the agent
/stop — interrupt this topic; /stop all interrupts every running agent in every tree; /stop chat every topic in this chat
/stop_branch — interrupt this agent and all recursive descendants
/stop_tree — interrupt the entire agent tree, including its trunk
/unschedule [branch|tree|all|chat] — remove schedules of this topic, branch, tree, every tree, or this chat; responsibility-owned schedules are kept unless you add --include-protected
/restart — restart OBS and auto-resume agents that were mid-turn (alias /maintenance_restart)
/restart plain — kill-switch restart: nothing is resumed
/restart skip-cache-gate REASON — emergency: restart although cache-sensitive code has no passing cache regression report (logged)
/shutdown — stop OBS only; no agents auto-resume at the next startup
/shutdown_autoresume — stop OBS only; save running agents for one-time resume at the next startup, with no expiry
/fork [name] — create a new topic from this head or a replied message
/new [name] — reset this topic into a new trunk agent
/clear — clear this topic but keep its agent identity
/model MODEL — select the model before the first message of a new or cleared session
/effort [LEVEL] — show/set effort between turns; auto restores the model default
/session — show agent, model, files, runtime and hooks

Bare commands are not supported; use the slash form, e.g. /stop.
""".strip()

_PRIORITY_SYSTEM = 0
_PRIORITY_ASSISTANT = 10
_PRIORITY_OBSERVABILITY = 30
# Longest a run's held tool calls wait for more before they are shown.
_TOOL_GROUP_HOLD_SECONDS = 20.0
_TOPIC_CREATE_MAX_ATTEMPTS = 3
# obs-54: launch/resume notices retry through 2+4+8+16+30 s of backoff before
# the launch goes on without them (_send_task_launch_notice); was 3 attempts.
_TASK_LAUNCH_SEND_MAX_ATTEMPTS = 6
_RANDOM_TOPIC_WORDS = (
    "amber",
    "atlas",
    "bloom",
    "cinder",
    "copper",
    "dawn",
    "ember",
    "field",
    "forest",
    "harbor",
    "hollow",
    "lattice",
    "meadow",
    "north",
    "orbit",
    "pine",
    "raven",
    "river",
    "signal",
    "silver",
    "stone",
    "summit",
    "tidal",
    "willow",
)

_NEW_GROUP_ALIAS_PATTERN = r"^/new-group(?:@[A-Za-z0-9_]+)?(?:\s|$)"
_NEW_BOT_ALIAS_PATTERN = r"^/new-bot(?:@[A-Za-z0-9_]+)?(?:\s|$)"


# ---------------------------------------------------------------------------
# Queue helpers
# ---------------------------------------------------------------------------

def _drain_queue(queue: asyncio.Queue) -> list[QueuedMessage]:
    """Drain all messages from an asyncio.Queue, returning them as a list."""
    messages: list[QueuedMessage] = []
    while not queue.empty():
        try:
            messages.append(coerce_queued_message(queue.get_nowait()))
        except asyncio.QueueEmpty:
            break
    return messages


# A task notice carries the child's last answer, never its whole run: one notice once
# held a whole skill text and another a compaction summary (2026-12-21, trunk compaction).
_NOTICE_RESULT_MAX_CHARS = 8000


# A voice message still not transcribed after this long is reported to its agent.
_VOICE_ALERT_SECONDS = float(os.environ.get("OBS_VOICE_ALERT_SECONDS", "600"))


def _cap_notice_result(text: str) -> str:
    """At most 8000 characters once XML-escaped (the notice escapes it), marker included."""
    if len(html.escape(text)) <= _NOTICE_RESULT_MAX_CHARS:
        return text
    budget = _NOTICE_RESULT_MAX_CHARS - 100  # room for the marker
    cut = text[:budget]
    while len(html.escape(cut)) > budget:
        cut = cut[: int(len(cut) * 0.9)]
    return f"{cut}\n[… truncated: {len(text) - len(cut)} more characters; see the full transcript]"


_INBOX_PRIVATE = re.compile(
    r"(?i)(?:\[(?:redacted|withheld)[^\]]*\]|<r38:|status withheld|R38 gate|"
    r"(?<![a-z0-9])(?:[a-z0-9]+[_-])*(?:password|token|secret|api[_ -]?key|credential|cookie|"
    r"authorization|private[_ -]?key)(?:[_-][a-z0-9]+)*[\"']?\s*[:=]|"
    r"\b(?:password|credential|secret|cookie|authorization|private key|api[_ -]?key)\b|"
    r"\btoken\b(?!\s+(?:counts?|usage|budget|limits?|rates?)\b)|"
    r"\bbearer\s+\S+|(?:access|refresh|auth|client|session|id)[_ -](?:token|secret|key)\b|"
    r"\b(?:sk-|gh[oprsu]_|xox[baprs]-)\S+|\d{6,}:[\w-]{25,}|"
    r"https?://\S*(?:\?|@)|-----BEGIN )"
)


def _notice_line(value: str | None, limit: int) -> str:
    line = " ".join((value or "").split())
    line = re.sub(r"[\x00-\x1f\x7f\u202a-\u202e\u2066-\u2069]", "", line)
    return line if len(line) <= limit else line[:limit - 1].rstrip() + "…"


def _notice_summary(summary: str | None, content: str | None, *, protected: bool) -> str:
    supplied = (summary or "").strip()
    if protected:
        return supplied if supplied in _r38.STATUSES else "Private update in the inbox"
    if supplied.startswith(("from external:", "reply from external:")):
        supplied = ""
    if _INBOX_PRIVATE.search(supplied) or re.search(r"[A-Za-z0-9_+/=-]{48,}", supplied):
        return "Private update in the inbox"

    def lines(text: str):
        for line in text.splitlines():
            line = re.sub(r"^\s*[-*#>]+\s*", "", line).strip()
            if re.match(r"(?i)^(?:from|sender|team_name|agent_name|recipient|latest sender):", line):
                continue
            line = re.sub(r"(?i)^(?:summary:\s*)+", "", line)
            if line and not re.fullmatch(r"(?i)(?:hi|hello|hey|update|fyi|agent message)[!,:.]?", line):
                yield line

    supplied = " ".join(lines(supplied))
    if not supplied:
        # Only the first useful sentence of ordinary, already gated text.
        body = (content or "").strip()
        if (_INBOX_PRIVATE.search(body) or re.search(r"[A-Za-z0-9_+/=-]{48,}", body)
                or body.startswith(("{", "[", "~~~", "```", "<system", "<task-"))):
            return "Private update in the inbox"
        first = next(lines(body), "")
        supplied = re.split(r"(?<=[.!?])\s+", first, maxsplit=1)[0]
    return _notice_line(supplied, 160) or "Teammate requested an inbox check"


def _restore_teammate(item: _maint.QueuedEntry) -> tuple[str, str, str] | None:
    if item.teammate:
        team, agent, summary = item.teammate
        return team, agent, summary
    if item.inbox_key:
        return "unknown team", "unknown agent", "Pending teammate update in the inbox"
    return None


def _teammate_html(notices: tuple[tuple[str, str, str], ...]) -> list[str]:
    """Pack whole sender/summary pairs by their visible length before escaping."""
    chunks: list[str] = []
    blocks: list[str] = []
    size = 0
    for team, agent, summary in notices:
        block = f"from: {team} / {agent}\nsummary: {summary}"
        if blocks and size + 2 + len(block) > MAX_MESSAGE_LENGTH:
            chunks.append("\n\n".join(blocks))
            blocks, size = [], 0
        size += len(block) + (2 if blocks else 0)
        blocks.append(html.escape(block))
    if blocks:
        chunks.append("\n\n".join(blocks))
    return chunks


def _path_is_within(path: Path, parent: Path) -> bool:
    normalized_path = path.expanduser().resolve(strict=False)
    normalized_parent = parent.expanduser().resolve(strict=False)
    return normalized_path == normalized_parent or normalized_parent in normalized_path.parents


def _same_model_line(request: str, resolved: str) -> bool:
    """Whether a stored alias request and a stored resolved id name the same model line."""
    try:
        return model_line(split_context_suffix(resolve_model(request))[0]) == model_line(
            split_context_suffix(resolved)[0]
        )
    except ValueError:
        return False


def _fork_keeps_parent_budget(child_model: str, parent_planned_model: str | None) -> str:
    """A fork never starts under a budget smaller than the history it copies (obs-115).

    A fork copies its parent's conversation. When the child names a model with
    no budget but the parent chose a larger one (an explicit [1m]), the child
    carries the parent's budget, capped at the child model's own window. An
    explicit child budget always wins. A parent kept on its old window only
    because it predates the 500K default passes nothing here: the fork's copied
    rows predate it too, so context_default keeps the fork on the old window
    until its own reset.
    """
    from obs_agent.config import model_window_tokens, resolve_model_context, split_context_suffix

    if not parent_planned_model:
        return child_model
    try:
        child = resolve_model_context(child_model)
        if child.explicit_context:
            return child_model
        _parent_clean, parent_budget = split_context_suffix(parent_planned_model)
        if not parent_budget or parent_budget <= child.context_tokens:
            return child_model
        budget = min(parent_budget, model_window_tokens(child.model))
        if budget <= child.context_tokens or budget % 1_000:
            return child_model
        return _dc_replace(child, context_tokens=budget, explicit_context=True).model_with_context
    except ValueError:
        return child_model


# ---------------------------------------------------------------------------
# FragmentBuffer: reassemble user messages auto-split by Telegram
# ---------------------------------------------------------------------------

@dataclass
class _PendingFragment:
    """A fragment of a split user message waiting for more parts."""

    chat_id: int
    user_id: int
    thread_id: int | None
    last_message_id: int
    segments: list[str] = field(default_factory=list)
    last_seen: float = 0.0
    last_part_length: int = 0
    update: Update | None = None  # The first update (for reply context)
    last_update: Update | None = None  # Only consecutive poll positions can join.
    context: ContextTypes.DEFAULT_TYPE | None = None
    message_ids: list[int] = field(default_factory=list)


@dataclass
class _PendingMediaGroup:
    """A Telegram media group waiting for all items to arrive."""

    chat_id: int
    user_id: int
    thread_id: int | None
    media_group_id: str
    updates: list[Update] = field(default_factory=list)
    last_seen: float = 0.0
    context: ContextTypes.DEFAULT_TYPE | None = None


@dataclass(frozen=True)
class TelegramRoute:
    """Logical Telegram delivery route: one chat + optional topic thread."""

    chat_id: int
    thread_id: int | None = None


@dataclass(frozen=True)
class _TelegramMessageBinding:
    """Maps a Telegram message to a JSONL UUID in a specific session."""

    jsonl_uuid: str
    session_id: str
    role: str
    route: TelegramRoute


_CLI_CAP_WAIT_SECONDS = 2.0
_CLI_CAP_MAX_WAIT_SECONDS = 600.0
_IDLE_KILL_SETTLE_SECONDS = 2.0


def _available_memory_gib() -> float | None:
    """Memory this process can still get: host MemAvailable, capped by the cgroup's
    headroom (memory.max - memory.current + reclaimable inactive file cache)."""
    try:
        meminfo = Path("/proc/meminfo").read_text()
        host = int(next(line.split()[1] for line in meminfo.splitlines() if line.startswith("MemAvailable:"))) * 1024
    except (OSError, StopIteration, ValueError, IndexError):
        return None
    available = host
    try:
        limit = Path("/sys/fs/cgroup/memory.max").read_text().strip()
        if limit != "max":
            current = int(Path("/sys/fs/cgroup/memory.current").read_text())
            stat = dict(
                line.split() for line in Path("/sys/fs/cgroup/memory.stat").read_text().splitlines()
                if len(line.split()) == 2
            )
            headroom = int(limit) - current + int(stat.get("inactive_file", 0))
            available = min(available, headroom)
    except (OSError, ValueError):
        pass
    return max(available, 0) / 2**30


def _cli_has_child_processes(state: "TelegramSessionState") -> bool:
    """True when the route's CLI process has live children (background shell or tool)."""
    client = getattr(state.session_manager, "_client", None)
    process = getattr(getattr(client, "_transport", None), "_process", None)
    pid = getattr(process, "pid", None)
    if not isinstance(pid, int) or pid <= 0:
        return False
    try:
        children = Path(f"/proc/{pid}/task/{pid}/children").read_text().split()
    except OSError:
        return False
    return bool(children)


@dataclass
class TelegramSessionState:
    """Runtime state for one Telegram route (DM or forum topic)."""

    route: TelegramRoute
    hook_state: HookState
    session_manager: SessionManager
    pending_messages: list[QueuedMessage] = field(default_factory=list)
    # vault-b22t: after a stop, queued input is kept. A person's queued
    # message starts the next turn; teammate and system notices kept at the
    # stop wait for the next turn instead of starting one on their own. Only
    # those items are held (the objects themselves, compared by identity, so a
    # reused id() can never make a new notice look held): anything that
    # arrives later wakes the agent as before (review-1 B2, review-2 S1).
    held_notices: list = field(default_factory=list)
    # obs-127: idle notices of children launched with hold_parent_notice, sent
    # while the child still waits on its own helpers: (notice, task_id, held_at).
    # They do not start a turn; any turn takes them, and the background poller
    # releases each once its child's work has ended (_release_child_held_notices).
    # Reattach the exact held queue item by its durable callback ID on restart.
    child_held_notices: list = field(default_factory=list)
    # vault-b22t.5: the running turn's ConversationRunner, so restart
    # snapshots also carry the queued batch it owns until query() accepts it.
    active_runner: object | None = None
    # Telegram id of the message that started the running turn: a reply to it
    # or to anything posted after it is about this turn, so it is handed over
    # at the next tool like plain input rather than routed at the turn's end.
    turn_floor_message_id: int | None = None
    turn_after_sequence: int | None = None
    working_status_message_id: int | None = None
    busy: bool = False
    last_bot: object | None = None
    topic_title: str | None = None
    topic_icon_custom_emoji_id: str | None = None
    warning_sent: bool = False
    child_fork_count: int = 0
    child_fork_base_title: str | None = None
    notify_on_completion: bool = True
    active_fork_task_ids: set[str] = field(default_factory=set)
    agent_lineage: tuple[str, ...] | None = None
    pending_obs_bootstrap: str | None = None
    spark_night_pi: bool = False
    idle_reset_pending: bool = False
    # Inbox wake queueing: when a message arrives while the agent is busy,
    # store the wake request so it fires when the turn completes.
    inbox_wake_pending: bool = False
    inbox_wake_sender: str | None = None
    inbox_wake_summary: str | None = None
    inbox_wake_content: str | None = None
    # Input text of the turn in flight. The crash snapshot records it for a
    # route whose session id is not known yet, so a resume after a crash in
    # the first seconds of a new session does not lose the original request.
    inflight_user_text: str | None = None
    answer_pending: bool = False
    # True while the turn in flight started without a session id, i.e. it is
    # the first turn of a new session (vault-1i53). The session id is known
    # from the CLI's init message soon after, but until the CLI writes the
    # turn's first rows the session cannot be resumed, so the crash snapshot
    # keeps the turn's input for this whole turn and the resume decides from
    # the transcript.
    inflight_first_turn: bool = False

    @property
    def session_id(self) -> str | None:
        return self.session_manager.session_id


class ScheduledPromptFileError(RuntimeError):
    """vault-wlh: a schedule's prompt_file could not be read at fire time."""


class _TopicDeletedError(Exception):
    """Raised when a Telegram topic has been deleted (thread not found)."""

    def __init__(self, route: "TelegramRoute") -> None:
        self.route = route
        super().__init__(f"Topic deleted for route {route}")


class _TelegramPollingConflictError(RuntimeError):
    pass


# obs-52: how many times in a row a route may be recovered from a content
# refusal by a session that answered nothing of its own (a futile retry of the
# same context) before OBS stops and tells the route. Two is the upper end of
# "not ... more than once or twice" (bead obs-52): on 2026-10-25 a
# cybersecurity-flagged route got going again on a retry, the proc-work trunk
# never did.
_CONTENT_REFUSAL_FUTILE_LIMIT = 2
_CONTENT_REFUSAL_LABELS = {
    "usage_policy": "it says the request appears to violate its Usage Policy",
    "cybersecurity_flag": "it flagged the content as a possible cybersecurity risk",
}


class ContentRefusalLoopError(RuntimeError):
    """obs-52: the API keeps refusing this context; recovering again would re-send it.

    The text is stable for one session and kind, so the run-start failure
    notice (deduplicated per session and error) is posted once, not per wake.
    """

    def __init__(self, *, session_id: str, kind: str, futile: int) -> None:
        self.session_id = session_id
        self.kind = kind
        self.futile = futile
        super().__init__(
            f"content refusal ({kind}) of session {session_id}; {futile} attempts in a row were "
            "refused before answering anything, so the same context is not re-sent"
        )

    def notice(self) -> str:
        return (
            "The model provider refused this conversation again "
            f"({_CONTENT_REFUSAL_LABELS.get(self.kind, self.kind)}). {self.futile} attempts in a "
            "row were refused before answering anything, so OBS stopped re-sending the same "
            "context. Nothing was sent to the model for this message; queued agent messages "
            "stay queued. To continue, reply to an earlier message to fork from before the "
            "refused part, or send /clear to start a fresh session."
        )


@dataclass
class _ForkTaskRecord:
    """In-memory lifecycle record for an agent-launched child topic."""

    task_id: str
    parent_route: TelegramRoute
    parent_session_id_at_launch: str
    parent_source_uuid: str
    child_route: TelegramRoute
    child_session_id: str
    prompt: str
    prompt_file: str | None = None
    prompt_file_content: str | None = None
    description: str | None = None
    timeout_ms: int | None = None
    max_turns: int | None = None
    status: str = "launched"
    created_at: float = field(default_factory=time.time)
    completed_at: float | None = None
    launch_parent_message_id: int | None = None
    launch_child_message_id: int | None = None
    child_completion_message_id: int | None = None
    parent_callback_message_id: int | None = None
    error: str | None = None
    terminal_request: str | None = None
    result_text: str | None = None
    tool_use_id: str | None = None
    usage_total_tokens: int | None = None
    usage_tool_uses: int | None = None
    usage_duration_ms: int | None = None
    is_fork: bool = True
    launch_tool_name: str = "ForkTask"
    team_name: str | None = None
    agent_name: str | None = None
    idle_ready: bool = False
    wake_requested: bool = False
    wake_source_id: str | None = None
    wake_source_sender: str | None = None
    wake_teammate: tuple[str, str, str] | None = None
    wake_source_summary: str | None = None
    wake_source_content: str | None = None
    # Route of the lineage parent whose inbox message is waiting to wake this
    # worker; that run's completion goes back to it. In memory only.
    wake_source_route: TelegramRoute | None = None
    emit_parent_callback: bool = True
    parent_callback_discarded: bool = False
    # A reply carried through a restart chooses the branch. Its text is
    # still submitted exactly once by the pending queue.
    resume_trigger: QueuedMessage | None = None
    resume_answer: bool = False
    notify_parent_on_completion: bool = True
    # obs-127: an idle notice sent while this child still waits on its own
    # helpers does not wake the launching parent (_enqueue_parent_notice).
    hold_parent_notice: bool = False
    # obs-127: this run answers a lineage parent's re-check; that parent is
    # waiting, so its answer is never held. In memory only.
    answering_recheck: bool = False
    # Restored after a maintenance restart or crash while mid-turn and not yet
    # called back: the launching parent is still owed a completion callback.
    # The next run of this child (inbox wake included) delivers it once.
    callback_owed: bool = False
    # obs-105: start of the current no-progress stretch of an open turn, set by
    # the CLI stall sweep once it passes OBS_CLI_STALL_NOTIFY_SECONDS. In memory only.
    stalled_since: float | None = None


@dataclass
class _IdleClaudeProcessCandidate:
    record: _ForkTaskRecord
    state: TelegramSessionState
    idle_at: float


@dataclass
class _TopicScheduleRecord:
    schedule_id: str
    route: TelegramRoute
    description: str | None
    schedule_mode: str  # interval | cron
    cron_expr: str | None
    trigger_kind: str  # interval | cron | on_topic_stop
    interval_seconds: int | None
    prompt: str
    reset_session: bool = False
    recurring: bool = True
    enabled: bool = True
    run_count: int = 0
    max_runs: int | None = None
    from_ts: float | None = None
    until_ts: float | None = None
    inherit_mode: str = "none"
    next_run_at: float | None = None
    last_run_at: float | None = None
    last_success_at: float | None = None
    last_error: str | None = None
    max_retry_attempts: int = 0
    retry_delay_seconds: int = 30
    retry_attempt_count: int = 0
    generation: str = field(default_factory=lambda: uuid.uuid4().hex)
    # vault-wlh: path (vault-relative, absolute or ~) whose content is read at
    # every fire and appended after ``prompt``; None = inline prompt only.
    prompt_file: str | None = None


def reply_wake_schedule_id(route: TelegramRoute) -> str:
    """Return the deterministic schedule ID for a reply_wake on *route*."""
    thread = route.thread_id if route.thread_id is not None else "general"
    return f"reply-wake-{route.chat_id}-{thread}"


def create_reply_wake_schedule(route: TelegramRoute) -> _TopicScheduleRecord:
    """Create a reply_wake schedule record for *route*.

    Parameters match the design spec: interval_seconds=1, max_runs=3,
    deterministic schedule ID.
    """
    return _TopicScheduleRecord(
        schedule_id=reply_wake_schedule_id(route),
        route=route,
        description="reply_wake: agent has unreplied must_reply messages",
        schedule_mode="interval",
        cron_expr=None,
        trigger_kind="interval",
        interval_seconds=1,
        prompt=(
            "(System: You have messages you haven't replied to. "
            "Check your inbox with ReadInbox and reply to the senders "
            "using SendInboxMessage.)"
        ),
        max_runs=3,
        run_count=0,
    )


def is_reply_wake_schedule(record: _TopicScheduleRecord) -> bool:
    return record.schedule_id.startswith("reply-wake-")


@dataclass(frozen=True)
class _DefaultScheduleTemplate:
    schedule_mode: str
    cron_expr: str | None
    interval_seconds: int | None
    prompt: str
    reset_session: bool
    recurring: bool
    description: str | None
    max_runs: int | None
    from_ts: float | None
    until_ts: float | None
    inherit_mode: str
    max_retry_attempts: int
    retry_delay_seconds: int


_AUTO_DELIVERY_BACKOFF_BASE_SECONDS = 30.0
# vault-b22t.5: see initialize_runtime and _refresh_crash_snapshot.
_STARTUP_DELIVERY_HOLD_SECONDS = 120.0
_CRASH_REFRESH_COALESCE_SECONDS = 1.0
_AUTO_DELIVERY_BACKOFF_MAX_SECONDS = 30 * 60.0
# obs-127: a held child idle notice wakes its parent after this long even if
# the child still looks busy, so a stuck child can never strand a waiting parent.
_CHILD_NOTICE_HOLD_MAX_SECONDS = 6 * 3600.0


@dataclass(frozen=True)
class _RunOutcome:
    """Observable outcome for one route run used by ForkTask bookkeeping."""

    assistant_text: str
    failed: bool = False
    error: str | None = None
    completion_notifies: bool = False
    human_input_delivered: bool = False
    # The run's last assistant text block: what a parent's task notice carries.
    answer_text: str = ""


@dataclass
class _TransportSendOp:
    route: TelegramRoute
    text: str
    disable_notification: bool
    parse_mode: ParseMode | None
    reply_to_message_id: int | None
    fallback_bot: Any | None
    max_attempts: int | None


@dataclass
class _TransportDeleteTopicOp:
    route: TelegramRoute
    fallback_bot: Any | None
    future: asyncio.Future


@dataclass
class _TransportCreateTopicOp:
    route: TelegramRoute
    name: str
    icon_custom_emoji_id: str | None
    fallback_bot: Any | None
    future: asyncio.Future


@dataclass
class _TopicMetadata:
    title: str | None = None
    icon_custom_emoji_id: str | None = None


@dataclass(order=True)
class _TransportEnvelope:
    priority: int
    sequence: int
    op: _TransportDeleteTopicOp | _TransportCreateTopicOp = field(compare=False)


class FragmentBuffer:
    """Buffers consecutive Telegram messages from the same user/chat.

    When a user pastes text longer than 4096 chars, Telegram auto-splits it
    into multiple updates with consecutive message_ids sent in rapid succession.
    This buffer also batches separate same-chat/user messages arriving within a
    short quiet period, so forwarded multi-message dumps are injected together.
    Only true near-limit Telegram fragments are concatenated directly; other
    batched messages are separated by paragraph breaks.

    IMPORTANT: add() blocks (awaits) until the message is fully processed.
    This keeps processing within the python-telegram-bot handler context,
    which is required for the SDK's anyio task groups to work correctly.
    """

    def __init__(
        self,
        on_complete,  # async callable(full_text, update, context, *, last_message_id)
        gap_seconds: float = _FRAGMENT_MAX_GAP_SECONDS,
        *,
        may_join=None,  # callable(first_update, next_update) -> bool
        on_joined=None,  # callable(first_update, message_ids)
    ) -> None:
        self._on_complete = on_complete
        self._gap = gap_seconds
        self._may_join = may_join
        self._on_joined = on_joined
        self._pending: dict[tuple[int, int, int | None], _PendingFragment] = {}
        self._flush_events: dict[tuple[int, int, int | None], asyncio.Event] = {}

    async def add(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        """Add an incoming message. Blocks until the message is fully processed."""
        if update.effective_message is None or update.effective_message.text is None:
            return
        if update.effective_user is None:
            return

        chat_id = update.effective_message.chat_id
        user_id = update.effective_user.id
        message_id = update.effective_message.message_id
        text = update.effective_message.text
        now = time.monotonic()
        key = (chat_id, user_id, getattr(update.effective_message, "message_thread_id", None))

        # A flush can await the whole turn. Check again afterwards rather
        # than overwrite a group that another handler started meanwhile.
        while (pending := self._pending.get(key)) is not None:
            now = time.monotonic()
            within_gap = (now - pending.last_seen) < self._gap
            if message_id < pending.last_message_id:
                # The later handler cannot be flushed synchronously: it may be
                # waiting on this very row at the door.
                await self._on_complete(text, update, context, last_message_id=message_id)
                return
            if within_gap and (self._may_join is None or self._may_join(pending.last_update or pending.update, update)):
                pending.last_update = update
                is_fragment = (
                    message_id == pending.last_message_id + 1
                    and pending.last_part_length >= _FRAGMENT_MIN_PART_LENGTH
                )
                if is_fragment:
                    pending.segments[-1] += text
                else:
                    pending.segments.append(text)
                pending.message_ids.append(message_id)
                pending.last_message_id = message_id
                pending.last_seen = now
                pending.last_part_length = len(text)
                evt = self._flush_events.get(key)
                if evt is not None:
                    evt.set()
                return
            await self._flush(key)

        done_event = asyncio.Event()
        self._flush_events[key] = done_event
        mine = self._pending[key] = _PendingFragment(
            message_ids=[message_id],
            chat_id=chat_id,
            user_id=user_id,
            last_message_id=message_id,
            segments=[text],
            last_seen=now,
            last_part_length=len(text),
            thread_id=getattr(update.effective_message, "message_thread_id", None),
            update=update,
            context=context,
        )

        while True:
            done_event.clear()
            try:
                await asyncio.wait_for(done_event.wait(), timeout=self._gap)
            except asyncio.TimeoutError:
                break

        # A part that may not join this one already sent it on.
        if self._pending.get(key) is mine:
            await self._flush(key)

    async def _flush(self, key: tuple[int, int, int | None]) -> None:
        """Concatenate pending fragments and deliver to on_complete."""
        pending = self._pending.pop(key, None)
        self._flush_events.pop(key, None)
        if pending is None:
            return

        full_text = "\n\n".join(pending.segments)
        if pending.update is not None and self._on_joined is not None:
            if self._on_joined(pending.update, pending.message_ids) is False:
                return
        if pending.update is not None and pending.context is not None:
            try:
                await self._on_complete(
                    full_text, pending.update, pending.context,
                    last_message_id=pending.last_message_id,
                )
            except Exception:
                logger.exception("Error in fragment flush callback")


class MediaGroupBuffer:
    """Buffers Telegram media groups so albums become one logical turn."""

    def __init__(self, on_complete, gap_seconds: float = _MEDIA_GROUP_GAP_SECONDS) -> None:
        self._on_complete = on_complete
        self._gap = gap_seconds
        self._pending: dict[tuple[int, int, int | None, str], _PendingMediaGroup] = {}
        self._flush_events: dict[tuple[int, int, int | None, str], asyncio.Event] = {}

    async def add(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if update.effective_message is None or update.effective_user is None:
            return
        media_group_id = update.effective_message.media_group_id
        if media_group_id is None:
            return

        key = (
            update.effective_message.chat_id,
            update.effective_user.id,
            getattr(update.effective_message, "message_thread_id", None),
            str(media_group_id),
        )
        now = time.monotonic()
        pending = self._pending.get(key)
        if pending is not None:
            pending.updates.append(update)
            pending.last_seen = now
            pending.context = context
            evt = self._flush_events.get(key)
            if evt is not None:
                evt.set()
            return

        done_event = asyncio.Event()
        self._flush_events[key] = done_event
        self._pending[key] = _PendingMediaGroup(
            chat_id=update.effective_message.chat_id,
            user_id=update.effective_user.id,
            thread_id=getattr(update.effective_message, "message_thread_id", None),
            media_group_id=str(media_group_id),
            updates=[update],
            last_seen=now,
            context=context,
        )

        while True:
            done_event.clear()
            try:
                await asyncio.wait_for(done_event.wait(), timeout=self._gap)
            except asyncio.TimeoutError:
                break

        await self._flush(key)

    async def _flush(self, key: tuple[int, int, int | None, str]) -> None:
        pending = self._pending.pop(key, None)
        self._flush_events.pop(key, None)
        if pending is None or pending.context is None:
            return
        try:
            await self._on_complete(pending.updates, pending.context)
        except Exception:
            logger.exception("Error in media-group flush callback")


def _is_killable_cli_pid(pid: object) -> bool:
    """True only for a real child pid; never coerce (int(MagicMock()) == 1 once
    made a stop SIGKILL every descendant of PID 1, 2026-10-16)."""
    return isinstance(pid, int) and not isinstance(pid, bool) and pid > 1 and pid != os.getpid()


class _ExternalAgentRouterProxy:
    """Lets each route's hook state reach the bot's external-agent runtime once it is running (ops-826.5)."""

    def __init__(self, bot: "TelegramBot") -> None:
        self._bot = bot

    def route(self, team_name: str, recipient: str):
        runtime = self._bot._external_agents
        return runtime.route(team_name, recipient) if runtime is not None else None

    def enqueue(self, binding, **kwargs):
        return self._bot._external_agents.enqueue(binding, **kwargs)

    def directory(self, sender_team: str):
        runtime = self._bot._external_agents
        return runtime.directory(sender_team) if runtime is not None else []


class TelegramBot:
    """Telegram bot that wraps ConversationRunner."""

    def __init__(
        self,
        config: OBSConfig,
        *,
        fragment_gap: float = _FRAGMENT_MAX_GAP_SECONDS,
        background_poll_seconds: float = _BACKGROUND_POLL_SECONDS,
        enable_background_poller: bool = True,
        super_task_heartbeat_seconds: float = _SUPER_TASK_HEARTBEAT_SECONDS,
        super_task_idle_seconds: float = _SUPER_TASK_IDLE_SECONDS,
        super_task_monitor_tick_seconds: float = _SUPER_TASK_MONITOR_TICK_SECONDS,
    ) -> None:
        self._config = config
        try:
            self._user_timezone = ZoneInfo(config.user_timezone)
        except ZoneInfoNotFoundError as exc:
            raise ValueError(f"Invalid OBS user timezone: {config.user_timezone}") from exc
        logger.info(
            "schedule_evaluator_loaded code_sha256=%s per_schedule_utc=%s default_timezone=%s",
            hashlib.sha256(self._next_cron_fire_ts.__code__.co_code).hexdigest(),
            "CRON_TZ=UTC " in self._next_cron_fire_ts.__code__.co_consts,
            config.user_timezone,
        )
        if _path_is_within(config.telegram_state_db_path, config.telegram_temp_root):
            raise ValueError(
                "Invalid Telegram state DB path: OBS_TELEGRAM_STATE_DB_PATH must be outside "
                "OBS_TELEGRAM_TEMP_ROOT to avoid startup cleanup deleting persistence data."
            )
        self._fragment_buffer = FragmentBuffer(
            on_complete=self._process_admitted_message, gap_seconds=fragment_gap,
            may_join=self._same_side_of_stop, on_joined=self._updates_joined
        )
        self._media_group_buffer = MediaGroupBuffer(
            on_complete=self._process_media_group,
        )
        self._normalizer = TelegramInboundNormalizer(
            temp_root=config.telegram_temp_root,
            transcription_script=config.telegram_transcription_script,
            voice_root=config.telegram_state_db_path.parent / "telegram-voice",
        )

        self._route_locks: dict[TelegramRoute, asyncio.Lock] = {}
        self._states_by_route: dict[TelegramRoute, TelegramSessionState] = {}
        self._route_by_session_id: dict[str, TelegramRoute] = {}
        self._message_map: dict[tuple[int, int], _TelegramMessageBinding] = {}
        self._session_heads: dict[str, str] = {}
        # route -> (session_id, error) already reported, so retries do not spam the topic.
        self._recovery_failure_notified: dict[TelegramRoute, tuple[str | None, str]] = {}
        self._fork_tasks_by_id: dict[str, _ForkTaskRecord] = {}
        # A running _run_and_send's "send the held tool calls now", per route:
        # a launch notice must not overtake the tool call that caused it.
        self._tool_group_flushers: dict[TelegramRoute, Callable[[], Awaitable[None]]] = {}
        self._fork_task_by_child_route: dict[TelegramRoute, str] = {}
        self._fork_task_tasks: dict[str, asyncio.Task] = {}
        # Detached route-target inbox wakes.  Held by strong reference: asyncio
        # keeps only a weak reference to a running task, so a bare
        # create_task(...) can be garbage-collected mid-flight.
        self._detached_wake_tasks: set[asyncio.Task] = set()
        # obs-121: replay task per record of a parent-owed pending wake.
        self._parent_owed_wake_tasks: dict[str, asyncio.Task] = {}
        # obs-121 (mid-turn design): per child route, notices a lineage parent
        # sent while the child was busy, owed a callback when the turn that
        # took them ends: (notice, task_id, parent_route).
        self._owed_route_callbacks: dict[TelegramRoute, list[tuple[QueuedMessage, str, TelegramRoute]]] = {}
        # obs-145
        self._update_table: _updates.UpdateTable | None = None
        self._claimed_updates: set[int] = set()
        self._repeated_updates: set[int] = set()
        self._replayed_updates: dict[int, list[Update]] = {}
        self._sent_again: set[int] = set()
        self._resume_brings: set[tuple[int, int]] = set()
        self._restart_kind: str | None = None
        # obs-121.5: who launched each task (wakes later re-point record.parent_route),
        # and children whose run ended while their own helpers were still working:
        # child route -> (task id, launcher route). The later turn that ends with no
        # unfinished helpers sends its result to the launcher.
        self._task_launch_parent: dict[str, TelegramRoute] = {}
        self._interim_launchers: dict[TelegramRoute, tuple[str, TelegramRoute]] = {}
        # obs-123: one confirmed-loss teardown per route at a time
        self._topic_loss_tasks: dict[TelegramRoute, asyncio.Future] = {}
        # Opt-in maintenance restart (see obs_agent.maintenance_restart).
        self._maintenance_resume_task: asyncio.Task | None = None
        self._maintenance_restart_requested = False
        # vault-b22t.5: see initialize_runtime; 0 = no hold outside that path.
        self._startup_hold_until = 0.0
        self._startup_resume_done = False
        self._crash_refresh_handle: asyncio.TimerHandle | None = None
        # Injectable for tests; default terminates the process group so
        # supervisord autorestarts OBS exactly like a plain restart.
        self._maintenance_exit_fn: Any = None
        # Crash resume: periodic snapshot of mid-turn routes (crash-resume.json).
        self._crash_snapshot_task: asyncio.Task | None = None
        self._crash_snapshot_disabled = False
        self._snapshotted_routes: set[TelegramRoute] = set()
        # Consecutive crash resumes per route; guards against crash loops.
        self._crash_resume_counts: dict[TelegramRoute, int] = {}
        # obs-113: resume entries of the current maintenance/crash/shutdown
        # resume that have not started yet. Every later marker, crash snapshot
        # and shutdown checkpoint carries them, so a second restart while they
        # wait does not drop them. Any turn that starts on the route ends the
        # entry (_run_and_send), as does its own resume attempt.
        self._pending_resume_entries: dict[TelegramRoute, _maint.ResumeEntry] = {}
        # obs-113: set at the first TurnEnd of a paced local resume.
        self._resume_first_response: dict[TelegramRoute, asyncio.Event] = {}
        # obs-113: resume entries a new turn took over, until that turn's rows
        # (which carry them) are in the transcript.
        self._superseded_resume_entries: dict[TelegramRoute, _maint.ResumeEntry] = {}
        self._registered_resume_marker: _maint.ResumeMarker | None = None
        # (requested_at, kind) of the resume in progress, for a superseded entry's note.
        self._pending_resume_meta: tuple[float, str] | None = None
        # /stop escalation (vault-u3b.65): kill a CLI that ignores the interrupt.
        self._stop_escalation_tasks: set[asyncio.Task] = set()
        self._background_delivery_tasks: dict[TelegramRoute, asyncio.Task] = {}
        self._door_damage = ""  # what agents have been told of already
        self._core_started = False  # obs-137.8: what OBS does once for the agents on the core
        # Auto-delivery retry backoff per route: (consecutive failures, next
        # attempt monotonic time). A run that fails the same way every time
        # (torn transcript, vault-qjit) must not retry every poll tick.
        self._auto_delivery_backoff: dict[TelegramRoute, tuple[int, float]] = {}
        # obs-89: the same infrastructure error on several routes at once is one fleet-down
        # notice to Daniel and a state file the host watchdog reads, not one raw error per topic.
        try:
            self._fleet_health = _fleet_health.from_env(self._state_dir())
        except Exception:
            logger.warning("[fleet_health] no state file for this daemon", exc_info=True)
            self._fleet_health = _fleet_health.FleetHealth(None)
        self._fleet_notice_tasks: set[asyncio.Task] = set()
        self._fleet_flush_running = False
        self._inbox_wake_poll_task: asyncio.Task | None = None
        self._inbox_claims = weakref.WeakValueDictionary()
        self._team_worker_records: dict[tuple[str, str], str] = {}
        self._route_inbox_targets: dict[tuple[str, str], TelegramRoute] = {}
        self._route_inbox_target_keys_by_route: dict[TelegramRoute, tuple[str, str]] = {}
        self._chat_titles: dict[int, str] = {}
        self._daemon_started_at = time.time()
        # Previous daemon's last-alive time (minus slack) when a fresh
        # maintenance marker or crash snapshot shows the restart was not a kill
        # switch; see _inbox_wake_floor (vault-u3b.35).
        self._outage_inbox_floor: float | None = None
        # Dedup set for inbox wake polling — prevents re-triggering the same
        # unread message every poll cycle within this daemon process. Pre-start
        # inbox messages are ignored after daemon restart.
        self._notified_inbox_keys: set[tuple[str, str, str]] = set()
        self._recent_inbox_wakes: dict[str, float] = {}
        # The poller's outage floor is fixed for this daemon's lifetime,
        # even after a later checkpoint stops carrying the old window.
        self._restored_inbox_wakes: set[str] = set()
        # inbox path -> (file identity, wake floor, pending notifications); see
        # _cached_unread_team_inbox (obs-54).
        self._inbox_pending_cache: dict[Path, tuple[tuple[int, ...], float, Any]] = {}
        # (team, agent) -> (member data fingerprint, monotonic write time, config
        # size after the write); see _upsert_team_projection_config (obs-54).
        self._team_projection_written: dict[tuple[str, str], tuple[str, float, int]] = {}
        self._team_projection_batch: dict[str, list[tuple[str, str | None, dict[str, Any] | None]]] | None = None
        self._projection_pending: dict[tuple[str, str], tuple[str | None, dict[str, Any] | None]] = {}
        self._projection_writer: asyncio.Task | None = None
        self._projection_ready: dict[tuple[str, str], tuple[str, asyncio.Future]] = {}
        self._topic_schedules_by_id: dict[str, _TopicScheduleRecord] = {}
        self._pending_schedule_owners: dict[str, tuple[_TopicScheduleRecord, Any]] = {}
        self._pending_schedule_owner_retirements: set[str] = set()
        self._schedule_owner_sweep_pending = False
        self._schedule_owner_repair_task: asyncio.Task | None = None
        self._schedule_ids_by_route: dict[TelegramRoute, set[str]] = {}
        self._schedule_execution_tasks: dict[str, asyncio.Task] = {}
        self._schedule_running_by_route: set[TelegramRoute] = set()
        self._schedule_spark_holds_notified: set[str] = set()
        self._active_schedule_execution_by_route: dict[TelegramRoute, str] = {}
        self._schedule_stop_events: asyncio.Queue[tuple[TelegramRoute, dict[str, Any]]] = asyncio.Queue()
        self._schedule_stop_suppress_until: dict[TelegramRoute, float] = {}
        # vault-ns5: a route whose last turn hit a provider credit limit holds its
        # schedules until this epoch time, so outage fires neither run nor count.
        self._route_credit_limit_until: dict[TelegramRoute, float] = {}
        # vault-gqcu: routes whose ordinary turn ended on a usage-limit message,
        # resumed once the limit resets unless other input reaches them first.
        self._route_limit_resume_at: dict[TelegramRoute, float] = {}
        # reset time a pending resume waits for, and how many resumes that reset has had
        self._route_limit_resume_reset: dict[TelegramRoute, float] = {}
        self._route_limit_resume_attempts: dict[TelegramRoute, int] = {}
        # resumes handed to the route's queue whose turn has not ended yet; they stay
        # on disk until that turn settles, so a crash in between resumes them again
        self._route_limit_resume_inflight: dict[TelegramRoute, float] = {}
        # routes given up on whose topic notice is not delivered yet (kept on disk until it is)
        self._route_limit_gave_up: dict[TelegramRoute, str] = {}
        self._route_limit_gave_up_sending: set[TelegramRoute] = set()
        _db_path = Path(str(config.telegram_state_db_path))
        self._limit_resume_path = _db_path.with_name(f"{_db_path.stem}.limit-resume.json")
        self._load_limit_resumes()
        self._schedule_limit_streak: dict[str, int] = {}
        self._primary_bot: Any | None = None
        self._media_group_receipt_ids: dict[tuple[int, int, int | None, str], list[int]] = {}
        self._voice_resumes: set[asyncio.Task[None]] = set()
        self._settings_payload = self._load_settings_payload()
        self._schedule_retry_max_attempts, self._schedule_retry_delay_seconds = (
            self._load_schedule_retry_policy(self._settings_payload)
        )
        self._default_schedule_template = self._load_default_schedule_template(self._settings_payload)
        # OBS's own file first: Claude Code 2.1.304 rejects the whole settings.json
        # when a hook event name appears outside its "hooks" key (ops-981.17).
        self._default_new_chat_hooks = (
            self._load_default_new_chat_hooks(self._load_settings_payload("obs-settings.json"))
            or self._load_default_new_chat_hooks(self._settings_payload)
        )

        self._enable_background_poller = enable_background_poller
        self._background_poll_seconds = background_poll_seconds
        self._super_task_heartbeat_seconds = max(float(super_task_heartbeat_seconds), 0.05)
        self._super_task_idle_seconds = max(
            float(super_task_idle_seconds),
            self._super_task_heartbeat_seconds,
        )
        self._super_task_monitor_tick_seconds = max(
            float(super_task_monitor_tick_seconds),
            0.01,
        )
        self._background_task: asyncio.Task | None = None
        self._schedule_poller_task: asyncio.Task | None = None
        self._idle_evict_task: asyncio.Task | None = None
        self._cli_slots_pending = 0
        # Starts waiting at the CLI cap: sequence -> (wait start, monotonic; priority).
        self._cli_waiters: dict[int, tuple[float, bool]] = {}
        self._cli_waiter_routes: dict[int, TelegramRoute] = {}
        self._cli_boosts: dict[int, int] = {}
        self._cli_boost_seq = 0
        self._cli_waiter_seq = 0
        self._cli_overflow_pending = 0
        # task_id -> AgentTaskOutput(block=true) calls waiting on that child now.
        self._cli_parent_waits: dict[str, int] = {}
        self._idle_kill_tasks: set[asyncio.Task] = set()
        self._cli_hang_task: asyncio.Task | None = None
        # ops-826.5: external agents (Dot) — off unless an administrator created the journal.
        self._external_agents: Any = None
        self._external_agents_checked = False
        # Loop-stall fix (2026-10-21): last head uuid validated by a per-stream-event
        # refresh, per session. Turn/done/post_run refreshes always re-validate.
        self._event_loop_head_checked: dict[str, str] = {}
        self._control_server: Any | None = None  # external control channel (control.py, vault-h667)
        self._control_start_task: asyncio.Task | None = None
        self._stall_updates: dict[TelegramRoute, asyncio.Task] = {}
        self._cli_hang_samples: dict[tuple[TelegramRoute, int], dict[str, float | None]] = {}
        self._cli_hang_kills: dict[TelegramRoute, list[float]] = {}
        self._transport_queue: asyncio.PriorityQueue[_TransportEnvelope] = asyncio.PriorityQueue()
        self._transport_sequence = 0
        self._transport_worker_task: asyncio.Task | None = None
        self._chat_next_send_at: dict[int, float] = {}
        self._chat_send_interval: dict[int, float] = {}
        self._chat_pending_ops: dict[int, int] = {}
        self._typing_tasks: dict[int, asyncio.Task] = {}
        self._sender_bots: list[Bot] = []
        self._sender_rr_by_chat: dict[int, int] = {}
        self._system_message_ids: set[tuple[int, int]] = set()
        self._system_message_routes: dict[tuple[int, int], TelegramRoute] = {}
        self._last_inbound_message_id_by_route: dict[TelegramRoute, int] = {}
        self._pending_inbound_message_ids_by_route: dict[TelegramRoute, set[int]] = {}
        self._topic_metadata_by_route: dict[TelegramRoute, _TopicMetadata] = {}
        self._state_store = TelegramStateStore(config.telegram_state_db_path)
        self._state_store.initialize()
        self._state_store._require_conn().execute(
            "CREATE TABLE IF NOT EXISTS cli_stall_markers "
            "(chat_id INTEGER NOT NULL, thread_id INTEGER NOT NULL, message_id INTEGER NOT NULL, "
            "session_id TEXT, mtime REAL, clearing INTEGER NOT NULL DEFAULT 0, "
            "PRIMARY KEY (chat_id, thread_id))"
        )
        self._transport_base_chat_interval_seconds = max(
            float(config.telegram_transport_base_chat_interval_seconds),
            0.0,
        )
        self._transport_max_chat_interval_seconds = max(
            float(config.telegram_transport_max_chat_interval_seconds),
            self._transport_base_chat_interval_seconds or _TRANSPORT_MAX_CHAT_INTERVAL_SECONDS,
        )
        self._typing_action_interval_seconds = max(
            float(config.telegram_typing_action_interval_seconds),
            0.5,
        )
        self._typing_actions_enabled = bool(config.telegram_typing_actions_enabled)
        db = self._state_store._require_conn()
        db.executescript("""
            CREATE TABLE IF NOT EXISTS telegram_finishing(
                task TEXT PRIMARY KEY, completed REAL, result TEXT, error TEXT,
                failed INTEGER, emit INTEGER, child_anchor INTEGER, rechecks TEXT);
            CREATE TABLE IF NOT EXISTS telegram_callbacks(
                id TEXT PRIMARY KEY, chat INTEGER, topic INTEGER, payload TEXT,
                task TEXT, held INTEGER, created REAL);
            CREATE TABLE IF NOT EXISTS telegram_route_resets(
                seq INTEGER PRIMARY KEY AUTOINCREMENT, chat INTEGER NOT NULL, topic INTEGER);
            CREATE TABLE IF NOT EXISTS telegram_callback_writes(
                id TEXT, session TEXT, row_uuid TEXT, start_byte INTEGER,
                PRIMARY KEY(id,row_uuid));
            CREATE TRIGGER IF NOT EXISTS telegram_callback_clear AFTER DELETE ON telegram_callbacks
                BEGIN DELETE FROM telegram_callback_writes WHERE id=OLD.id; END;
        """)
        if not db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='telegram_launcher_waits'"
        ).fetchone():
            # Import only the older snapshot's outstanding holds. A subsequent
            # startup must never reopen a settled wait from a stale interim.
            with self._state_store.transaction():
                db.execute("CREATE TABLE telegram_launcher_waits(task TEXT PRIMARY KEY, chat INTEGER NOT NULL, topic INTEGER)")
                db.execute(
                    "INSERT OR IGNORE INTO telegram_launcher_waits(task,chat,topic) "
                    "SELECT task,chat,topic FROM telegram_callbacks WHERE held=1 ORDER BY rowid DESC"
                )
        self._known_usernames: dict[int, str] = {}
        self._name_refresh_task: asyncio.Task | None = None
        self._name_refresh_after = 0.0
        db.execute("CREATE TABLE IF NOT EXISTS telegram_human_names (uid INTEGER PRIMARY KEY, digest TEXT)")
        self._verified_names = {
            uid: digest for uid, digest in db.execute("SELECT uid,digest FROM telegram_human_names")
            if uid in config.direct_human_user_ids
        }
        self._outbox = Outbox(
            self._state_store, TelegramRoute, self._ack_outbound, self._handle_confirmed_topic_loss,
            lambda chat: self._sender_candidates(fallback_bot=self._primary_bot, chat_id=chat),
            self._transport_base_chat_interval_seconds,
        )

    def _ack_outbound(self, route, row, message_id, reply):
        if row['system']:
            self._remember_system_message_id(route=route, message_id=message_id)
        if row['session'] and row['uuid']:
            self._record_message_binding(route=route, message_id=message_id, session_id=row['session'],
                                         jsonl_uuid=row['uuid'], role=row['role'])
        # Emit only once the store has successfully committed the projection.
        return lambda: _event_tap.emit_route(
            'telegram_send', self, route, message_id=message_id,
            reply_to_message_id=reply, text=row['body'], text_head=160,
        )

    async def initialize_runtime(self) -> None:
        """Purge the Telegram temp root once and create a fresh workspace."""
        self._normalizer.initialize()
        self._state_store.initialize()
        self._open_update_table()
        self._state_store.prune(
            retention_days=self._config.telegram_state_retention_days
        )
        await self._wait_team_projections()
        projections = {}
        self._restore_state_from_store(deferred_projections=projections)
        self._team_projection_written.update(
            await asyncio.to_thread(self._flush_team_projection_batch, projections)
        )
        from obs_agent.spark_morning import MorningInbox
        self._spark_morning = MorningInbox(self._state_dir())
        try:
            self._spark_morning.recover_interrupted()
        except Exception as exc:
            self._disarm_spark_morning(exc)
        # vault-b22t.5: no idle delivery or inbox sweep until the restart's kept
        # input is back on its routes (start_maintenance_resume), so the poller
        # cannot announce or deliver it a second time. Fails open after the
        # hold, in case the resume step is never reached in this runtime.
        self._startup_hold_until = time.monotonic() + _STARTUP_DELIVERY_HOLD_SECONDS
        await self._ensure_transport_worker()
        await self._ensure_background_poller(None)

    def _next_transport_sequence(self) -> int:
        self._transport_sequence += 1
        return self._transport_sequence

    async def _ensure_sender_pool(self) -> None:
        if self._sender_bots:
            return
        tokens = self._config.telegram_sender_bot_tokens
        if len(tokens) <= 1:
            return
        # Token[0] is the polling bot handled by python-telegram-bot Application.
        for token in tokens[1:]:
            try:
                self._sender_bots.append(Bot(token=token))
            except Exception:
                logger.warning("Failed creating Telegram sender bot from token", exc_info=True)

    async def _ensure_transport_worker(self) -> None:
        await self._ensure_sender_pool()
        if self._transport_worker_task is not None and not self._transport_worker_task.done():
            return
        self._transport_worker_task = asyncio.create_task(self._transport_worker_loop())

    async def _maybe_stop_transport_worker(self) -> None:
        task = self._transport_worker_task
        if task is None or task.done():
            self._transport_worker_task = None
            return
        if not self._transport_queue.empty():
            return
        if self._chat_pending_ops:
            return
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        self._transport_worker_task = None

    def _increment_pending_chat_ops(self, chat_id: int) -> None:
        self._chat_pending_ops[chat_id] = self._chat_pending_ops.get(chat_id, 0) + 1
        self._ensure_typing(chat_id)

    def _ensure_typing(self, chat_id: int) -> None:
        if not self._typing_actions_enabled:
            return
        task = self._typing_tasks.get(chat_id)
        if task is None or task.done():
            self._typing_tasks[chat_id] = asyncio.create_task(self._typing_loop(chat_id))

    def _decrement_pending_chat_ops(self, chat_id: int) -> None:
        remaining = self._chat_pending_ops.get(chat_id, 0) - 1
        if remaining <= 0:
            self._chat_pending_ops.pop(chat_id, None)
            return
        self._chat_pending_ops[chat_id] = remaining

    def _sender_candidates(self, *, fallback_bot: Any | None, chat_id: int) -> list[Any]:
        if fallback_bot is not None and chat_id > 0:
            return [fallback_bot]
        candidates: list[Any] = []
        if fallback_bot is not None:
            candidates.append(fallback_bot)
        for sender in self._sender_bots:
            if all(id(existing) != id(sender) for existing in candidates):
                candidates.append(sender)
        if len(candidates) <= 1:
            return candidates
        start = self._sender_rr_by_chat.get(chat_id, 0) % len(candidates)
        self._sender_rr_by_chat[chat_id] = start + 1
        return candidates[start:] + candidates[:start]

    async def _wait_for_chat_send_slot(self, chat_id: int, *, sender=None, lifecycle=False, posts=False) -> None:
        # Explicit-confirmation paths share the outbox's bot budget. A topic
        # create/delete is not a message but still respects bot-wide floods.
        bot = sender or self._primary_bot
        if bot is None:
            raise RuntimeError("no Telegram bot available")
        bot_id = self._outbox.sender_id(bot)
        if lifecycle:
            delay = self._chat_next_send_at.get(chat_id, 0.0) - time.monotonic()
            if delay > 0:
                await asyncio.sleep(delay)
        if posts:
            # A topic create posts a service message into the chat, so it
            # also spends this bot's per-chat slot. Book the next one rather
            # than racing the outbox for it, which can starve a launch.
            start = self._outbox.book(bot_id, chat_id, time.time())
            if start > time.time():
                await asyncio.sleep(start - time.time())
        while True:
            now = time.time()
            delay = self._outbox.available(bot_id, 0 if lifecycle else chat_id) - now
            if delay > 0:
                await asyncio.sleep(delay)
                continue
            if lifecycle:
                if not self._outbox.typing_slot(bot):
                    continue
                interval = self._chat_send_interval.get(chat_id, self._transport_base_chat_interval_seconds)
                self._chat_next_send_at[chat_id] = time.monotonic() + interval
            else:
                self._outbox.reserve(bot_id, chat_id, now)
            return

    def _note_chat_send_success(self, chat_id: int) -> None:
        current = self._chat_send_interval.get(chat_id, self._transport_base_chat_interval_seconds)
        if current <= self._transport_base_chat_interval_seconds:
            self._chat_send_interval[chat_id] = self._transport_base_chat_interval_seconds
            return
        # Recover gradually after temporary flood waits.
        self._chat_send_interval[chat_id] = max(
            self._transport_base_chat_interval_seconds,
            current * 0.92,
        )

    def _note_chat_retry_after(self, chat_id: int, delay: float) -> None:
        current = self._chat_send_interval.get(chat_id, self._transport_base_chat_interval_seconds)
        boosted = max(
            current * 1.4,
            min(self._transport_max_chat_interval_seconds, max(1.0, delay / 10.0)),
        )
        self._chat_send_interval[chat_id] = min(self._transport_max_chat_interval_seconds, boosted)

    async def _execute_send_with_retry(self, op: _TransportSendOp):
        async with self._outbox.confirmation(op.route):
            return await self._send_confirmed(op)

    async def _send_confirmed(self, op: _TransportSendOp, *, recheck: bool = False):
        pool = self._sender_candidates(fallback_bot=op.fallback_bot, chat_id=op.route.chat_id)
        if not pool:
            raise RuntimeError("No Telegram sender bot available")

        attempt = 0
        last_error: Exception | None = None
        max_attempts = op.max_attempts if isinstance(op.max_attempts, int) and op.max_attempts > 0 else None
        while True:
            topic_missing_exc: Exception | None = None
            unavailable: Exception | None = None
            anchorless = False
            candidates = self._outbox.topic_bots(op.route, pool, time.time())
            if len(candidates) != len(pool):
                unavailable = TelegramError("sender excluded after wrong-topic delivery")
            candidates.sort(key=lambda bot: self._outbox.available(self._outbox.sender_id(bot), op.route.chat_id))
            for sender_number, candidate in enumerate(candidates, start=1):
                if topic_missing_exc is not None and not recheck:
                    # Wait once per logical send, before reserving any peer
                    # slot. Other topics keep both bots during this interval.
                    await asyncio.sleep(Outbox.MISSING_PEER_GRACE)
                    recheck = True
                if topic_missing_exc is not None and self._outbox.available(
                    self._outbox.sender_id(candidate), op.route.chat_id,
                ) > time.time() + 3.1:
                    # A quarantined or flooded peer cannot corroborate deletion.
                    unavailable = TelegramError("sender unavailable for confirmation")
                    continue
                # A forum-topic send always requires a reply inside the topic,
                # so a stale sender fails closed rather than posting to General.
                anchor = self._outbox.anchor(op.route, self._outbox.sender_id(candidate), op.reply_to_message_id)
                if anchor is None and op.route.thread_id is not None:
                    anchorless = True
                    continue
                probe = False
                if anchor == Outbox.UNANCHORED and op.route.thread_id is not None:
                    # The outbox's rule for a plain post (vault-lvgsp).
                    life = await self._outbox.topic_life(op.route)
                    if life == 'gone':
                        raise _TopicDeletedError(op.route)
                    if life == 'later':
                        last_error = TelegramError("topic could not be checked before a plain post")
                        attempt += 1
                        if max_attempts is not None and attempt >= max_attempts:
                            raise last_error
                        await asyncio.sleep(Outbox.GONE_GAP)
                        break
                    probe = life == 'unknown'
                await self._wait_for_chat_send_slot(op.route.chat_id, sender=candidate)
                try:
                    sent = await candidate.send_message(
                        chat_id=op.route.chat_id,
                        text=op.text,
                        parse_mode=op.parse_mode,
                        disable_web_page_preview=True,
                        disable_notification=op.disable_notification or probe,
                        message_thread_id=op.route.thread_id,
                        **self._outbox.reply_kwargs(op.route, anchor),
                    )
                    await self._outbox.check_destination(op.route, candidate, sent, probe=probe)
                    self._outbox.anchored(op.route, self._outbox.sender_id(candidate), anchor)
                    self._note_chat_send_success(op.route.chat_id)
                    _event_tap.emit_route("telegram_send", self, op.route, message_id=getattr(sent, "message_id", None), reply_to_message_id=op.reply_to_message_id, text=op.text, text_head=160)
                    return sent
                except RetryAfter as exc:
                    retry = exc.retry_after
                    delay = max(float(retry.total_seconds() if hasattr(retry, 'total_seconds') else retry), 1.0)
                    self._outbox.flood(self._outbox.sender_id(candidate), delay)
                    attempt += 1
                    if max_attempts is not None and attempt >= max_attempts:
                        raise
                    logger.warning("Telegram confirmation rate limit route=%s retry_in=%.1fs", op.route, delay)
                    # Re-evaluate the whole pool with this bot's new deadline.
                    last_error = exc
                    break
                except WrongTopic as exc:
                    if self._outbox.is_lost(op.route):
                        raise _TopicDeletedError(op.route) from exc
                    unavailable = last_error = exc
                    continue
                except Forbidden as exc:
                    unavailable = exc
                    self._outbox.quarantine(candidate, op.route.chat_id)
                    last_error = exc
                    continue
                except BadRequest as exc:
                    msg_lower = str(exc).lower()
                    # Payload/HTML errors are handled by the caller.
                    if "can't parse entities" in msg_lower or "too long" in msg_lower:
                        raise
                    replied = (
                        "message to be replied not found" in msg_lower
                        or "reply message not found" in msg_lower
                    )
                    if replied and anchor and anchor != op.reply_to_message_id:
                        # The topic root or an own receipt: try another
                        # anchor or sender. Never a topic-deletion vote.
                        self._outbox.anchor_missing(op.route, self._outbox.sender_id(candidate), anchor)
                        last_error = exc
                        break
                    if op.reply_to_message_id is not None and replied:
                        logger.info(
                            "Telegram reply target missing route=%s reply_to=%s; retrying with the topic anchor",
                            op.route,
                            op.reply_to_message_id,
                        )
                        op.reply_to_message_id = None
                        break
                    if (
                        "not enough rights" in msg_lower
                        or "chat not found" in msg_lower
                        or "bot is not a member" in msg_lower
                    ):
                        unavailable = exc
                        self._outbox.quarantine(candidate, op.route.chat_id)
                        last_error = exc
                        continue
                    if (
                        "message thread not found" in msg_lower
                        or "topic_deleted" in msg_lower
                        or "topic_closed" in msg_lower
                    ):
                        # ops-641.3: Telegram reports existing topics as missing
                        # transiently (mostly seconds after creation), and only
                        # for some senders; ask the other senders before
                        # concluding the topic is gone.
                        logger.warning(
                            "Topic reported deleted/closed for route=%s by sender %d/%d: %s",
                            op.route,
                            sender_number,
                            len(candidates),
                            exc,
                        )
                        self._outbox.thread_missing(op.route)
                        topic_missing_exc = exc
                        last_error = exc
                        continue
                    raise
                except TelegramError as exc:
                    attempt += 1
                    if max_attempts is not None and attempt >= max_attempts:
                        raise
                    delay = min(30.0, 2 ** min(attempt, 5))
                    logger.warning(
                        "Telegram send failed route=%s attempt=%d retry_in=%.1fs: %s",
                        op.route, attempt, delay, exc,
                    )
                    await asyncio.sleep(delay)
                    last_error = exc
                    break
            else:
                if anchorless and topic_missing_exc is None:
                    # No remaining sender can address any message in the
                    # topic and none reported it missing: a backoff, not a
                    # vote. Beside a 'thread not found' vote, an anchorless
                    # sender abstains, so it cannot block retirement.
                    attempt += 1
                    if max_attempts is not None and attempt >= max_attempts and last_error is not None:
                        raise last_error
                    await asyncio.sleep(self._outbox.anchor_round(op.route))
                    continue
                if topic_missing_exc is not None and unavailable is not None:
                    # A partial round is a transport failure, never a missing
                    # vote. Retry the whole pool with bounded backoff.
                    attempt += 1
                    if attempt >= (max_attempts or 6):
                        raise unavailable
                    await asyncio.sleep(min(30, 2 ** min(attempt, 5)))
                    continue
                if topic_missing_exc is not None:
                    raise _TopicDeletedError(op.route) from topic_missing_exc
                if last_error is not None:
                    raise last_error
                raise RuntimeError("All Telegram sender candidates failed")

    async def _execute_delete_topic_with_retry(self, op: _TransportDeleteTopicOp) -> None:
        if op.route.thread_id is None:
            raise RuntimeError("Cannot delete General topic via transport delete")
        # Topic lifecycle operations require elevated chat permissions.
        # Keep them pinned to the primary polling bot to avoid sender-pool
        # members lacking admin rights (which causes noisy 400 failures).
        candidates = [op.fallback_bot] if op.fallback_bot is not None else []
        if not candidates:
            candidates = self._sender_candidates(fallback_bot=op.fallback_bot, chat_id=op.route.chat_id)
        if not candidates:
            raise RuntimeError("No Telegram sender bot available")
        attempt = 0
        last_error: Exception | None = None
        while True:
            for candidate in candidates:
                await self._wait_for_chat_send_slot(op.route.chat_id, sender=candidate, lifecycle=True)
                try:
                    await candidate.delete_forum_topic(
                        chat_id=op.route.chat_id,
                        message_thread_id=op.route.thread_id,
                    )
                    self._note_chat_send_success(op.route.chat_id)
                    return
                except RetryAfter as exc:
                    retry = exc.retry_after
                    delay = max(float(retry.total_seconds() if hasattr(retry, 'total_seconds') else retry), 1.0)
                    self._outbox.flood(self._outbox.sender_id(candidate), delay)
                    attempt += 1
                    self._chat_next_send_at[op.route.chat_id] = max(
                        self._chat_next_send_at.get(op.route.chat_id, 0.0),
                        time.monotonic() + delay,
                    )
                    self._note_chat_retry_after(op.route.chat_id, delay)
                    await asyncio.sleep(delay)
                    last_error = exc
                    break
                except TelegramError as exc:
                    attempt += 1
                    delay = min(30.0, 2 ** min(attempt, 5))
                    await asyncio.sleep(delay)
                    last_error = exc
                    break
            else:
                if last_error is not None:
                    raise last_error
                raise RuntimeError("All Telegram sender candidates failed for delete")

    async def _execute_create_topic_with_retry(self, op: _TransportCreateTopicOp):
        # Topic lifecycle operations require elevated chat permissions.
        # Keep them pinned to the primary polling bot to avoid sender-pool
        # members lacking admin rights (which causes noisy 400 failures).
        candidates = [op.fallback_bot] if op.fallback_bot is not None else []
        if not candidates:
            candidates = self._sender_candidates(fallback_bot=op.fallback_bot, chat_id=op.route.chat_id)
        if not candidates:
            raise RuntimeError("No Telegram sender bot available")
        attempt = 0
        last_error: Exception | None = None
        while True:
            for candidate in candidates:
                await self._wait_for_chat_send_slot(op.route.chat_id, sender=candidate, lifecycle=True, posts=True)
                try:
                    topic = await candidate.create_forum_topic(
                        chat_id=op.route.chat_id,
                        name=op.name,
                        icon_custom_emoji_id=op.icon_custom_emoji_id,
                    )
                    self._note_chat_send_success(op.route.chat_id)
                    return topic
                except RetryAfter as exc:
                    retry = exc.retry_after
                    delay = max(float(retry.total_seconds() if hasattr(retry, 'total_seconds') else retry), 1.0)
                    self._outbox.flood(self._outbox.sender_id(candidate), delay)
                    attempt += 1
                    if attempt >= _TOPIC_CREATE_MAX_ATTEMPTS:
                        raise RuntimeError(
                            f"Failed to create forum topic '{op.name}' in chat {op.route.chat_id} "
                            f"after {attempt} attempts: {exc}"
                        ) from exc
                    self._chat_next_send_at[op.route.chat_id] = max(
                        self._chat_next_send_at.get(op.route.chat_id, 0.0),
                        time.monotonic() + delay,
                    )
                    self._note_chat_retry_after(op.route.chat_id, delay)
                    logger.warning(
                        "Telegram create_forum_topic rate limit route=%s attempt=%d retry_in=%.1fs",
                        op.route,
                        attempt,
                        delay,
                    )
                    await asyncio.sleep(delay)
                    last_error = exc
                    break
                except TelegramError as exc:
                    attempt += 1
                    if isinstance(exc, BadRequest):
                        raise RuntimeError(
                            f"Failed to create forum topic '{op.name}' in chat {op.route.chat_id}: {exc}. "
                            "AgentTask/ForkTask cannot continue without creating the child topic."
                        ) from exc
                    if attempt >= _TOPIC_CREATE_MAX_ATTEMPTS:
                        raise RuntimeError(
                            f"Failed to create forum topic '{op.name}' in chat {op.route.chat_id} "
                            f"after {attempt} attempts: {exc}"
                        ) from exc
                    delay = min(30.0, 2 ** min(attempt, 5))
                    logger.warning(
                        "Telegram create_forum_topic failed route=%s attempt=%d retry_in=%.1fs: %s",
                        op.route,
                        attempt,
                        delay,
                        exc,
                    )
                    await asyncio.sleep(delay)
                    last_error = exc
                    break
            else:
                if last_error is not None:
                    raise last_error
                raise RuntimeError("All Telegram sender candidates failed for create_topic")

    async def _enqueue_send(
        self,
        *,
        route: TelegramRoute,
        text: str,
        disable_notification: bool,
        parse_mode: ParseMode | None,
        reply_to_message_id: int | None,
        fallback_bot: Any | None,
        priority: int,
        max_attempts: int | None = None,
    ):
        # ops-641.3: a "topic missing" answer is often transient (103 of 151
        # such answers 2026-11-28..12-01 were followed by successful sends to
        # the same topic). Re-check after delays, outside the shared transport
        # worker, before dropping a live agent's route state.
        confirm_delays = tuple(getattr(self, "_topic_missing_confirm_delays", (3.0, 10.0)))
        # One logical send owns its original sequence cutoff, including
        # recheck waits. No sender slot is held while this topic sleeps.
        async with self._outbox.confirmation(route):
            check = 0
            while True:
                try:
                    return await self._send_confirmed(_TransportSendOp(
                        route, text, disable_notification, parse_mode, reply_to_message_id,
                        fallback_bot, max_attempts,
                    ), recheck=check > 0)
                except _TopicDeletedError:
                    if check < len(confirm_delays) and not self._outbox.is_lost(route):
                        delay = float(confirm_delays[check])
                        check += 1
                        logger.warning(
                            "Topic reported missing for route=%s; re-checking in %.1fs (%d/%d) before dropping route state",
                            route,
                            delay,
                            check,
                            len(confirm_delays),
                        )
                        await asyncio.sleep(delay)
                        # Ask every sender afresh in the recheck (review B3).
                        self._outbox.dead_anchors.pop(route, None)
                        continue
                    self._outbox.retire(route)
                    break
        # Teardown can cancel the caller or send to another topic.
        logger.warning("Topic deleted for route=%s — dropping route state and sending bounce-backs", route)
        await self._handle_confirmed_topic_loss(route)
        return None

    async def _enqueue_delete_topic(
        self,
        *,
        route: TelegramRoute,
        fallback_bot: Any | None,
        priority: int = _PRIORITY_SYSTEM,
    ) -> None:
        await self._ensure_transport_worker()
        future = asyncio.get_running_loop().create_future()
        self._increment_pending_chat_ops(route.chat_id)
        await self._transport_queue.put(
            _TransportEnvelope(
                priority=priority,
                sequence=self._next_transport_sequence(),
                op=_TransportDeleteTopicOp(
                    route=route,
                    fallback_bot=fallback_bot,
                    future=future,
                ),
            )
        )
        try:
            await future
        finally:
            await self._maybe_stop_transport_worker()

    async def _enqueue_create_topic(
        self,
        *,
        route: TelegramRoute,
        topic_name: str,
        icon_custom_emoji_id: str | None = None,
        fallback_bot: Any | None,
        priority: int = _PRIORITY_SYSTEM,
    ):
        await self._ensure_transport_worker()
        future = asyncio.get_running_loop().create_future()
        self._increment_pending_chat_ops(route.chat_id)
        await self._transport_queue.put(
            _TransportEnvelope(
                priority=priority,
                sequence=self._next_transport_sequence(),
                op=_TransportCreateTopicOp(
                    route=route,
                    name=topic_name,
                    icon_custom_emoji_id=icon_custom_emoji_id,
                    fallback_bot=fallback_bot,
                    future=future,
                ),
            )
        )
        try:
            return await future
        finally:
            await self._maybe_stop_transport_worker()

    async def _typing_loop(self, chat_id: int) -> None:
        try:
            while self._chat_pending_ops.get(chat_id, 0) or self._outbox.pending(chat_id):
                next_allowed = self._chat_next_send_at.get(chat_id, 0.0)
                now = time.monotonic()
                if next_allowed > now + 0.5:
                    await asyncio.sleep(min(next_allowed - now, self._typing_action_interval_seconds))
                    continue
                sender = None
                if self._sender_bots:
                    sender = self._sender_candidates(
                        fallback_bot=self._sender_bots[0], chat_id=chat_id
                    )[0]
                for state in self._states_by_route.values():
                    if state.route.chat_id == chat_id and state.last_bot is not None:
                        sender = state.last_bot
                        break
                if sender is not None and self._outbox.typing_slot(sender):
                    try:
                        await sender.send_chat_action(chat_id=chat_id, action=ChatAction.TYPING)
                    except RetryAfter as exc:
                        self._outbox.flood(self._outbox.sender_id(sender), exc.retry_after)
                    except Exception:
                        logger.debug("typing action failed chat_id=%s", chat_id, exc_info=True)
                await asyncio.sleep(self._typing_action_interval_seconds)
        finally:
            self._typing_tasks.pop(chat_id, None)

    async def _transport_worker_loop(self) -> None:
        while True:
            try:
                envelope = await self._transport_queue.get()
                op = envelope.op
                try:
                    if isinstance(op, _TransportDeleteTopicOp):
                        result = await self._execute_delete_topic_with_retry(op)
                    else:
                        result = await self._execute_create_topic_with_retry(op)
                    if not op.future.done():
                        op.future.set_result(result)
                except Exception as exc:
                    if not op.future.done():
                        op.future.set_exception(exc)
                finally:
                    chat_id = op.route.chat_id
                    self._decrement_pending_chat_ops(chat_id)
                    self._transport_queue.task_done()
            except asyncio.CancelledError:
                break
            except Exception:
                logger.exception("Transport worker loop failed")

    def _route_for_message(self, message) -> TelegramRoute:
        thread_id = getattr(message, "message_thread_id", None)
        if not isinstance(thread_id, int):
            reply_to = getattr(message, "reply_to_message", None)
            if reply_to is not None:
                reply_thread = getattr(reply_to, "message_thread_id", None)
                if isinstance(reply_thread, int):
                    thread_id = reply_thread
        if not isinstance(thread_id, int):
            reply_to = getattr(message, "reply_to", None)
            if reply_to is not None and getattr(reply_to, "forum_topic", False):
                top_id = getattr(reply_to, "reply_to_top_id", None)
                if isinstance(top_id, int):
                    thread_id = top_id
                else:
                    reply_to_msg_id = getattr(reply_to, "reply_to_msg_id", None)
                    if isinstance(reply_to_msg_id, int):
                        thread_id = reply_to_msg_id
        return TelegramRoute(chat_id=message.chat_id, thread_id=thread_id if isinstance(thread_id, int) else None)

    def _default_topic_title(self, route: TelegramRoute) -> str:
        if route.thread_id is None:
            return self._chat_titles.get(route.chat_id) or "General"
        return f"Topic {route.thread_id}"

    @staticmethod
    def _safe_int(value: Any, default: int) -> int:
        try:
            return int(value)
        except (TypeError, ValueError):
            return int(default)

    def _load_settings_payload(self, name: str = "settings.json") -> dict[str, Any] | None:
        settings_path = self._config.claude_path / name
        if not settings_path.exists():
            return None
        try:
            loaded = json.loads(settings_path.read_text(encoding="utf-8"))
        except Exception:
            logger.warning("Failed parsing settings file at %s", settings_path, exc_info=True)
            return None
        return loaded if isinstance(loaded, dict) else None

    def _load_default_new_chat_hooks(
        self,
        settings: dict[str, Any] | None,
    ) -> dict[str, str] | None:
        if not isinstance(settings, dict):
            return None
        obs = settings.get("obs")
        if not isinstance(obs, dict):
            return None
        sessions = obs.get("sessions")
        if not isinstance(sessions, dict):
            return None
        defaults = sessions.get("defaults")
        if not isinstance(defaults, dict):
            return None
        hooks = defaults.get("hooks")
        if not isinstance(hooks, dict):
            return None

        normalized: dict[str, str] = {}
        for event_name, spec in hooks.items():
            if not isinstance(event_name, str) or not event_name.strip():
                logger.warning("Ignoring obs.sessions.defaults.hooks entry with invalid event name")
                continue
            if not isinstance(spec, str) or not spec.strip():
                logger.warning(
                    "Ignoring obs.sessions.defaults.hooks.%s: hook spec must be a non-empty string",
                    event_name,
                )
                continue
            normalized[event_name.strip()] = spec.strip()
        return normalized or None

    def _load_schedule_retry_policy(self, settings: dict[str, Any] | None) -> tuple[int, int]:
        max_attempts = 0
        delay_seconds = 30
        if not isinstance(settings, dict):
            return max_attempts, delay_seconds
        obs = settings.get("obs")
        if not isinstance(obs, dict):
            return max_attempts, delay_seconds
        scheduling = obs.get("scheduling")
        if not isinstance(scheduling, dict):
            return max_attempts, delay_seconds
        retry = scheduling.get("retry")
        if not isinstance(retry, dict):
            return max_attempts, delay_seconds
        max_attempts = max(self._safe_int(retry.get("max_attempts"), 0), 0)
        delay_seconds = max(self._safe_int(retry.get("delay_seconds"), 30), 1)
        return max_attempts, delay_seconds

    def _parse_default_schedule_template(
        self,
        default_schedule: dict[str, Any],
        *,
        source_label: str,
    ) -> _DefaultScheduleTemplate | None:
        if default_schedule.get("enabled") is False:
            return None
        prompt = str(default_schedule.get("prompt") or "").strip()
        if not prompt:
            logger.warning("Ignoring %s: prompt is required", source_label)
            return None

        schedule_mode = str(default_schedule.get("schedule_mode") or "").strip().lower()
        cron_expr = str(default_schedule.get("cron") or "").strip() or None
        interval_seconds_raw = default_schedule.get("interval_seconds")
        interval_seconds: int | None = None
        if interval_seconds_raw is not None:
            try:
                interval_seconds = int(interval_seconds_raw)
            except (TypeError, ValueError):
                logger.warning("Ignoring %s: interval_seconds must be an integer", source_label)
                return None
            if interval_seconds < 0:
                logger.warning("Ignoring %s: interval_seconds must be non-negative", source_label)
                return None
        if not schedule_mode:
            if interval_seconds is not None:
                schedule_mode = "interval"
            elif cron_expr:
                schedule_mode = "cron"
        if schedule_mode not in {"interval", "cron"}:
            logger.warning("Ignoring %s: schedule_mode must be interval or cron", source_label)
            return None
        if schedule_mode == "interval" and interval_seconds is None:
            logger.warning("Ignoring %s: interval_seconds is required for interval mode", source_label)
            return None
        if schedule_mode == "cron":
            if not cron_expr:
                logger.warning("Ignoring %s: cron is required for cron mode", source_label)
                return None
            if croniter is None:
                logger.warning("Ignoring %s: croniter is required for cron mode", source_label)
                return None
            try:
                self._next_cron_fire_ts(cron_expr=cron_expr, base_ts=time.time())
            except ValueError:
                logger.warning("Ignoring %s: invalid cron expression %s", source_label, cron_expr)
                return None

        reset_session_raw = default_schedule.get("reset_session")
        reset_session = bool(reset_session_raw) if isinstance(reset_session_raw, bool) else False
        if reset_session_raw is None:
            run_mode = str(default_schedule.get("run_mode") or "").strip().lower()
            if run_mode in {"continue", "reset_session"}:
                reset_session = run_mode == "reset_session"
            elif run_mode:
                logger.warning("Ignoring %s: unsupported run_mode %s", source_label, run_mode)
                return None

        max_runs_raw = default_schedule.get("max_runs")
        max_runs: int = 1
        if max_runs_raw is not None:
            try:
                max_runs = int(max_runs_raw)
            except (TypeError, ValueError):
                logger.warning("Ignoring %s: max_runs must be an integer", source_label)
                return None
            if max_runs <= 0:
                logger.warning("Ignoring %s: max_runs must be positive", source_label)
                return None

        from_raw = str(default_schedule.get("from") or "").strip() or None
        until_raw = str(default_schedule.get("until") or "").strip() or None
        try:
            from_ts = self._parse_rfc3339_timestamp(from_raw)
            until_ts = self._parse_rfc3339_timestamp(until_raw)
        except ValueError:
            logger.warning("Ignoring %s: from/until must be RFC3339 timestamp", source_label)
            return None
        if from_ts is not None and until_ts is not None and from_ts > until_ts:
            logger.warning("Ignoring %s: from must be <= until", source_label)
            return None

        inherit_mode = str(default_schedule.get("inherit") or "none").strip().lower() or "none"
        if inherit_mode not in {"none", "fork", "all"}:
            logger.warning("Ignoring %s: inherit must be none, fork, or all", source_label)
            return None

        return _DefaultScheduleTemplate(
            schedule_mode=schedule_mode,
            cron_expr=cron_expr,
            interval_seconds=interval_seconds,
            prompt=prompt,
            reset_session=reset_session,
            recurring=max_runs != 1,
            description=str(default_schedule.get("description") or "").strip() or None,
            max_runs=max_runs,
            from_ts=from_ts,
            until_ts=until_ts,
            inherit_mode=inherit_mode,
            max_retry_attempts=self._schedule_retry_max_attempts,
            retry_delay_seconds=self._schedule_retry_delay_seconds,
        )

    def _load_default_schedule_template(self, settings: dict[str, Any] | None) -> _DefaultScheduleTemplate | None:
        if not isinstance(settings, dict):
            return None

        obs = settings.get("obs")
        if isinstance(obs, dict):
            scheduling = obs.get("scheduling")
            if isinstance(scheduling, dict):
                defaults = scheduling.get("defaults")
                if isinstance(defaults, dict):
                    if defaults.get("auto_create_on_session_start") is False:
                        return None
                    schedule = defaults.get("schedule")
                    if isinstance(schedule, dict):
                        return self._parse_default_schedule_template(
                            schedule,
                            source_label="obs.scheduling.defaults.schedule",
                        )

        obs_agent = settings.get("obs_agent")
        if not isinstance(obs_agent, dict):
            return None
        schedule_defaults = obs_agent.get("schedule_defaults")
        if not isinstance(schedule_defaults, dict):
            return None
        if schedule_defaults.get("auto_create_on_session_start") is False:
            return None
        legacy = schedule_defaults.get("default_interval")
        if not isinstance(legacy, dict):
            return None
        logger.warning(
            "settings.json uses deprecated obs_agent.schedule_defaults; migrate to obs.scheduling.defaults"
        )
        normalized = dict(legacy)
        if "schedule_mode" not in normalized:
            normalized["schedule_mode"] = "interval"
        return self._parse_default_schedule_template(
            normalized,
            source_label="obs_agent.schedule_defaults.default_interval",
        )

    def _maybe_seed_default_schedule(self, *, route: TelegramRoute) -> None:
        template = self._default_schedule_template
        if template is None:
            return
        if self._schedule_ids_by_route.get(route):
            return
        now = time.time()
        trigger_kind = "on_topic_stop"
        if template.schedule_mode == "cron":
            trigger_kind = "cron"
        elif template.interval_seconds and template.interval_seconds > 0:
            trigger_kind = "interval"
        record = _TopicScheduleRecord(
            schedule_id=uuid.uuid4().hex[:8],
            route=route,
            description=template.description,
            schedule_mode=template.schedule_mode,
            cron_expr=template.cron_expr,
            trigger_kind=trigger_kind,
            interval_seconds=template.interval_seconds,
            prompt=template.prompt,
            reset_session=template.reset_session,
            recurring=template.recurring,
            enabled=True,
            run_count=0,
            max_runs=template.max_runs,
            from_ts=template.from_ts,
            until_ts=template.until_ts,
            inherit_mode=template.inherit_mode,
            next_run_at=None,
            max_retry_attempts=template.max_retry_attempts,
            retry_delay_seconds=template.retry_delay_seconds,
            retry_attempt_count=0,
        )
        if record.trigger_kind in {"interval", "cron"}:
            try:
                record.next_run_at = self._next_timed_run_at(record, base_ts=now)
            except ValueError:
                logger.warning(
                    "Skipping default schedule due to invalid timing config route=%s mode=%s",
                    route,
                    record.schedule_mode,
                )
                return
        self._register_topic_schedule(record)
        logger.info(
            "Applied default schedule from settings route=%s mode=%s max_runs=%s",
            route,
            template.schedule_mode,
            template.max_runs,
        )

    def _topic_metadata_for_route(self, route: TelegramRoute) -> _TopicMetadata:
        return self._topic_metadata_by_route.get(route, _TopicMetadata())

    def _persist_state_for_route(self, route: TelegramRoute) -> None:
        state = self._states_by_route.get(route)
        if state is None:
            return
        last_inbound = self._last_inbound_message_id_by_route.get(route)
        session_id = state.session_id if isinstance(state.session_id, str) and state.session_id else None
        topic_title = state.topic_title if isinstance(state.topic_title, str) and state.topic_title else None
        topic_icon = (
            state.topic_icon_custom_emoji_id
            if isinstance(state.topic_icon_custom_emoji_id, str) and state.topic_icon_custom_emoji_id
            else None
        )
        child_fork_base_title = (
            state.child_fork_base_title
            if isinstance(state.child_fork_base_title, str) and state.child_fork_base_title
            else None
        )
        # Serialize user_hooks dict to JSON for persistence
        user_hooks_json: str | None = None
        if state.session_manager.user_hooks:
            try:
                user_hooks_json = json.dumps(state.session_manager.user_hooks, ensure_ascii=True)
            except (TypeError, ValueError):
                user_hooks_json = None
        explicit_env_json: str | None = None
        if state.session_manager.explicit_env_overrides:
            try:
                explicit_env_json = json.dumps(
                    state.session_manager.explicit_env_overrides, ensure_ascii=True, sort_keys=True
                )
            except (TypeError, ValueError):
                explicit_env_json = None
        self._state_store.upsert_route_state(
            chat_id=route.chat_id,
            thread_id=route.thread_id,
            session_id=session_id,
            topic_title=topic_title,
            topic_icon_custom_emoji_id=topic_icon,
            child_fork_count=state.child_fork_count,
            child_fork_base_title=child_fork_base_title,
            notify_on_completion=state.notify_on_completion,
            last_inbound_message_id=last_inbound,
            agent_lineage=state.agent_lineage,
            pending_obs_bootstrap=state.pending_obs_bootstrap,
            # What the session runs on (outside readers), and the choice as given (OBS).
            model_override=(
                state.session_manager.effective_model if state.session_manager.model_override else None
            ),
            model_request=state.session_manager.model_override,
            user_hooks_json=user_hooks_json,
            effort_override=state.session_manager.effort_override,
            explicit_env_json=explicit_env_json,
            spark_night_pi=state.spark_night_pi,
            idle_reset_pending=state.idle_reset_pending,
        )

    def _restore_state_from_store(self, *, deferred_projections=None) -> None:
        # SQLite and route maps are synchronous. Runtime startup takes only
        # the file projection off-loop; standalone restores publish it inline.
        snapshot = self._state_store.load_snapshot()
        self._outage_inbox_floor = self._compute_outage_inbox_floor()
        # A maintenance marker or crash snapshot (and no kill-switch sentinel)
        # means the previous daemon did not go down by the kill switch. Only
        # then are late parent callbacks owed (vault-u3b.35), and only for runs
        # cut off by *this* outage: in flight in the previous daemon (listed by
        # its last marker/snapshot) or launched after that file was written.
        # Children left over from older outages never are (vault-u3b.81). Unlike
        # the inbox floor, the marker's age does not matter here (obs-105).
        owed_scope = self._last_outage_inflight_scope()
        # The version each session runs on: recorded ones, then each route's stored resolved
        # id for its current session (what it has been running), saved in one transaction.
        _session_mod.install_session_model_store(
            self._state_store.load_session_models(), self._state_store.save_session_model
        )
        _session_mod.install_session_effort_saver(self._state_store.save_session_effort)
        seeded = _session_mod.seed_session_models({
            entry.session_id: entry.model_override
            for entry in snapshot.route_states
            if entry.session_id and entry.model_override
        })
        if seeded:
            self._state_store.save_session_models(seeded)
        for entry in snapshot.route_states:
            route = TelegramRoute(chat_id=entry.chat_id, thread_id=entry.thread_id)
            if entry.topic_title or entry.topic_icon_custom_emoji_id:
                self._topic_metadata_by_route[route] = _TopicMetadata(
                    title=entry.topic_title,
                    icon_custom_emoji_id=entry.topic_icon_custom_emoji_id,
                )
            state = self._build_session_state(route, topic_title=entry.topic_title)
            state.topic_title = (
                entry.topic_title
                or state.topic_title
                or self._default_topic_title(route)
            )
            state.topic_icon_custom_emoji_id = entry.topic_icon_custom_emoji_id
            state.child_fork_count = max(entry.child_fork_count, 0)
            state.child_fork_base_title = entry.child_fork_base_title
            state.notify_on_completion = entry.notify_on_completion
            state.agent_lineage = entry.agent_lineage
            state.pending_obs_bootstrap = entry.pending_obs_bootstrap
            state.spark_night_pi = entry.spark_night_pi
            state.idle_reset_pending = entry.idle_reset_pending
            # Restore model_override and user_hooks for non-Claude sessions
            request = entry.model_request
            if request and entry.model_request_for != entry.model_override:
                # Code that does not know model_request changed the model meanwhile (a rollback
                # and roll-forward): model_override is the current choice.
                request = None
            if request or entry.model_override:
                state.session_manager.model_override = request or entry.model_override
            if entry.effort_override:
                from obs_agent.effort import normalize_effort

                try:
                    state.session_manager.effort_override = normalize_effort(entry.effort_override)
                except ValueError:
                    logger.warning("Ignoring invalid persisted effort for route=%s", route)
            if entry.user_hooks_json:
                try:
                    state.session_manager.user_hooks = json.loads(entry.user_hooks_json)
                except (json.JSONDecodeError, TypeError):
                    pass
            if entry.explicit_env_json:
                try:
                    loaded_env = json.loads(entry.explicit_env_json)
                except (json.JSONDecodeError, TypeError):
                    loaded_env = None
                if isinstance(loaded_env, dict):
                    state.session_manager.explicit_env_overrides = {
                        str(key): str(value) for key, value in loaded_env.items()
                    }
                    state.session_manager.set_sdk_env_overrides(
                        dict(state.session_manager.explicit_env_overrides)
                    )
            restored_bootstrap = None
            if entry.pending_obs_bootstrap:
                try:
                    restored_bootstrap = parse_obs_bootstrap_xml(entry.pending_obs_bootstrap)
                except Exception:
                    restored_bootstrap = None
                if (
                    state.agent_lineage is None
                    and restored_bootstrap is not None
                    and restored_bootstrap.lineage
                ):
                    state.agent_lineage = restored_bootstrap.lineage

            # Rebuild stable team identity from persisted bootstrap, environment,
            # or lineage without scanning thousands of historical JSONLs.
            projection = None
            if entry.pending_obs_bootstrap is None and state.agent_lineage and entry.session_id:
                # vault-mngu / obs-15 P5-3: an inline reply-fork adopts the agent's
                # identity without priming a bootstrap, so nothing identity-bearing
                # is persisted for the route. Recover it from the active session's
                # JSONL (its copied history carries the agent's own bootstrap)
                # instead of defaulting to a fresh, current-time root team key.
                # Scoped to these routes only, so restore still avoids scanning
                # every historical JSONL.
                state.session_manager.set_session_id(entry.session_id)
                projection = self._state_inbox_projection(
                    state,
                    allow_jsonl_lookup=True,
                    allow_default_projection=False,
                )
                if projection is not None:
                    logger.info(
                        "[inline_fork] restore: identity recovered from session jsonl "
                        "(route=%s session=%s team=%s agent=%s)",
                        route,
                        entry.session_id,
                        projection[0],
                        projection[1],
                    )
                else:
                    logger.info(
                        "[inline_fork] restore: no identity in session jsonl; default projection "
                        "(route=%s session=%s)",
                        route,
                        entry.session_id,
                    )
            if projection is None:
                projection = self._state_inbox_projection(
                    state,
                    allow_jsonl_lookup=False,
                    allow_default_projection=True,
                )
            if projection is not None:
                state.session_manager.set_sdk_env_overrides(
                    self._with_explicit_env(
                        state,
                        self._build_team_worker_env(
                            team_name=projection[0],
                            agent_name=projection[1],
                        ),
                    )
                )
            if entry.session_id:
                state.session_manager.set_session_id(entry.session_id)
                self._route_by_session_id[entry.session_id] = route
            self._states_by_route[route] = state
            self._upsert_route_inbox_target(
                state,
                allow_jsonl_lookup=False,
                persist_projection_config=False,
            )
            if entry.last_inbound_message_id is not None:
                self._last_inbound_message_id_by_route[route] = entry.last_inbound_message_id

        for entry in snapshot.message_bindings:
            route = TelegramRoute(
                chat_id=entry.route_chat_id,
                thread_id=entry.route_thread_id,
            )
            self._message_map[(entry.chat_id, entry.message_id)] = _TelegramMessageBinding(
                jsonl_uuid=entry.jsonl_uuid,
                session_id=entry.session_id,
                role=entry.role,
                route=route,
            )

        for entry in snapshot.system_messages:
            key = (entry.chat_id, entry.message_id)
            route = TelegramRoute(
                chat_id=entry.route_chat_id,
                thread_id=entry.route_thread_id,
            )
            self._system_message_ids.add(key)
            self._system_message_routes[key] = route

        self._session_heads.update(snapshot.session_heads)

        for entry in snapshot.topic_schedules:
            if str(entry.schedule_id).startswith("reply-wake-"):
                self._state_store.delete_topic_schedule(schedule_id=entry.schedule_id)
                continue
            route = TelegramRoute(chat_id=entry.chat_id, thread_id=entry.thread_id)
            record = _TopicScheduleRecord(
                schedule_id=entry.schedule_id,
                route=route,
                description=entry.description,
                schedule_mode=entry.schedule_mode,
                cron_expr=entry.cron_expr,
                trigger_kind=entry.trigger_kind,
                interval_seconds=entry.interval_seconds,
                prompt=entry.prompt,
                reset_session=(entry.run_mode == "reset_session"),
                recurring=entry.recurring,
                enabled=entry.enabled,
                run_count=entry.run_count,
                max_runs=entry.max_runs,
                from_ts=entry.from_ts,
                until_ts=entry.until_ts,
                inherit_mode=entry.inherit_mode,
                next_run_at=entry.next_run_at,
                last_run_at=entry.last_run_at,
                last_success_at=entry.last_success_at,
                last_error=entry.last_error,
                max_retry_attempts=entry.max_retry_attempts,
                retry_delay_seconds=entry.retry_delay_seconds,
                retry_attempt_count=entry.retry_attempt_count,
                prompt_file=entry.prompt_file,
                generation=entry.generation,
            )
            if record.last_error and record.last_error.startswith(_SCHEDULE_IN_PROGRESS_PREFIX):
                # ops-29: the previous process died mid-run; this fire is still due and re-fires.
                started = record.last_error[len(_SCHEDULE_IN_PROGRESS_PREFIX):]
                record.last_error = (
                    f"{_SCHEDULE_INTERRUPTED_PREFIX}{started} did not finish before OBS "
                    "restarted; the fire is retried"
                )
                logger.info(
                    "[schedule_interrupted] schedule_id=%s route=%s started=%s next_run_at=%s",
                    record.schedule_id,
                    route,
                    started,
                    entry.next_run_at,
                )
            if record.enabled and not self._schedule_is_exhausted(record, time.time()):
                self._ensure_topic_schedule_owner(record)
            self._topic_schedules_by_id[record.schedule_id] = record
            self._schedule_ids_by_route.setdefault(route, set()).add(record.schedule_id)

        try:
            ownership = _schedule_scope.ScheduleOwnership.load(self._config.vault_path)
            self._schedule_owner_sweep_pending = any("owners map unreadable" in error for error in ownership.load_errors)
        except Exception:
            self._schedule_owner_sweep_pending = True
            logger.warning("Unable to inspect stale schedule ownership during restore", exc_info=True)
        else:
            for sid in ownership.owners.keys() - self._topic_schedules_by_id.keys():
                self._retire_topic_schedule_owner(sid)

        # ops-1028.3: restore rewrote every handle's rows one autocommit at a time
        # and rewrote its team's config.json once per handle (~27 GB of JSON for
        # 16k handles, ~6 of the ~8 startup minutes). Commit the rows once and
        # write each team config once, only if it changed. Every row is still
        # rewritten in load order, so updated_at keeps its order and its role
        # as the retention keep-alive.
        projection_batch: dict[str, list[tuple[str, str | None, dict[str, Any] | None]]] = {}
        restore_started = time.monotonic()
        self._team_projection_batch = projection_batch
        try:
            with self._state_store.transaction():
                self._restore_task_handles(snapshot.task_handle_states, owed_scope)
        finally:
            self._team_projection_batch = None
        logger.info("[restore] %d task handles in %.1fs", len(snapshot.task_handle_states),
                    time.monotonic() - restore_started)
        if deferred_projections is None:
            self._team_projection_written.update(self._flush_team_projection_batch(projection_batch))
        else:
            deferred_projections.update(projection_batch)

        restored_inbox_keys: set[tuple[str, str]] = set()
        for key in self._team_worker_records:
            restored_inbox_keys.add(key)
        for key in self._route_inbox_targets:
            restored_inbox_keys.add(key)

        for entry in snapshot.team_worker_states:
            if entry.task_id in self._fork_tasks_by_id:
                continue
            key = self._team_worker_key(entry.team_name, entry.agent_name)
            if key is None:
                continue
            child_route = TelegramRoute(
                chat_id=entry.child_chat_id,
                thread_id=entry.child_thread_id,
            )
            child_state = self._states_by_route.get(child_route)
            if child_state is None:
                child_state = self._build_session_state(child_route)
                self._states_by_route[child_route] = child_state
            if entry.child_session_id and child_state.session_id != entry.child_session_id:
                child_state.session_manager.set_session_id(entry.child_session_id)
                self._route_by_session_id[entry.child_session_id] = child_route

            restored_idle_ready = entry.idle_ready
            if not restored_idle_ready and entry.status not in {"failed", "stopped"}:
                # Pragmatic restart policy: if we cannot prove terminal shutdown,
                # restore as idle-ready so teammate messages can wake the worker.
                restored_idle_ready = True

            record = _ForkTaskRecord(
                task_id=entry.task_id,
                parent_route=child_route,
                parent_session_id_at_launch=entry.child_session_id,
                parent_source_uuid=self._session_heads.get(entry.child_session_id, ""),
                child_route=child_route,
                child_session_id=entry.child_session_id,
                prompt="",
                description=entry.description,
                status="completed" if restored_idle_ready else entry.status,
                is_fork=False,
                launch_tool_name="AgentTask",
                team_name=entry.team_name,
                agent_name=entry.agent_name,
                idle_ready=restored_idle_ready,
                emit_parent_callback=False,
            )
            self._fork_tasks_by_id[record.task_id] = record
            if record.parent_route != record.child_route:
                self._task_launch_parent.setdefault(record.task_id, record.parent_route)
            self._team_worker_records[key] = record.task_id
            self._fork_task_by_child_route[child_route] = record.task_id
            child_state.session_manager.set_sdk_env_overrides(
                self._with_explicit_env(
                    child_state,
                    self._build_team_worker_env(
                        team_name=record.team_name,
                        agent_name=record.agent_name,
                    ),
                )
            )
            self._upsert_route_inbox_target(
                child_state,
                allow_jsonl_lookup=False,
                persist_projection_config=False,
            )
            restored_inbox_keys.add(key)

        self._mark_restored_team_inboxes_read(restored_inbox_keys)

    def _restore_task_handles(self, entries, owed_scope) -> None:
        for entry in entries:
            child_route = TelegramRoute(
                chat_id=entry.child_chat_id,
                thread_id=entry.child_thread_id,
            )
            parent_route = TelegramRoute(
                chat_id=entry.parent_chat_id,
                thread_id=entry.parent_thread_id,
            )
            child_state = self._states_by_route.get(child_route)
            if child_state is None:
                child_state = self._build_session_state(child_route)
                self._states_by_route[child_route] = child_state
            if entry.child_session_id and child_state.session_id != entry.child_session_id:
                child_state.session_manager.set_session_id(entry.child_session_id)
                self._route_by_session_id[entry.child_session_id] = child_route

            record = _ForkTaskRecord(
                task_id=entry.task_id,
                parent_route=parent_route,
                parent_session_id_at_launch=entry.parent_session_id_at_launch or entry.child_session_id,
                parent_source_uuid=entry.parent_source_uuid or self._session_heads.get(entry.child_session_id, ""),
                child_route=child_route,
                child_session_id=entry.child_session_id,
                prompt="",
                description=entry.description,
                timeout_ms=entry.timeout_ms,
                max_turns=entry.max_turns,
                status=entry.status or "completed",
                created_at=entry.created_at or time.time(),
                completed_at=entry.completed_at,
                launch_parent_message_id=entry.launch_parent_message_id,
                launch_child_message_id=entry.launch_child_message_id,
                child_completion_message_id=entry.child_completion_message_id,
                parent_callback_message_id=entry.parent_callback_message_id,
                error=entry.error,
                terminal_request=entry.terminal_request,
                result_text=entry.result_text,
                is_fork=entry.is_fork,
                launch_tool_name=entry.launch_tool_name or ("ForkTask" if entry.is_fork else "AgentTask"),
                team_name=entry.team_name,
                agent_name=entry.agent_name,
                idle_ready=entry.idle_ready,
                emit_parent_callback=False,
                notify_parent_on_completion=entry.notify_parent_on_completion,
                hold_parent_notice=entry.hold_parent_notice,
                parent_callback_discarded=entry.parent_callback_discarded,
            )
            if (entry.created_at or 0.0) >= time.time() - 86400:
                # vault-6dmhk.1: a restart restoring a recent handle is not a launch.
                try:
                    self._state_store.record_task_handle_restore(task_id=entry.task_id)
                except Exception:  # noqa: BLE001 - audit evidence only; never blocks a restore
                    logger.warning("[restore] could not record restore of task_id=%s", entry.task_id, exc_info=True)
            record.callback_owed = (
                owed_scope is not None
                and not record.parent_callback_discarded
                and self._restored_record_owes_callback(record)
                and self._record_cut_off_by_last_outage(record, owed_scope)
            )
            if record.callback_owed:
                logger.warning(
                    "[restore] parent callback owed task_id=%s child=%s parent=%s",
                    record.task_id,
                    record.child_route,
                    record.parent_route,
                )
            if (record.status or "completed") not in {"completed", "failed", "stopped"} and not record.terminal_request:
                # obs-105: no run survives a restart, so an unfinished record is
                # not running. Show it as interrupted (idle, wakeable) instead of
                # "launched" forever; a resume re-arms it. In memory only: the
                # stored row changes when the record next changes (vault-u3b.81).
                record.status = "failed"
                record.error = _RESTART_INTERRUPTED_ERROR
                if record.team_name and record.agent_name:
                    record.idle_ready = True
            self._fork_tasks_by_id[record.task_id] = record
            if record.parent_route != record.child_route and not record.parent_callback_discarded:
                self._task_launch_parent.setdefault(record.task_id, record.parent_route)
            self._fork_task_by_child_route[child_route] = record.task_id
            if record.team_name and record.agent_name:
                child_state.session_manager.set_sdk_env_overrides(
                    self._with_explicit_env(
                        child_state,
                        self._build_team_worker_env(
                            team_name=record.team_name,
                            agent_name=record.agent_name,
                ),
                    )
                )
            self._upsert_route_inbox_target(
                child_state,
                allow_jsonl_lookup=False,
                persist_projection_config=False,
            )
            key = self._team_worker_key(record.team_name, record.agent_name)
            if key is not None:
                self._team_worker_records[key] = record.task_id
                self._register_team_worker_record(record, restoring=True)

    @staticmethod
    def _restored_record_owes_callback(record: _ForkTaskRecord) -> bool:
        """True when a restored child was cut off mid-run before its parent heard back.

        Persisted status stays ``launched`` until a run finishes; the finish
        path persists the terminal status together with the callback id. An
        inbox wake re-points ``parent_route`` at the child itself, so such runs
        never owed a parent anything, except a wake by the child's lineage
        parent, which points it at that parent and is owed like a launch.
        """
        return (
            (record.status or "completed") not in {"completed", "failed", "stopped"}
            and not record.terminal_request
            and record.parent_callback_message_id is None
            and record.parent_route != record.child_route
        )

    def _last_outage_inflight_scope(self) -> tuple[set[str], float] | None:
        """Runs in flight when the previous daemon last wrote its marker/snapshot.

        Returns ``(task_ids, written_at)`` from the fresh maintenance marker and,
        unless a kill-switch sentinel exists, the fresh crash snapshot. Both are
        written only by the daemon that just went down (each start consumes the
        previous files), so the set cannot reach back to an older outage.
        """
        # obs-105: no age limit here. Every start consumes the previous files, so
        # even a marker too old to auto-resume (host froze, slow start) still
        # names the runs the daemon that just went down was waiting on; their
        # parents must hear that they were cut off (2026-12-02: stale:989s).
        markers = [
            _maint.peek_marker(self._shutdown_marker_path(), max_age_seconds=None),
            _maint.peek_marker(self._maintenance_marker_path(), max_age_seconds=None),
        ]
        sentinel = os.environ.get(_maint.KILLSWITCH_SENTINEL_ENV)
        if not (sentinel and Path(sentinel).exists()):
            markers.append(_maint.peek_marker(self._crash_snapshot_path(), max_age_seconds=None))
        fresh = [marker for marker in markers if marker is not None]
        if not fresh:
            return None
        task_ids: set[str] = set()
        for marker in fresh:
            task_ids.update(marker.inflight_task_ids)
        return task_ids, max(marker.requested_at for marker in fresh)

    @staticmethod
    def _record_cut_off_by_last_outage(
        record: _ForkTaskRecord,
        scope: tuple[set[str], float],
    ) -> bool:
        """True when the run was live in the daemon that just went down.

        Either the previous daemon listed it as in flight (its parent was still
        waiting), or it was launched after that daemon's last snapshot write, so
        no snapshot could list it yet.
        """
        task_ids, written_at = scope
        if record.task_id in task_ids:
            return True
        return float(record.created_at or 0.0) >= written_at

    def _collect_inflight_task_ids(self) -> list[str]:
        """Fork/AgentTask runs whose parent has not heard back yet (for the marker)."""
        task_ids: set[str] = set()
        for state in self._states_by_route.values():
            task_ids.update(state.active_fork_task_ids)
        for task_id, run in self._fork_task_tasks.items():
            if not run.done():
                task_ids.add(task_id)
        # obs-113: a child still waiting to resume has not answered its parent.
        task_ids.update(entry.task_id for entry in self._pending_resume_entries.values() if entry.task_id)
        return sorted(
            task_id
            for task_id in task_ids
            if (record := self._fork_tasks_by_id.get(task_id)) is not None
            and record.parent_route != record.child_route
            and not record.terminal_request
        )

    def _owed_callback_deliverable(self, record: _ForkTaskRecord) -> bool:
        """An owed callback must not wake a parent that was stopped or is gone."""
        parent_state = self._get_state(record.parent_route, create=False)
        if parent_state is None:
            return False
        if parent_state.hook_state.stop_requested_at is not None:
            return False
        parent_task_id = self._fork_task_by_child_route.get(record.parent_route)
        parent_record = self._fork_tasks_by_id.get(parent_task_id) if parent_task_id else None
        if parent_record is not None and (
            parent_record.terminal_request or parent_record.status == "stopped"
        ):
            # /stop, /stop_branch or /stop_tree reached the parent.
            return False
        return True

    # ------------------------------------------------------------------
    # Opt-in maintenance restart (Daniel 2026-09-25; not the default).
    # Plain restart/stop is the kill switch: without a marker, nothing resumes.
    # ------------------------------------------------------------------

    def _maintenance_marker_path(self) -> Path:
        return _maint.marker_path(Path(self._config.telegram_state_db_path).parent)

    def _shutdown_marker_path(self) -> Path:
        return _maint.shutdown_marker_path(self._state_dir())

    def _state_model_name(self, state: TelegramSessionState) -> str:
        return str(state.session_manager.effective_model or self._config.model or "")

    # ------------------------------------------------------------------
    # R38 gate (obs-76.3): words of a route that reads Daniel's recordings
    # reach a non-local model only as a status shape. See r38_gate.py.

    def _r38_store(self) -> "_r38.R38Store":
        store = getattr(self, "_r38_store_obj", None)
        if store is None:
            store = _r38.R38Store(self._state_dir())
            self._r38_store_obj = store
        return store

    def _r38_route_is_local(self, route: TelegramRoute | None) -> bool:
        """By the route's actual model; a route OBS does not hold counts as hosted."""
        state = self._get_state(route, create=False) if route is not None else None
        return state is not None and _r38.is_local_model(self._state_model_name(state))

    def _r38_mode(self, route: TelegramRoute | None) -> str | None:
        if route is None:
            return None
        store = self._r38_store()
        mode = store.mode(store.route_key(route.chat_id, route.thread_id))
        if mode is None and store.degraded and self._r38_route_is_local(route):
            return _r38.MODE_STATUS
        return mode

    def _r38_log_text(self, route: TelegramRoute | None, text: str | None, limit: int) -> str:
        """Text for an OBS log line. No local-model agent's words reach the log, marked or not:
        local agents read Daniel's recordings, and hosted agents read this log (obs-76.3; trunk
        2026-12-10 19:19Z). Hosted agents' text is logged as before."""
        text = text or ""
        try:
            marked = self._r38_route_is_local(route) or self._r38_mode(route) is not None
        except Exception:
            marked = True
        return f"<r38: {len(text)} chars withheld>" if marked else text[:limit]

    async def _may_send_before_tool(self, state: TelegramSessionState, text: str) -> bool:
        """Ask the vault's try-first check about a text a tool call follows. A local or recording agent's words go to
        no other model (R38), and what cannot be placed is not checked: all of that is sent."""
        try:
            if not state.session_id or self._r38_route_is_local(state.route) or self._r38_mode(state.route) is not None:
                return True
            who = self._state_inbox_projection(state)
            if who is None:
                return True
        except Exception:
            logger.warning("[held_texts] not checked, sent route=%s", state.route, exc_info=True)
            return True
        return await held_texts.may_send(text, session_id=state.session_id, team=who[0], agent=who[1])

    def _r38_mark(self, route: TelegramRoute, mode: str, *, reason: str) -> None:
        store = self._r38_store()
        mode = store.mark(store.route_key(route.chat_id, route.thread_id), mode, reason=reason)
        state = self._get_state(route, create=False)
        if state is not None and state.session_id:
            store.mark(store.session_key(state.session_id), mode, reason=reason)

    def _r38_note_session(self, state: TelegramSessionState) -> None:
        """Remember every session id a marked route uses, so a later session_source fork of
        an old session is still marked after the route moved on (review B1)."""
        session_id = state.session_id
        if not session_id:
            return
        try:
            mode = self._r38_mode(state.route)
            if mode is not None:
                store = self._r38_store()
                store.mark(store.session_key(session_id), mode, reason="session of a marked route")
        except Exception:
            logger.error("[r38] could not record a marked route's session id", exc_info=True)

    def _r38_outbound(
        self,
        *,
        source: TelegramRoute | None,
        recipient: TelegramRoute | None,
        text: str | None,
        surface: str,
        sender: str,
        recipient_label: str,
    ) -> tuple[str | None, bool]:
        """Text from ``source`` as ``recipient`` may receive it, and whether the gate applied.

        Unmarked source: unchanged. Local recipient: unchanged, and the recipient is marked too,
        since it now holds the words. Anything else: only the status shape passes."""
        mode = self._r38_mode(source)
        if mode is None:
            return text, False
        if recipient is not None and recipient == source:
            return text, False
        if self._r38_route_is_local(recipient):
            if text:
                self._r38_mark(recipient, mode, reason=f"received {surface} from {sender}")
            return text, False
        return (
            self._r38_store().filter_outbound(
                text, mode, surface=surface, sender=sender, recipient=recipient_label
            ),
            True,
        )

    def _r38_launch_mode(
        self,
        *,
        parent_state: TelegramSessionState,
        child_model: str,
        env_override: dict[str, str] | None,
        source_session_id: str | None,
    ) -> tuple[str | None, dict[str, str] | None]:
        """Mode the child inherits, with the launch marker removed from its env.

        Raises before anything is created when a marked child would run on a hosted model."""
        env = dict(env_override) if env_override else None
        requested = _r38.parse_mode(env.pop(_r38.ENV_MARKER, None)) if env else None
        mode = _r38.stricter(requested, self._r38_mode(parent_state.route))
        if source_session_id and source_session_id != parent_state.session_id:
            store = self._r38_store()
            mode = _r38.stricter(mode, self._r38_mode(self._route_by_session_id.get(source_session_id)))
            mode = _r38.stricter(mode, store.mode(store.session_key(source_session_id)))
        if mode is not None and not _r38.is_local_model(child_model):
            raise RuntimeError(
                f"R38: this agent would read or inherit Daniel's recordings (marked {mode!r} by "
                f"{'the launch' if requested else 'its parent or fork source'}), so it must run on a "
                f"local model; {child_model!r} is hosted. Nothing was launched."
            )
        return mode, (env or None)

    def _collect_maintenance_entries(self, *, allow_jsonl_lookup: bool = True) -> list[_maint.ResumeEntry]:
        """Snapshot every route that is mid-turn right now.

        The periodic crash snapshot passes ``allow_jsonl_lookup=False`` so it
        never scans session JSONLs on the event loop; team/agent names in the
        entry are informational only.
        """
        entries: list[_maint.ResumeEntry] = []
        for route, state in list(self._states_by_route.items()):
            if not (state.busy or state.hook_state.execution_active):
                continue
            task_id = self._fork_task_by_child_route.get(route)
            record = self._fork_tasks_by_id.get(task_id) if task_id else None
            if record is not None and record.terminal_request:
                # /stop, /stop_branch or /stop_tree before the restart wins.
                continue
            if state.hook_state.stop_requested_at is not None or state.hook_state.stop_latched_at is not None:
                # A stop was requested for this turn (also plain trunk /stop),
                # or the route's task was stopped (obs-2).
                continue
            # A registered idle worker can run an ordinary human or queue
            # turn. Only a live launch owns a prompt and a parent callback.
            active_launch = record is not None and record.status == "launched"
            session_id = state.session_id
            inflight_prompt: str | None = None
            if (not session_id or state.inflight_first_turn) and not getattr(state.active_runner, 'has_source', False):
                # No transcript to resume yet, or maybe none: a new session's id
                # is known from the CLI's init message (vault-1i53), but until the
                # CLI writes the turn's first rows `--resume` fails. Keep the
                # turn's input so the resume can re-send it into a new session
                # instead of a bare "continue"; it resumes the transcript when
                # there is one.
                inflight_prompt = state.inflight_user_text
                if not inflight_prompt and active_launch and (record.prompt or record.prompt_file_content):
                    inflight_prompt = self._compose_prompt_file_context(
                        prompt=record.prompt,
                        prompt_file=record.prompt_file,
                        prompt_file_content=record.prompt_file_content,
                    )
            model = self._state_model_name(state)
            projection = self._state_inbox_projection(state, allow_jsonl_lookup=allow_jsonl_lookup)
            # vault-b22t: input still queued for a busy turn is carried too,
            # not only the route's pending list. Idle and stopped routes are
            # carried by _collect_kept_entries (vault-b22t.5).
            queued = [
                self._queued_entry(item)
                for item, _held in self._route_kept_items(state) + self._pending_parent_wake_items(route)
            ]
            entries.append(
                _maint.ResumeEntry(
                    chat_id=route.chat_id,
                    thread_id=route.thread_id,
                    session_id=session_id,
                    task_id=record.task_id if active_launch else None,
                    team_name=(record.team_name if record is not None else None)
                    or (projection[0] if projection is not None else None),
                    agent_name=(record.agent_name if record is not None else None)
                    or (projection[1] if projection is not None else None),
                    is_local=_maint.is_local_model(model),
                    model=model or None,
                    jsonl_head_uuid=self._session_heads.get(session_id or ""),
                    topic_title=state.topic_title,
                    queued=queued,
                    crash_resume_count=self._crash_resume_counts.get(route, 0),
                    inflight_prompt=inflight_prompt or None,
                    interactive_delivery=route in self._outbox.focus,
                    delivery_rank=self._outbox.focus.get(route, 0),
                    parent_rechecks=self._saved_rechecks(route),
                    answer_pending=state.answer_pending,
                )
            )
        # obs-113: a resume entry not yet handed to its turn is authoritative
        # for its route. While its resume is being prepared the route is
        # already claimed (busy), but its queued input and original request
        # are not on the route yet, so the live entry would lose them.
        entries = self._merge_superseded_resumes(entries)
        pending = self._pending_resume_snapshot({(e.chat_id, e.thread_id): e for e in entries})
        if pending:
            keys = {(e.chat_id, e.thread_id) for e in pending}
            entries = [e for e in entries if (e.chat_id, e.thread_id) not in keys] + pending
        return entries

    @staticmethod
    def _route_kept_items(state: TelegramSessionState) -> list[tuple[QueuedMessage, bool]]:
        """Every queued item the route holds, in delivery order, with whether it is held.

        Runner-owned batch first (taken from the route at the turn start or a
        boundary, not yet accepted by query()), then the route's pending list,
        the hook queue and notices that arrived after a stop. Items a running
        stopped turn will keep are held exactly as its end would hold them
        (non-human items it owns); post-stop arrivals never are.
        """
        runner = state.active_runner
        owned = list(getattr(runner, "remaining_pending", None) or []) if runner is not None else []
        stopping = bool(
            (state.busy or state.hook_state.execution_active)
            and (state.hook_state.stop_requested_at is not None or state.hook_state.stop_latched_at is not None)
        )
        items: list[tuple[QueuedMessage, bool]] = []
        seen: list[object] = []
        for raw, post_stop in [
            *((raw, False) for raw in owned),
            *((raw, False) for raw in state.pending_messages),
            *((raw, False) for raw in list(getattr(state.hook_state.message_queue, "_queue", ()))),
            *((raw, True) for raw in state.hook_state.post_stop_messages),
        ]:
            if any(raw is other for other in seen):
                continue
            seen.append(raw)
            item = coerce_queued_message(raw)
            if not (item.text or "").strip():
                continue
            held = item.stopped or any(raw is h for h in state.held_notices) or (
                stopping and not post_stop and not item.is_human
            )
            items.append((item, held))
        return items

    @staticmethod
    def _queued_entry(item: QueuedMessage, held: bool = False) -> _maint.QueuedEntry:
        return _maint.QueuedEntry(
            text=item.text,
            telegram_message_id=item.telegram_message_id,
            reply_to_message_id=item.reply_to_message_id,
            held=held,
            direct_human=item.direct_human,
            callback_id=item.callback_id,
            inbox_key=list(item.inbox_key) if item.inbox_key else None,
            teammate=list(item.teammate) if item.teammate else None,
        )

    def _pending_parent_wake_items(self, route: TelegramRoute) -> list[tuple[QueuedMessage, bool]]:
        """obs-121: a parent-owed wake still pending is kept as the queued notice it replaced.

        Preserve its identity together with the parent obligation recorded
        by _saved_rechecks. The live record is unchanged.
        """
        task_id = self._fork_task_by_child_route.get(route)
        record = self._fork_tasks_by_id.get(task_id) if task_id else None
        if record is None or not record.wake_requested or record.wake_source_route is None:
            return []
        team_name = (record.team_name or "").strip()
        agent_name = (record.agent_name or "").strip()
        if not team_name or not agent_name:
            return []

        def _norm(value: str | None) -> str | None:
            return (value or "").strip() or None

        sender = record.wake_source_sender
        summary = record.wake_source_summary
        content = record.wake_source_content
        notice = QueuedMessage(
            teammate=record.wake_teammate or self._teammate_notice(
                record.wake_source_route, record.child_route, None, sender, summary, content,
            ),
            text=self._build_running_team_worker_prompt(
                team_name=team_name,
                agent_name=agent_name,
                sender=sender,
                summary=summary,
                content=content,
            ),
            inbox_key=(team_name, agent_name, record.wake_source_id or self._inbox_wake_id(
                team_name, agent_name, _norm(sender), _norm(summary), _norm(content), None,
            )),
        )
        return [(notice, False)]

    def _collect_kept_entries(self, resumed: list[_maint.ResumeEntry]) -> list[_maint.ResumeEntry]:
        """vault-b22t.5: queued input of every route that is not resumed.

        An idle route keeps input only when a stop kept it (held notices), a
        task stop latched the route, or delivery is waiting (backoff, transport
        drain); a stopped route that is still finishing its turn keeps what the
        stop keeps. Without this a restart lost all of it. Routes in
        ``resumed`` carry their input in their own entry.
        """
        resumed_by_key = {(e.chat_id, e.thread_id): e for e in resumed}
        kept: list[_maint.ResumeEntry] = []
        for route, state in list(self._states_by_route.items()):
            items = self._route_kept_items(state) + self._pending_parent_wake_items(route)
            if not items:
                continue
            entry = resumed_by_key.get((route.chat_id, route.thread_id))
            if entry is not None:
                if not (state.busy or state.hook_state.execution_active):
                    # An idle route waiting on a saved resume (obs-113): its
                    # resume turn takes the live input too, after the saved.
                    ids = {q.telegram_message_id for q in entry.queued if q.telegram_message_id is not None}
                    signals = {(q.callback_id, tuple(q.inbox_key or ()), q.text)
                               for q in entry.queued if q.telegram_message_id is None}
                    entry.parent_rechecks.extend(c for c in self._saved_rechecks(route) if c not in entry.parent_rechecks)
                    entry.queued.extend(
                        self._queued_entry(item)
                        for item, _held in items
                        if (item.telegram_message_id not in ids if item.telegram_message_id is not None
                            else (item.callback_id, tuple(item.inbox_key or ()), item.text) not in signals)
                    )
                continue
            task_id = self._fork_task_by_child_route.get(route)
            record = self._fork_tasks_by_id.get(task_id) if task_id else None
            kept.append(
                _maint.ResumeEntry(
                    chat_id=route.chat_id,
                    thread_id=route.thread_id,
                    session_id=state.session_id,
                    task_id=record.task_id if record is not None else None,
                    team_name=record.team_name if record is not None else None,
                    agent_name=record.agent_name if record is not None else None,
                    topic_title=state.topic_title,
                    queued=[self._queued_entry(item, held) for item, held in items],
                    parent_rechecks=self._saved_rechecks(route),
                    latched=state.hook_state.stop_latched_at is not None,
                )
            )
        return kept

    def _restore_kept_entries(self, kept: list[_maint.ResumeEntry], *, kind: str) -> None:
        """vault-b22t.5: put kept input back on its route; never starts a turn itself.

        Held notices are held again and a latched route is latched again, so
        the input waits exactly as it would have without the restart; anything
        else is delivered by the ordinary background delivery. Inbox notices
        are marked announced, so the inbox poller does not announce the same
        teammate message a second time.
        """
        for entry in kept:
            route = TelegramRoute(chat_id=entry.chat_id, thread_id=entry.thread_id)
            state = self._get_state(route, create=False)
            if state is None:
                logger.warning(
                    "[%s] kept input dropped route=%s items=%d reason=route_not_restored",
                    kind, route, len(entry.queued),
                )
                continue
            restored: list[QueuedMessage] = []
            held = 0
            delivering = _updates.delivering()
            stopped_leads = (
                self._update_table.stopped_leads() if delivering and self._update_table is not None else set()
            )
            for item in entry.queued:
                inbox_key = tuple(item.inbox_key) if item.inbox_key else None
                message = QueuedMessage(
                    text=item.text,
                    telegram_message_id=item.telegram_message_id,
                    reply_to_message_id=item.reply_to_message_id,
                    direct_human=item.direct_human,
                    callback_id=item.callback_id,
                    teammate=_restore_teammate(item),
                    inbox_key=inbox_key,
                )
                if delivering and message.is_human and (
                    item.held or (entry.chat_id, item.telegram_message_id) in stopped_leads
                ):
                    message = _dc_replace(message, stopped=True)
                restored.append(message)
                if item.held:
                    state.held_notices.append(message)
                    held += 1
                if inbox_key is not None:
                    self._notified_inbox_keys.add(inbox_key)
            self._restore_child_holds(state, restored)
            self._restore_rechecks(entry, restored)
            state.pending_messages = restored + list(state.pending_messages)
            if entry.latched and state.hook_state.stop_latched_at is None:
                state.hook_state.stop_latched_at = time.time()
            logger.warning(
                "[%s] kept input restored route=%s items=%d held=%d latched=%s",
                kind, route, len(restored), held, entry.latched,
            )

    def _refresh_crash_snapshot(self, reason: str) -> None:
        """vault-b22t.5: rewrite the crash snapshot now, not at the next 15 s tick.

        Called when queued input is handed to the model or kept at a turn's
        end, so a crash right after cannot resume a delivered message twice or
        lose a kept one.
        """
        if self._crash_snapshot_task is None or self._crash_snapshot_task.done():
            return
        if self._crash_refresh_handle is not None:
            return  # one write covers every change in the coalescing window
        self._crash_refresh_handle = asyncio.get_running_loop().call_later(
            _CRASH_REFRESH_COALESCE_SECONDS, self._write_refreshed_crash_snapshot, reason
        )

    def _write_refreshed_crash_snapshot(self, reason: str) -> None:
        self._crash_refresh_handle = None
        if self._maintenance_restart_requested:
            return
        started = time.monotonic()
        try:
            self.write_crash_snapshot()
            logger.info(
                "[crash_resume] snapshot refreshed reason=%s took_ms=%.1f",
                reason, (time.monotonic() - started) * 1000,
            )
        except Exception:
            logger.warning("[crash_resume] snapshot refresh failed reason=%s", reason, exc_info=True)

    def _pending_resume_stopped(self, route: TelegramRoute, entry: _maint.ResumeEntry) -> bool:
        """A /stop (route latch or the task's terminal request) since the restart wins."""
        task_id = entry.task_id or self._fork_task_by_child_route.get(route)
        record = self._fork_tasks_by_id.get(task_id) if task_id else None
        state = self._get_state(route, create=False)
        return bool(
            (record is not None and record.terminal_request)
            or (
                state is not None
                and (state.hook_state.stop_requested_at is not None or state.hook_state.stop_latched_at is not None)
            )
        )

    def _pending_resume_snapshot(
        self, live: dict[tuple[int, int | None], _maint.ResumeEntry] | None = None
    ) -> list[_maint.ResumeEntry]:
        """obs-113: resume entries not yet handed to their turn, minus stopped routes.

        Messages queued on the live route meanwhile (it is claimed while its
        resume notice is sent) are kept after the entry's own, without repeats.
        """
        carried: list[_maint.ResumeEntry] = []
        for route, entry in list(self._pending_resume_entries.items()):
            if self._pending_resume_stopped(route, entry):
                self._pending_resume_entries.pop(route, None)
                continue
            queued = list(entry.queued)
            current = (live or {}).get((route.chat_id, route.thread_id))
            if current is not None:
                # Only id-carrying messages can be recognised as repeats; id-less
                # ones are new input on the live route and are kept.
                seen = {item.telegram_message_id for item in queued if item.telegram_message_id is not None}
                queued += [
                    item
                    for item in current.queued
                    if item.telegram_message_id is None or item.telegram_message_id not in seen
                ]
            checks = list(entry.parent_rechecks)
            if current is not None:
                checks.extend(c for c in current.parent_rechecks if c not in checks)
            carried.append(_dc_replace(entry, queued=queued, parent_rechecks=checks))
        return carried

    @staticmethod
    def _resume_queue(entry: _maint.ResumeEntry) -> list[QueuedMessage]:
        return [
            QueuedMessage(
                text=item.text, telegram_message_id=item.telegram_message_id,
                reply_to_message_id=item.reply_to_message_id,
                direct_human=item.direct_human, callback_id=item.callback_id,
                inbox_key=tuple(item.inbox_key) if item.inbox_key else None,
                teammate=_restore_teammate(item),
            )
            for item in entry.queued
        ]

    def _superseded_resume_text(self, entry: _maint.ResumeEntry) -> str:
        """obs-113: what a superseded resume would have carried, for the turn that replaced it."""
        meta = self._pending_resume_meta
        parts = [
            _maint.build_resume_prompt(
                requested_at=meta[0] if meta else time.time(),
                queued_count=len(entry.queued),
                kind=meta[1] if meta else "maintenance",
                original_prompt=entry.inflight_prompt,
            )
        ]
        return "\n\n".join(parts)

    def _note_resume_first_response(self, route: TelegramRoute, event: TurnEndEvent) -> None:
        """obs-113: a paced local resume's first model response releases the next resume.

        Only a non-error assistant message counts: the runner also ends a
        "turn" for init/system messages and user or tool-result echoes, which
        arrive before the Spark has finished the restore or prefill.
        """
        first_response = self._resume_first_response.get(route)
        if first_response is not None and event.message_role == "assistant" and not event.is_error:
            first_response.set()

    def _clear_superseded_resume(self, route: TelegramRoute) -> None:
        if self._superseded_resume_entries.pop(route, None) is not None:
            logger.info("[maintenance_restart] superseded resume input is in the transcript route=%s", route)

    def _merge_superseded_resumes(self, entries: list[_maint.ResumeEntry]) -> list[_maint.ResumeEntry]:
        """obs-113: a turn that took over a resume carries its saved input until that is durable.

        The live entry of the (busy) route gets the saved messages first and
        the original request when it has none; an idle route (the turn ended
        before writing a row) keeps the saved entry as it was.
        """
        if not self._superseded_resume_entries:
            return entries
        by_route = {(e.chat_id, e.thread_id): i for i, e in enumerate(entries)}
        merged = list(entries)
        for route, saved in list(self._superseded_resume_entries.items()):
            if self._pending_resume_stopped(route, saved):
                self._superseded_resume_entries.pop(route, None)
                continue
            index = by_route.get((route.chat_id, route.thread_id))
            if index is None:
                merged.append(_dc_replace(saved, queued=list(saved.queued)))
                continue
            live = merged[index]
            seen = {item.telegram_message_id for item in saved.queued if item.telegram_message_id is not None}
            queued = list(saved.queued) + [
                item for item in live.queued if item.telegram_message_id is None or item.telegram_message_id not in seen
            ]
            merged[index] = _dc_replace(live, queued=queued, inflight_prompt=live.inflight_prompt or saved.inflight_prompt)
        return merged

    def _register_pending_resumes(self, entries: list[_maint.ResumeEntry]) -> list[_maint.ResumeEntry]:
        """obs-113: one entry per route (first wins); a route already running a turn is left to it."""
        unique: list[_maint.ResumeEntry] = []
        seen: set[TelegramRoute] = set()
        for entry in entries:
            route = TelegramRoute(chat_id=entry.chat_id, thread_id=entry.thread_id)
            if route in seen:
                logger.warning("[maintenance_restart] duplicate resume entry ignored route=%s", route)
                continue
            seen.add(route)
            unique.append(entry)
            state = self._get_state(route, create=False)
            if state is None or not state.busy:
                self._pending_resume_entries[route] = entry
        return unique

    def _reset_sequence(self) -> int:
        return self._state_store._require_conn().execute(
            "SELECT COALESCE(MAX(seq),0) FROM telegram_route_resets"
        ).fetchone()[0]

    def _snapshot_inbox_wakes(self) -> dict[str, float]:
        # Match the 60-second overlap of _compute_outage_inbox_floor. Keep
        # only digests, never inbox text, in this part of the checkpoint.
        cutoff = time.time() - 61
        self._recent_inbox_wakes = {
            k: ts for k, ts in self._recent_inbox_wakes.items() if ts >= cutoff
        }
        return dict(self._recent_inbox_wakes)

    @staticmethod
    def _inbox_wake_id(team, agent, sender, summary, content, timestamp):
        fields = [team, agent, sender, summary, content, timestamp]
        return hashlib.sha256(json.dumps(fields, ensure_ascii=True).encode()).hexdigest()

    def write_maintenance_marker(self, *, source: str) -> tuple[Path, list[_maint.ResumeEntry]]:
        entries = self._collect_maintenance_entries()
        kept = self._collect_kept_entries(entries)
        marker = _maint.ResumeMarker(
            requested_at=time.time(),
            source=source,
            entries=entries,
            inflight_task_ids=self._collect_inflight_task_ids(),
            inbox_wakes=self._snapshot_inbox_wakes(),
            reset_sequence=self._reset_sequence(),
            kept=kept,
        )
        path = _maint.write_marker(self._maintenance_marker_path(), marker)
        logger.warning(
            "[maintenance_restart] marker written path=%s source=%s routes=%d local=%d kept_routes=%d kept_items=%d",
            path,
            source,
            len(entries),
            sum(1 for entry in entries if entry.is_local),
            len(kept),
            sum(len(entry.queued) for entry in kept),
        )
        return path, entries

    def _maintenance_terminate(self) -> None:
        if self._maintenance_exit_fn is not None:
            self._maintenance_exit_fn()
            return
        # Same blast radius as `supervisorctl restart`: the wrapper, this
        # process and every CLI child share the supervisord process group.
        try:
            os.killpg(os.getpgrp(), signal.SIGTERM)
        except OSError:
            os.kill(os.getpid(), signal.SIGTERM)

    async def request_maintenance_restart(self, *, source: str, delay_seconds: float = 1.0) -> int:
        """Write the resume marker, then terminate for supervisord to restart."""
        if self._maintenance_restart_requested:
            return 0
        self._maintenance_restart_requested = True
        _path, entries = self.write_maintenance_marker(source=source)
        if delay_seconds > 0:
            # Let the confirmation message and the marker log line flush.
            await asyncio.sleep(delay_seconds)
            # vault-b22t.5: a running turn may have taken queued input in the
            # meantime; rewrite so the marker lists exactly what is still waiting.
            _path, entries = self.write_maintenance_marker(source=source)
        self._maintenance_terminate()
        return len(entries)

    def _state_dir(self) -> Path:
        return Path(self._config.telegram_state_db_path).parent

    def _crash_snapshot_path(self) -> Path:
        return _maint.crash_snapshot_path(self._state_dir())

    @property
    def _inbox_wake_floor(self) -> float:
        """Unread inbox messages at or after this time wake their agent.

        Normally the daemon start (pre-start messages are stale). After a
        maintenance restart or crash it is the previous daemon's last-alive time,
        so messages sent during the outage are not lost (vault-u3b.35).
        """
        if self._outage_inbox_floor is None:
            return self._daemon_started_at
        return min(self._daemon_started_at, self._outage_inbox_floor)

    def _compute_outage_inbox_floor(self) -> float | None:
        """Last-alive time of the previous daemon when its restart was not a kill switch."""
        max_age = _maint.max_age_from_env()
        candidates = [
            _maint.peek_requested_at(self._shutdown_marker_path(), max_age_seconds=None),
            _maint.peek_requested_at(self._maintenance_marker_path(), max_age_seconds=max_age),
        ]
        sentinel = os.environ.get(_maint.KILLSWITCH_SENTINEL_ENV)
        if not (sentinel and Path(sentinel).exists()):
            candidates.append(
                _maint.peek_requested_at(self._crash_snapshot_path(), max_age_seconds=max_age)
            )
        fresh = [value for value in candidates if value is not None]
        if not fresh:
            return None
        # Slack covers messages the old poller had not reached before it died.
        return max(fresh) - 60.0

    def write_crash_snapshot(self) -> Path | None:
        """Refresh crash-resume.json with every mid-turn route (atomic replace)."""
        if self._crash_snapshot_disabled:
            return None
        entries = self._collect_maintenance_entries(allow_jsonl_lookup=False)
        marker = _maint.ResumeMarker(
            requested_at=time.time(),
            source="periodic",
            entries=entries,
            inflight_task_ids=self._collect_inflight_task_ids(),
            inbox_wakes=self._snapshot_inbox_wakes(),
            reset_sequence=self._reset_sequence(),
            kept=self._collect_kept_entries(entries),
        )
        path = _maint.write_marker(self._crash_snapshot_path(), marker)
        self._snapshotted_routes = {TelegramRoute(e.chat_id, e.thread_id) for e in entries}
        return path

    def discard_crash_snapshot_for_kill_switch(self) -> bool:
        """Kill switch: nothing from the crash snapshot may resume. Signal-safe."""
        self._crash_snapshot_disabled = True
        return _maint.discard_crash_snapshot(self._state_dir())

    def start_crash_snapshot_writer(self) -> asyncio.Task | None:
        interval = _maint.crash_snapshot_interval_from_env()
        if interval <= 0:
            logger.warning("[crash_resume] disabled (OBS_CRASH_RESUME_SNAPSHOT_SECONDS=0)")
            return None
        if self._crash_snapshot_task is None or self._crash_snapshot_task.done():
            self._crash_snapshot_task = asyncio.create_task(self._crash_snapshot_loop(interval))
        return self._crash_snapshot_task

    async def _crash_snapshot_loop(self, interval: float) -> None:
        first = True
        while True:
            try:
                self.write_crash_snapshot()
                if first:
                    first = False
                    kept = self._collect_kept_entries(self._collect_maintenance_entries(allow_jsonl_lookup=False))
                    logger.info(
                        "[crash_resume] snapshot writer started interval=%.0fs kept_routes=%d",
                        interval, len(kept),
                    )
            except Exception:
                logger.warning("[crash_resume] snapshot write failed", exc_info=True)
            await asyncio.sleep(interval)

    def start_maintenance_resume(self, *, include_crash: bool = True) -> asyncio.Task | None:
        try:
            return self._start_maintenance_resume(include_crash=include_crash)
        finally:
            # vault-b22t.5: kept input is back (or there was none); release the
            # startup delivery hold.
            self._startup_resume_done = True

    def _start_maintenance_resume(self, *, include_crash: bool = True) -> asyncio.Task | None:
        """Consume a fresh maintenance marker or crash snapshot and resume its routes.

        Both files are renamed before anything acts on them (consume-before-act).
        A maintenance marker wins over a crash snapshot. A kill-switch stop
        recorded by the supervisord wrapper discards the crash snapshot first.
        """
        max_age = _maint.max_age_from_env()
        killswitch = _maint.consume_killswitch_sentinel(
            os.environ.get(_maint.KILLSWITCH_SENTINEL_ENV)
        )
        shutdown, shutdown_reason = _maint.consume_marker(
            self._shutdown_marker_path(), max_age_seconds=None,
        )
        if shutdown is None and shutdown_reason != "no_marker":
            logger.warning("[shutdown_resume] marker ignored reason=%s", shutdown_reason)
        marker, reason = _maint.consume_marker(
            self._maintenance_marker_path(),
            max_age_seconds=max_age,
        )
        if marker is None and reason != "no_marker":
            logger.warning("[maintenance_restart] marker ignored reason=%s", reason)
        if shutdown is not None:
            marker = shutdown
        crash: _maint.ResumeMarker | None = None
        if include_crash:
            if killswitch and _maint.discard_crash_snapshot(self._state_dir()):
                logger.warning("[crash_resume] kill-switch stop recorded; crash snapshot discarded")
            crash, crash_reason = _maint.consume_marker(self._crash_snapshot_path(), max_age_seconds=max_age)
            if crash is None and crash_reason != "no_marker":
                logger.warning("[crash_resume] snapshot ignored reason=%s", crash_reason)
        resumed = marker or crash
        core_entries = self._core_begins(resumed.entries if resumed is not None else [], None if killswitch else max_age)
        if core_entries:
            if resumed is None:
                resumed = crash = _maint.ResumeMarker(requested_at=time.time(), source="core", entries=[],
                                                      reset_sequence=self._reset_sequence())
            resumed.entries.extend(core_entries)
        if marker is not None:
            if crash is not None:
                logger.warning(
                    "[crash_resume] maintenance marker present; crash snapshot not used routes=%d",
                    len(crash.entries),
                )
            kind = "shutdown" if shutdown is not None else "maintenance"
        elif crash is not None:
            limit = _maint.crash_max_consecutive_from_env()
            kept: list[_maint.ResumeEntry] = []
            for entry in crash.entries:
                if entry.crash_resume_count >= limit:
                    if entry.queued:
                        # vault-b22t.5: not resumed, but its input is kept. Latched,
                        # so even a person's message waits for explicit new input
                        # instead of waking the route the guard just skipped.
                        crash.kept.append(_dc_replace(
                            entry, queued=[_dc_replace(item, held=True) for item in entry.queued], latched=True,
                        ))
                    logger.warning(
                        "[crash_resume] not resuming route chat=%s thread=%s session=%s: "
                        "crash-resumed %d times in a row (limit %d)",
                        entry.chat_id,
                        entry.thread_id,
                        entry.session_id,
                        entry.crash_resume_count,
                        limit,
                    )
                    continue
                kept.append(entry)
            crash.entries = kept
            marker = crash
            kind = "crash"
        else:
            if killswitch:
                self._restart_kind = "maintenance"  # obs-145: a restart, not a crash
                # A deliberate stop invalidates the associated crash input.
                # Never resurrect its callbacks on an unrelated later restart.
                with self._state_store.transaction():
                    db = self._state_store._require_conn()
                    db.execute("DELETE FROM telegram_callbacks")
                    db.execute("DELETE FROM telegram_finishing")
                    db.execute("DELETE FROM telegram_launcher_waits")
            self._outbox.restore_focus({})
            self._start_restart_interrupted_notices(None)
            return None
        # vault-b22t.5: before anything can start a turn or write a snapshot.
        # A reset and a periodic JSON marker are separate writes. A cut
        # between them must not restore a previous owner's work or priority.
        # Compare transaction order, not request time or the system clock.
        retired = {(chat, topic) for chat, topic in self._state_store._require_conn().execute(
            "SELECT chat,topic FROM telegram_route_resets WHERE seq>?", (marker.reset_sequence,)
        )}
        if retired:
            for entries in (marker.entries, marker.kept):
                entries[:] = [e for e in entries if (e.chat_id, e.thread_id) not in retired]
                for entry in entries:
                    entry.parent_rechecks = [c for c in entry.parent_rechecks if (c[1], c[2]) not in retired]
        self._resume_brings = {
            (entry.chat_id, item.telegram_message_id)
            for entry in [*marker.entries, *marker.kept]
            for item in entry.queued
            if item.telegram_message_id is not None
        }
        if self._update_table and _updates.delivering() and self._resume_brings:
            # The snapshot may carry a later reply but not the message still
            # in preflight. Only a contiguous prefix may outrun raw replay.
            gaps, replay = set(), set()
            for row in self._update_table.open_rows():
                route_key = row['chat'], row['topic']
                source = row['chat'], row['lead']
                if row['why'] not in ('routed', 'transcribing', 'normalizing'):
                    continue
                if source not in self._resume_brings:
                    gaps.add(route_key)
                elif route_key in gaps:
                    replay.add(source)
            self._resume_brings.difference_update(replay)
            for entry in [*marker.entries, *marker.kept]:
                entry.queued[:] = [item for item in entry.queued
                                   if (entry.chat_id, item.telegram_message_id) not in replay]
        self._restart_kind = kind
        self._restore_callback_delivery(marker)
        # Only surviving turns inherit focus. A /priority acknowledged after
        # the snapshot can also have promoted a previously background turn.
        self._outbox.restore_focus({
            TelegramRoute(e.chat_id, e.thread_id): e.delivery_rank if e.interactive_delivery else 0
            for e in marker.entries
        })
        self._restored_inbox_wakes.update(marker.inbox_wakes)
        self._recent_inbox_wakes.update(marker.inbox_wakes)
        self._restore_kept_entries(
            marker.kept,
            kind="shutdown_resume" if kind == "shutdown" else "maintenance_restart" if kind == "maintenance" else "crash_resume",
        )
        self._start_restart_interrupted_notices(marker)
        logger.warning(
            "[%s] resuming routes=%d source=%s requested_at=%.0f",
            "shutdown_resume" if kind == "shutdown" else "maintenance_restart" if kind == "maintenance" else "crash_resume",
            len(marker.entries),
            marker.source,
            marker.requested_at,
        )
        # obs-113: register before the task is scheduled, so a snapshot taken
        # in between already carries every consumed entry.
        marker.entries = self._register_pending_resumes(marker.entries)
        self._registered_resume_marker = marker
        self._pending_resume_meta = (marker.requested_at, kind)
        task = asyncio.create_task(self._run_maintenance_resume(marker, kind=kind))
        self._maintenance_resume_task = task
        return task

    def _record_callback_submission(self, ids, session: str | None, row_uuid: str) -> None:
        # Persist the correlation *before* opening the transport window. Multiple
        # callbacks may share one user row. Two identical texts never share an ID.
        start = 0
        if session:
            path = find_session_jsonl(session_id=session, cwd=self._config.vault_path)
            if path:
                try:
                    start = path.stat().st_size
                except OSError:
                    pass
        with self._state_store.transaction():
            self._state_store._require_conn().executemany(
                "INSERT INTO telegram_callback_writes VALUES(?,?,?,?)",
                [(key, session, row_uuid, start) for key in ids],
            )

    def _reconcile_callback_writes(self, ids=None, session=None) -> set[tuple[str, str]]:
        """A transport write is not a receipt. Only the matching complete JSONL user row is."""
        db = self._state_store._require_conn()
        if ids and session:
            db.executemany("UPDATE telegram_callback_writes SET session=? WHERE id=? AND session IS NULL",
                           [(session, key) for key in ids])
        groups = {}
        for row in db.execute("SELECT id,session,row_uuid,start_byte FROM telegram_callback_writes"):
            if ids is not None and row["id"] not in ids or not row["session"]:
                continue
            groups.setdefault(row["session"], []).append(row)
        received = set()
        absent = set()
        for sid, attempts in groups.items():
            path = find_session_jsonl(session_id=sid, cwd=self._config.vault_path)
            if not path:
                continue
            wanted = {r["row_uuid"] for r in attempts}
            found = set()
            try:
                with path.open("rb") as stream:
                    offset = min(r["start_byte"] for r in attempts)
                    intact = max(r["start_byte"] for r in attempts) <= os.fstat(stream.fileno()).st_size
                    if intact:
                        stream.seek(offset)
                    for line in stream:
                        if not line.endswith(b"\n"):
                            break
                        try:
                            entry = json.loads(line)
                        except (ValueError, UnicodeError):
                            intact = False
                            continue
                        if isinstance(entry, dict) and entry.get("type") == "user" and entry.get("uuid") in wanted:
                            found.add(entry["uuid"])
                            if found == wanted:
                                break
                    else:
                        # Only a complete, readable tail can prove absence.
                        if intact:
                            absent.update((r["id"], r["row_uuid"]) for r in attempts)
            except OSError:
                continue
            received.update(r["id"] for r in attempts if r["row_uuid"] in found)
        if received:
            with self._state_store.transaction():
                db.executemany("DELETE FROM telegram_callbacks WHERE id=?", [(key,) for key in received])

        return {(key, row) for key, row in absent if key not in received}

    def _restore_child_holds(self, state, items) -> None:
        for notice in items:
            if not notice.callback_id:
                continue
            row = self._state_store._require_conn().execute(
                "SELECT task,created FROM telegram_callbacks WHERE id=? AND held=1", (notice.callback_id,),
            ).fetchone()
            if not row:
                continue
            record = self._fork_tasks_by_id.get(row["task"])
            if record and record.child_route != state.route:
                state.child_held_notices.append((notice, record.task_id, row["created"]))

    def _restore_callback_delivery(self, marker: _maint.ResumeMarker) -> None:
        """Reconcile the marker with durable results before admitting any turns."""
        db = self._state_store._require_conn()
        self._reconcile_callback_writes()
        # The source and door are separate databases. A crash between their
        # commits leaves a stale source, never permission to deliver it again.
        callbacks = {core_door.message_id('callback', r[0]): r[0]
                     for r in db.execute('SELECT id FROM telegram_callbacks')}
        entries = [*marker.entries, *marker.kept]
        receipts = core_runner.door().receipts([
            *callbacks,
            *(core_door.message_id('inbox', *q.inbox_key) for e in entries for q in e.queued if q.inbox_key),
            *(core_door.message_id('telegram', e.chat_id, q.telegram_message_id)
              for e in entries for q in e.queued if q.telegram_message_id is not None),
        ])
        if receipts:
            with self._state_store.transaction():
                db.executemany('DELETE FROM telegram_callbacks WHERE id=?',
                               [(key,) for mid, key in callbacks.items() if mid in receipts])
            for entry in entries:
                entry.queued = [q for q in entry.queued if not (
                    (q.inbox_key and core_door.message_id('inbox', *q.inbox_key) in receipts) or
                    (q.telegram_message_id is not None and
                     core_door.message_id('telegram', entry.chat_id, q.telegram_message_id) in receipts))]
        # A parent can have read the interim notice on an unrelated turn.
        # Receipt of that row has no bearing on the final result still due.
        for task, chat, topic in db.execute("SELECT task,chat,topic FROM telegram_launcher_waits").fetchall():
            record = self._fork_tasks_by_id.get(task)
            launcher = TelegramRoute(chat, topic)
            if (not record or record.terminal_request or record.status == "stopped"
                    or record.child_route == launcher or self._get_state(launcher, create=False) is None):
                db.execute("DELETE FROM telegram_launcher_waits WHERE task=?", (task,))
                continue
            self._task_launch_parent[task] = launcher
            self._interim_launchers[record.child_route] = (task, launcher)
        pending = {row["id"]: row for row in db.execute("SELECT * FROM telegram_callbacks ORDER BY rowid")}
        finishing = {row["task"]: row for row in db.execute("SELECT * FROM telegram_finishing")}
        for entry in list(marker.entries):
            record = self._fork_tasks_by_id.get(entry.task_id)
            if (record and record.idle_ready and record.completed_at
                    and record.completed_at < marker.requested_at and entry.task_id not in finishing):
                # Older markers included an already completed handle on
                # later ordinary turns. Preserve the worker registration.
                entry.task_id = None
            if record and (entry.task_id in finishing or (
                record.completed_at and record.completed_at >= marker.requested_at
                and record.status in ("completed", "failed", "stopped")
            )):
                # Older crash snapshot captured this same child before the
                # result transaction. Do not execute the completed query again.
                marker.entries.remove(entry)
        for entry in [*marker.entries, *marker.kept]:
            entry.queued = [q for q in entry.queued if not q.callback_id or pending.pop(q.callback_id, None)]
        for key, row in pending.items():
            route = TelegramRoute(row["chat"], row["topic"])
            state = self._get_state(route, create=False)
            if state is None:
                continue
            notice = QueuedMessage(text=row["payload"], callback_id=key)
            if row["held"]:
                self._restore_child_holds(state, [notice])
            state.hook_state.enqueue(notice)
        for task_id, row in finishing.items():
            record = self._fork_tasks_by_id.get(task_id)
            if record is None or record.terminal_request not in (None, 'stopped'):
                db.execute("DELETE FROM telegram_finishing WHERE task=?", (task_id,))
                continue
            record.status = record.terminal_request or ("failed" if row["failed"] else "completed")
            record.completed_at = row["completed"]
            record.result_text, record.error = row["result"], row["error"]
            record.child_completion_message_id = row["child_anchor"]
            record.emit_parent_callback = (
                bool(row["emit"]) and record.parent_route != record.child_route
                and not record.parent_callback_discarded
            )
            record.callback_owed = False
            child = self._get_state(record.child_route, create=False)
            parent = self._get_state(record.parent_route, create=False)
            if child is not None:
                child.last_bot = self._bot_for_state(child)
                rechecks = json.loads(row["rechecks"])
                if rechecks:
                    entry = _maint.ResumeEntry(child.route.chat_id, child.route.thread_id, child.session_id,
                                               parent_rechecks=rechecks)
                    self._restore_rechecks(entry, [])
                    self._fire_owed_route_callbacks(
                        child, assistant_text=record.result_text or "", failed=bool(row["failed"]),
                        error_text=record.error, fork_turn_task_id=task_id,
                    )
            task = asyncio.create_task(self._finish_fork_delivery(record, parent))
            self._fork_task_tasks[task_id] = task
            task.add_done_callback(lambda done, key=task_id: self._fork_task_tasks.pop(key, None)
                                   if self._fork_task_tasks.get(key) is done else None)

    def _start_restart_interrupted_notices(self, marker: _maint.ResumeMarker | None) -> asyncio.Task | None:
        """obs-105: tell parents now about children the restart cut off and does not resume."""
        resumed_tasks: set[str] = set()
        resumed_routes: set[TelegramRoute] = set()
        for entry in marker.entries if marker is not None else []:
            if entry.task_id:
                resumed_tasks.add(entry.task_id)
            resumed_routes.add(TelegramRoute(chat_id=entry.chat_id, thread_id=entry.thread_id))
        records = [
            record
            for record in self._fork_tasks_by_id.values()
            if record.callback_owed
            and record.status == "failed"
            and record.error == _RESTART_INTERRUPTED_ERROR
            and record.task_id not in resumed_tasks
            and record.child_route not in resumed_routes
        ]
        if not records:
            return None
        task = asyncio.create_task(self._notify_restart_interrupted_children(records))
        self._detached_wake_tasks.add(task)
        task.add_done_callback(self._on_detached_wake_done)
        return task

    def _notify_skipped_resume(self, entry: _maint.ResumeEntry) -> None:
        """A marker entry that could not be resumed after all still owes its parent a notice."""
        record = self._fork_tasks_by_id.get(entry.task_id or "") if entry.task_id else None
        if record is None:
            record = self._fork_tasks_by_id.get(
                self._fork_task_by_child_route.get(TelegramRoute(chat_id=entry.chat_id, thread_id=entry.thread_id))
                or ""
            )
        if (
            record is None
            or not record.callback_owed
            or record.status != "failed"
            or record.error != _RESTART_INTERRUPTED_ERROR
        ):
            return
        task = asyncio.create_task(self._notify_restart_interrupted_children([record]))
        self._detached_wake_tasks.add(task)
        task.add_done_callback(self._on_detached_wake_done)

    async def _notify_restart_interrupted_children(self, records: list[_ForkTaskRecord]) -> None:
        for record in records:
            try:
                await self._notify_parent_of_restart_interruption(record)
            except Exception:
                logger.warning(
                    "[restore] interrupted-child notice failed task_id=%s", record.task_id, exc_info=True
                )

    async def _notify_parent_of_restart_interruption(self, record: _ForkTaskRecord) -> None:
        if (not record.callback_owed or record.parent_callback_message_id is not None
                or not self._owed_callback_deliverable(record)):
            return
        parent_state = self._get_state(record.parent_route, create=False)
        if parent_state is None:
            return
        if parent_state.last_bot is None:
            parent_state.last_bot = self._bot_for_state(parent_state)
        logger.warning(
            "[restore] notifying parent of interrupted child task_id=%s parent=%s child=%s",
            record.task_id, record.parent_route, record.child_route,
        )
        if parent_state.last_bot is not None:
            child_anchor = record.launch_child_message_id
            link = self._build_message_link(record.child_route, child_anchor) if child_anchor else None
            task_prefix = "fork task" if record.is_fork else "agent task"
            marker = f"{task_prefix} interrupted by an OBS restart, not resumed"
            if link:
                marker += f': <a href="{html.escape(link)}">open child</a>'
            try:
                messages = await self._send_system_html_message(
                    route=record.parent_route,
                    bot=parent_state.last_bot,
                    html_text=marker,
                    disable_notification=True,
                    reply_to_message_id=self._reply_anchor(record.launch_parent_message_id),
                )
                record.parent_callback_message_id = self._sent_message_id(messages[0]) if messages else None
            except Exception:
                # The queued payload below still reaches the parent agent.
                logger.warning(
                    "[restore] interrupted-child marker failed task_id=%s", record.task_id, exc_info=True
                )
        # callback_owed stays set: if the child is woken through its record, its
        # finished result still goes to this parent once (vault-u3b.35).
        if record.callback_owed:
            parent_state.hook_state.enqueue(self._build_fork_task_callback_payload(record))
            self._persist_task_handle_record(record)

    async def _run_maintenance_resume(self, marker: _maint.ResumeMarker, *, kind: str = "maintenance") -> None:
        # obs-113: until each entry is handed to its turn, later markers, crash
        # snapshots and shutdown checkpoints carry it. start_maintenance_resume
        # registers before scheduling this task; registering again here would
        # resurrect an entry a wake cleared in between.
        if self._registered_resume_marker is marker:
            entries = marker.entries
        else:
            entries = self._register_pending_resumes(marker.entries)
            self._pending_resume_meta = (marker.requested_at, kind)
        hosted, local = _maint.split_resume_order(entries)
        stagger = _maint.hosted_stagger_from_env()
        local_max_wait = _maint.local_resume_max_wait_from_env()

        async def _resume(entry: _maint.ResumeEntry, label: str) -> asyncio.Task | None:
            route = TelegramRoute(chat_id=entry.chat_id, thread_id=entry.thread_id)

            def still_wanted() -> bool:
                # A turn that started on the route since the restart removed
                # the entry (_run_and_send); a /stop since then also wins.
                return self._pending_resume_entries.get(route) is entry and not self._pending_resume_stopped(
                    route, entry
                )

            try:
                return await self._resume_maintenance_entry(
                    entry, requested_at=marker.requested_at, kind=kind, still_wanted=still_wanted
                )
            except Exception:
                logger.warning("[maintenance_restart] %s resume failed route=%s", label, route, exc_info=True)
                self._notify_skipped_resume(entry)
                return None
            finally:
                if self._pending_resume_entries.get(route) is entry:
                    self._pending_resume_entries.pop(route, None)
                    state = self._get_state(route, create=False)
                    if state is None or not state.busy:
                        self._outbox.finish(route)

        async def _local_chain() -> None:
            # One local route at a time (obs-113): the next starts once the
            # previous resumed turn has had its first model response, has
            # ended, or local_max_wait seconds have passed, so the Sparks take
            # one resume's restore/prefill request at a time without one long
            # turn holding the rest for hours. Nothing here cancels a turn.
            for index, entry in enumerate(local):
                route = TelegramRoute(chat_id=entry.chat_id, thread_id=entry.thread_id)
                first = asyncio.Event()
                self._resume_first_response[route] = first
                try:
                    run = await _resume(entry, "local")
                    logger.warning(
                        "[maintenance_restart] local resume %d/%d %s route=%s",
                        index + 1,
                        len(local),
                        "started" if run is not None else "not started",
                        route,
                    )
                    if run is not None and index + 1 < len(local) and local_max_wait > 0:
                        waiter = asyncio.ensure_future(first.wait())
                        try:
                            await asyncio.wait({run, waiter}, timeout=local_max_wait, return_when=asyncio.FIRST_COMPLETED)
                        finally:
                            waiter.cancel()
                        if not first.is_set() and not run.done():
                            logger.warning(
                                "[maintenance_restart] local resume route=%s had no response after %.0fs; "
                                "starting the next one",
                                route,
                                local_max_wait,
                            )
                finally:
                    if self._resume_first_response.get(route) is first:
                        self._resume_first_response.pop(route, None)

        local_task = asyncio.create_task(_local_chain()) if local else None
        for index, entry in enumerate(hosted):
            if index and stagger:
                await asyncio.sleep(stagger)
            await _resume(entry, "hosted")
        if local_task is not None:
            await local_task

    async def _resume_maintenance_entry(
        self,
        entry: _maint.ResumeEntry,
        *,
        requested_at: float,
        kind: str = "maintenance",
        still_wanted: Callable[[], bool] | None = None,
    ) -> asyncio.Task | None:
        """Start one resumed turn; returns the task driving it (or None).

        ``still_wanted`` is checked under the route lock just before the route
        is claimed; False skips the resume (obs-113: a turn started on the
        route meanwhile, or it was stopped).
        """
        route = TelegramRoute(chat_id=entry.chat_id, thread_id=entry.thread_id)
        state = self._get_state(route, create=False)
        if state is None:
            logger.warning("[maintenance_restart] skip route=%s reason=route_not_restored", route)
            self._notify_skipped_resume(entry)
            return None
        # Claim the route before touching its session (obs-113 review): a wake
        # or a /stop that got there first wins, and no session is switched
        # under a turn that is already running. Checked once before taking the
        # route lock too: a running turn holds that lock until it ends, and
        # waiting for it would hold up every resume queued behind this one
        # (live 2026-12-10 06:18-06:23Z: hosted resumes waited ~5 min).
        if state.busy:
            logger.warning("[maintenance_restart] skip route=%s reason=already_busy", route)
            return None
        if still_wanted is not None and not still_wanted():
            logger.warning("[maintenance_restart] skip route=%s reason=superseded_or_stopped", route)
            return None
        lock = self._get_route_lock(route)
        async with lock:
            if state.busy:
                logger.warning("[maintenance_restart] skip route=%s reason=already_busy", route)
                return None
            if still_wanted is not None and not still_wanted():
                logger.warning("[maintenance_restart] skip route=%s reason=superseded_or_stopped", route)
                return None
            state.busy = True
        try:
            if entry.session_id and state.session_id != entry.session_id:
                await self._activate_route_session(state, entry.session_id)
            if entry.inflight_prompt and state.session_id and not self._session_resumable(state.session_id) and not (
                await asyncio.to_thread(core_runner.knows, state.session_manager)
            ):
                # vault-1i53: the first turn was cut off after the CLI reported its
                # session id but before it wrote the turn's first rows, so there is
                # no transcript to --resume. A fresh session gets the original request.
                logger.warning(
                    "[maintenance_restart] route=%s session_id=%s has no transcript yet; "
                    "re-sending the original request in a fresh session",
                    route,
                    state.session_id,
                )
                await self._activate_route_session(state, None)
        except BaseException:
            state.busy = False
            raise
        bot = self._bot_for_state(state)
        if bot is None:
            state.busy = False
            logger.warning("[maintenance_restart] skip route=%s reason=no_bot", route)
            self._notify_skipped_resume(entry)
            return None
        state.last_bot = bot
        queued = self._resume_queue(entry)
        self._restore_rechecks(entry, queued)
        if entry.interactive_delivery or any(item.direct_human for item in queued):
            self._outbox.prioritize(route)
        prompt = _maint.build_resume_prompt(
            requested_at=requested_at,
            queued_count=len(queued),
            kind=kind,
            # Only when there is no transcript to continue; otherwise the
            # session already holds the original request.
            original_prompt=entry.inflight_prompt if not state.session_id else None,
        )
        record = self._fork_tasks_by_id.get(entry.task_id or "") if entry.task_id else None
        try:
            marker_messages = await self._send_system_html_message(
                route=route,
                bot=bot,
                html_text=(
                    "crash recovery: OBS restarted unexpectedly; resuming the turn that was cut off"
                    if kind == "crash"
                    else "shutdown recovery: OBS started again; resuming the saved turn"
                    if kind == "shutdown"
                    else "maintenance restart: resuming the turn that was cut off"
                ),
                disable_notification=True,
                underline=False,
            )
        except _TopicDeletedError:
            state.busy = False
            logger.warning("[maintenance_restart] skip route=%s reason=topic_deleted", route)
            self._notify_skipped_resume(entry)
            return None
        except Exception:
            # obs-113: a failed notice must not cost the route its resume.
            logger.warning("[maintenance_restart] resume notice failed route=%s; resuming anyway", route, exc_info=True)
            marker_messages = []
        if still_wanted is not None and not still_wanted():
            # A /stop during the session switch or the notice wins (obs-113).
            state.busy = False
            logger.warning("[maintenance_restart] skip route=%s reason=stopped_during_preparation", route)
            return None
        marker_message_id = self._sent_message_id(marker_messages[0]) if marker_messages else None
        if queued:
            # New arrivals during preparation follow the saved routing groups.
            state.pending_messages = queued + list(state.pending_messages)
        if self._pending_resume_entries.get(route) is entry:
            # obs-113: handed over. From here the live route (its queued input,
            # the re-armed record below, then the turn) is what snapshots carry.
            self._pending_resume_entries.pop(route, None)

        if record is not None:
            # Re-arm the parent callback so a waiting parent hears about the
            # resumed child's completion (restore sets it False).
            record.prompt = prompt
            record.prompt_file = None
            record.prompt_file_content = None
            record.status = "launched"
            record.error = None
            record.terminal_request = None
            record.completed_at = None
            record.result_text = None
            record.parent_callback_message_id = None
            record.child_completion_message_id = None
            record.launch_child_message_id = marker_message_id
            record.resume_answer = entry.answer_pending
            record.resume_trigger = queued[0] if queued and queued[0].reply_to_message_id is not None else None
            record.idle_ready = False
            record.emit_parent_callback = (
                record.parent_route != record.child_route and not record.parent_callback_discarded
            )
            record.callback_owed = False
            parent_state = self._get_state(record.parent_route, create=False)
            if parent_state is not None and parent_state.last_bot is None:
                # Restored parents have no bot yet; the callback needs one.
                parent_state.last_bot = bot
            self._register_team_worker_record(record)
            try:
                await self._schedule_fork_task(
                    task_id=record.task_id,
                    parent_state=state,
                    wake_reserved=True,
                )
            except BaseException:
                state.busy = False  # obs-113: release the claim; the caller notifies
                raise
            run = self._fork_task_tasks.get(record.task_id)
            self._track_crash_resume(route, entry, kind=kind, run=run)
            return run

        async def _runner() -> None:
            try:
                async with self._get_route_lock(route):
                    await self._run_and_send(
                        state=state,
                        user_text=prompt,
                        bot=bot,
                        trigger_message=(queued[0] if queued and queued[0].reply_to_message_id is not None
                                         else QueuedMessage(text=prompt, telegram_message_id=marker_message_id)),
                        resume_answer=entry.answer_pending,
                    )
            finally:
                state.busy = False

        task = asyncio.create_task(_runner())
        self._detached_wake_tasks.add(task)
        task.add_done_callback(self._on_detached_wake_done)
        self._track_crash_resume(route, entry, kind=kind, run=task)
        return task

    def _session_resumable(self, session_id: str) -> bool:
        """True when the session's JSONL has a conversation row the CLI can resume."""
        try:
            return (
                session_jsonl_has_conversation(session_id=session_id, cwd=self._config.vault_path)
                is True
            )
        except Exception:
            logger.warning("Unable to inspect JSONL before resume session_id=%s", session_id, exc_info=True)
            return True

    def _track_crash_resume(
        self,
        route: TelegramRoute,
        entry: _maint.ResumeEntry,
        *,
        kind: str,
        run: asyncio.Task | None,
    ) -> None:
        """Count consecutive crash resumes of this turn until it ends."""
        if kind != "crash":
            return
        self._crash_resume_counts[route] = entry.crash_resume_count + 1
        if run is None:
            return

        def _clear(_task: asyncio.Task) -> None:
            self._crash_resume_counts.pop(route, None)

        run.add_done_callback(_clear)

    async def _send_before_exit(self, *, route, bot, text, disable_notification):
        # Never replay a stale 'stopping' notice after boot. This control path
        # does not run inside a model turn and must not hold shutdown forever.
        try:
            async with asyncio.timeout(6):
                sent = await self._execute_send_with_retry(_TransportSendOp(
                    route, self._format_system_html(text), disable_notification, ParseMode.HTML,
                    None, bot, 1,
                ))
                self._remember_system_message_id(route=route, message_id=self._sent_message_id(sent))
        except Exception as exc:
            logger.warning('Exit notice unconfirmed route=%s error=%s', route, type(exc).__name__)

    async def handle_maintenance_restart(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        """Handle /maintenance_restart - snapshot running agents, restart, resume them."""
        if update.effective_user is None or update.effective_message is None:
            return
        if not self._is_authorized(update.effective_user.id):
            return
        route = self._route_for_message(update.effective_message)
        if not await self._freeze_allows_restart(
            route=route, bot=context.bot, plain=False, user_id=update.effective_user.id,
            source=f"telegram:/maintenance_restart user={update.effective_user.id}",
        ):
            return
        entries = self._collect_maintenance_entries()
        local_count = sum(1 for entry in entries if entry.is_local)
        await self._send_before_exit(
            route=route,
            bot=context.bot,
            text=(
                f"maintenance restart: {len(entries)} running agent(s) will resume after restart "
                f"({local_count} local, one at a time). Kill switch instead: /restart plain or /stop_tree."
            ),
            disable_notification=True,
        )
        await self.request_maintenance_restart(source=f"telegram:/maintenance_restart user={update.effective_user.id}")

    async def _freeze_allows_restart(
        self, *, route: TelegramRoute, bot: Any, plain: bool, user_id: int, source: str
    ) -> bool:
        """Freeze guard for a Telegram /restart (ops-47.6). Returns False when the restart must not run.

        Daniel's own command (``telegram_principal_user_id``) is honoured during a covering freeze:
        it only logs a warning and tells him which freeze is active. Any other authorized user -- the
        agent-driven test identity, a second human -- follows the same rule as the CLI path and is
        refused, because Daniel's override is personal to him (re-check 2 G1). Agents that need to
        restart during a freeze use ``maintenance_restart`` with ``OPS_FREEZE_ACK``. Fails open: any
        error in the freeze check is logged and the restart proceeds.
        """
        try:
            result = await asyncio.to_thread(_freeze_guard.check, _maint.freeze_check_command(plain=plain))
        except Exception:
            logger.warning("freeze check could not run for %s; restart not checked", source, exc_info=True)
            return True
        if result.error:
            logger.warning("freeze check unavailable for %s: %s", source, result.error)
        if not result.blocked:
            return True
        lines = (result.message or "").splitlines()
        detail = lines[1] if len(lines) > 1 else (lines[0] if lines else "")
        principal = self._config.telegram_principal_user_id
        if principal is not None and user_id == principal:
            logger.warning("restart during an active shared-service freeze, honoured (principal command): %s; %s",
                           source, detail)
            text = (
                "warning: an active shared-service freeze covers this restart. Restarting anyway "
                f"because you asked.\n{detail}"
            )
            proceed = True
        else:
            logger.warning("restart during an active shared-service freeze, refused (not the principal): %s; %s",
                           source, detail)
            text = (
                "refused: an active shared-service freeze covers this restart, and only Daniel's own "
                "/restart overrides it. Agents restart through maintenance_restart with "
                f"OPS_FREEZE_ACK=<freeze id>.\n{detail}"
            )
            proceed = False
        try:
            await self._send_system_message(route=route, bot=bot, text=text, disable_notification=True)
        except Exception:
            logger.warning("could not post the freeze notice", exc_info=True)
        return proceed

    async def _run_cache_gate(self):
        """Cache-prefix gate for planned restarts (vault-3px5); None if it cannot run."""
        try:
            repo = Path(_cache_gate.__file__).resolve().parents[2]
            return await asyncio.to_thread(_cache_gate.check, repo)
        except Exception:
            logger.warning("cache gate could not run; restart not gated", exc_info=True)
            return None

    async def handle_restart(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        """Handle /restart [plain] - maintenance restart by default; ``plain`` resumes nothing."""
        if update.effective_user is None or update.effective_message is None:
            return
        if not self._is_authorized(update.effective_user.id):
            return
        raw_args = [str(arg).strip() for arg in (context.args or []) if str(arg).strip()]
        args = [arg.lower() for arg in raw_args]
        route = self._route_for_message(update.effective_message)
        bypass_reason: str | None = None
        if args and args[0].lstrip("-\u2014\u2013") == "skip-cache-gate":
            bypass_reason = " ".join(raw_args[1:]).strip()
            if not bypass_reason:
                await self._send_system_message(
                    route=route,
                    bot=context.bot,
                    text="usage: /restart skip-cache-gate <reason> (emergency only; the reason is logged)",
                    disable_notification=True,
                )
                return
            args = []
        if args and args != ["plain"]:
            await self._send_system_message(
                route=route,
                bot=context.bot,
                text=(
                    "usage: /restart (resume mid-turn agents), /restart plain (kill switch: resume nothing), "
                    "or /restart skip-cache-gate <reason>"
                ),
                disable_notification=True,
            )
            return
        gate = await self._run_cache_gate()
        if not args:
            if gate is not None and not gate.ok:
                if bypass_reason is None:
                    await self._send_system_message(
                        route=route, bot=context.bot, text=gate.message, disable_notification=True,
                    )
                    return
                _cache_gate.log_bypass(
                    reason=bypass_reason,
                    source=f"telegram:/restart user={update.effective_user.id}",
                    result=gate,
                )
                await self._send_system_message(
                    route=route,
                    bot=context.bot,
                    text=f"cache gate bypassed (logged): {bypass_reason}",
                    disable_notification=True,
                )
            await self.handle_maintenance_restart(update, context)
            return
        if gate is not None and not gate.ok:
            _cache_gate.log_bypass(
                reason="plain restart (kill switch, ungated)",
                source=f"telegram:/restart plain user={update.effective_user.id}",
                result=gate,
            )
        if not await self._freeze_allows_restart(
            route=route, bot=context.bot, plain=True, user_id=update.effective_user.id,
            source=f"telegram:/restart plain user={update.effective_user.id}",
        ):
            return
        await self.request_plain_restart(
            route=self._route_for_message(update.effective_message),
            bot=context.bot,
            source=f"telegram:/restart plain user={update.effective_user.id}",
        )

    async def handle_shutdown(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        await self._handle_shutdown(update, context, autoresume=False)

    async def handle_shutdown_autoresume(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        await self._handle_shutdown(update, context, autoresume=True)

    async def _handle_shutdown(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE, *, autoresume: bool,
    ) -> None:
        if update.effective_user is None or update.effective_message is None:
            return
        if not self._is_authorized(update.effective_user.id):
            return
        command = "shutdown_autoresume" if autoresume else "shutdown"
        route = self._route_for_message(update.effective_message)
        if context.args:
            await self._send_system_message(
                route=route, bot=context.bot, text=f"usage: /{command}", disable_notification=True,
            )
            return
        await self.request_shutdown(
            route=route, bot=context.bot, autoresume=autoresume,
            source=f"telegram:/{command} user={update.effective_user.id}",
        )

    def _stage_shutdown(self, *, autoresume: bool, source: str, requested_at: float) -> list[_maint.ResumeEntry]:
        entries: list[_maint.ResumeEntry] = []
        if autoresume:
            entries = self._collect_maintenance_entries()
            for entry in entries:
                self._persist_state_for_route(TelegramRoute(entry.chat_id, entry.thread_id))
            marker = _maint.ResumeMarker(
                requested_at=requested_at, source=source, entries=entries,
                inflight_task_ids=self._collect_inflight_task_ids(),
                inbox_wakes=self._snapshot_inbox_wakes(),
                reset_sequence=self._reset_sequence(),
                kept=self._collect_kept_entries(entries),
            )
            # Replace in place: the previous checkpoint remains durable until
            # the refreshed checkpoint is successfully written and renamed.
            _maint.write_marker(self._shutdown_marker_path(), marker)
            self._maintenance_marker_path().unlink(missing_ok=True)
        else:
            _maint.discard_resume_markers(self._state_dir())
            core_runner.nothing_resumes()
        self.discard_crash_snapshot_for_kill_switch()
        # The host recovery timer respects this latch. The wrapper clears it
        # on its next explicit start or boot autostart, not on stop.
        _maint.write_marker(
            _maint.shutdown_sentinel_path(self._state_dir()),
            _maint.ResumeMarker(requested_at, source, []),
        )
        return entries

    async def request_shutdown(
        self, *, route: TelegramRoute, bot: Any, autoresume: bool, source: str,
        delay_seconds: float = 1.0,
    ) -> int:
        """Stage an optional durable checkpoint, then leave Supervisor STOPPED."""
        if self._maintenance_restart_requested:
            return 0
        self._maintenance_restart_requested = True
        requested_at = time.time()
        try:
            self._stage_shutdown(autoresume=autoresume, source=source, requested_at=requested_at)
            try:
                await self._send_before_exit(
                    route=route, bot=bot,
                    text=(
                        "shutdown: auto-resume staged. Stopping OBS only; the computer stays on. "
                        "Agents still running at shutdown will resume once at the next OBS startup, "
                        "even after a long outage."
                        if autoresume else
                        "shutdown: stopping OBS only; the computer stays on. No running agents will auto-resume."
                    ),
                    disable_notification=True,
                )
            except Exception:
                logger.debug("shutdown notice failed", exc_info=True)
            if delay_seconds > 0:
                await asyncio.sleep(delay_seconds)
            # The notice/delay yielded to running agents and /stop commands.
            # Refresh after all awaits, then synchronously stop: no new turn,
            # completion or explicit stop can slip between checkpoint and stop.
            entries = self._stage_shutdown(autoresume=autoresume, source=source, requested_at=requested_at)
            logger.warning("[shutdown] requested source=%s autoresume=%s routes=%d", source, autoresume, len(entries))
            _maint.stop_daemon()
            return len(entries)
        except Exception:
            _maint.shutdown_sentinel_path(self._state_dir()).unlink(missing_ok=True)
            _maint.discard_resume_markers(self._state_dir())
            self._maintenance_restart_requested = False
            self._crash_snapshot_disabled = False
            logger.exception("[shutdown] preparation or Supervisor stop failed; OBS remains running")
            await self._send_system_message(
                route=route, bot=bot,
                text="shutdown failed; OBS is still running and no auto-resume is staged.",
                disable_notification=True,
            )
            return 0

    async def request_plain_restart(self, *, route: TelegramRoute, bot: Any, source: str, delay_seconds: float = 1.0) -> None:
        """Kill-switch restart from inside the daemon: discard every resume file, then exit."""
        if self._maintenance_restart_requested:
            return
        self._maintenance_restart_requested = True
        _maint.discard_resume_markers(self._state_dir())
        self.discard_crash_snapshot_for_kill_switch()
        await asyncio.to_thread(core_runner.nothing_resumes)
        logger.warning("[plain_restart] requested source=%s; nothing will be resumed", source)
        try:
            await self._send_before_exit(
                route=route,
                bot=bot,
                text="plain restart: OBS restarts and nothing is resumed (kill switch).",
                disable_notification=True,
            )
        except Exception:
            logger.debug("plain restart notice failed", exc_info=True)
        if delay_seconds > 0:
            await asyncio.sleep(delay_seconds)
        self._maintenance_terminate()

    def _mark_restored_team_inboxes_read(self, inbox_keys: set[tuple[str, str]]) -> None:
        for team_name, agent_name in sorted(inbox_keys):
            route = self._route_inbox_targets.get((team_name, agent_name))
            state = self._get_state(route, create=False) if route is not None else None
            inbox_path = self._team_inbox_path(team_name, agent_name)
            if state is not None and state.idle_reset_pending:
                continue
            if not inbox_path.exists():
                continue
            try:
                entries = json.loads(inbox_path.read_text(encoding="utf-8"))
            except Exception:
                logger.debug("Failed reading restored team inbox for startup mark-read: %s", inbox_path, exc_info=True)
                continue
            if not isinstance(entries, list):
                continue
            changed = False
            for item in entries:
                if isinstance(item, dict) and not bool(item.get("read", False)):
                    if self._outage_inbox_floor is not None:
                        # B9: restarting is not a read acknowledgement. A launcher
                        # may not yet have consumed its pre-outage final report.
                        continue
                    message_ts = self._try_parse_rfc3339_timestamp(item.get("timestamp"))
                    if (token_savings.enabled("wake_full_messages") and message_ts is not None
                            and message_ts >= self._inbox_wake_floor - 2 * 3600):
                        # obs-145: delivery marks read, so a recent unread
                        # message may not have reached the model yet.
                        continue
                    if message_ts is not None and message_ts >= self._inbox_wake_floor:
                        # Sent during the outage of a non-kill-switch restart:
                        # leave unread so the inbox poller wakes the agent.
                        continue
                    item["read"] = True
                    changed = True
            if not changed:
                continue
            try:
                inbox_path.write_text(json.dumps(entries, ensure_ascii=True), encoding="utf-8")
                logger.info(
                    "Marked restored team inbox messages read on daemon startup: team=%s agent=%s",
                    team_name,
                    agent_name,
                )
            except Exception:
                logger.debug("Failed writing restored team inbox startup mark-read: %s", inbox_path, exc_info=True)

    def _set_topic_metadata(
        self,
        *,
        route: TelegramRoute,
        title: str | None = None,
        icon_custom_emoji_id: str | None = None,
    ) -> None:
        existing = self._topic_metadata_by_route.get(route, _TopicMetadata())
        next_title = existing.title
        next_icon = existing.icon_custom_emoji_id
        if isinstance(title, str):
            stripped = title.strip()
            next_title = stripped or next_title
        if isinstance(icon_custom_emoji_id, str):
            stripped_icon = icon_custom_emoji_id.strip()
            next_icon = stripped_icon or next_icon
        updated = _TopicMetadata(title=next_title, icon_custom_emoji_id=next_icon)
        self._topic_metadata_by_route[route] = updated

        state = self._get_state(route, create=False)
        if state is not None:
            if updated.title:
                state.topic_title = updated.title
            if updated.icon_custom_emoji_id:
                state.topic_icon_custom_emoji_id = updated.icon_custom_emoji_id
            self._persist_state_for_route(route)

    def _update_topic_metadata_from_message(self, message) -> None:
        route = self._route_for_message(message)
        if route.thread_id is None:
            return
        created = getattr(message, "forum_topic_created", None)
        edited = getattr(message, "forum_topic_edited", None)
        title = None
        icon_custom_emoji_id = None
        if created is not None:
            title = getattr(created, "name", None) or title
            icon_custom_emoji_id = (
                getattr(created, "icon_custom_emoji_id", None) or icon_custom_emoji_id
            )
        if edited is not None:
            title = (
                getattr(edited, "name", None)
                or getattr(edited, "title", None)
                or title
            )
            edited_icon = getattr(edited, "icon_custom_emoji_id", None)
            if isinstance(edited_icon, str):
                icon_custom_emoji_id = edited_icon
        self._set_topic_metadata(
            route=route,
            title=title,
            icon_custom_emoji_id=icon_custom_emoji_id,
        )

    def _active_fork_task_ids(self) -> set[str]:
        """Every task id some route currently lists as an active child, in one pass."""
        active: set[str] = set()
        for state in self._states_by_route.values():
            if state.active_fork_task_ids:
                active.update(state.active_fork_task_ids)
        return active

    def _is_fork_task_running(
        self,
        record: _ForkTaskRecord,
        *,
        completing_task_id: str | None = None,
        active_task_ids: set[str] | None = None,
    ) -> bool:
        """``active_task_ids``: a ``_active_fork_task_ids()`` result taken with no
        await since, for callers that test many records (obs-54: testing each of
        ~11k records against ~7k routes blocked the event loop 2-7 s per idle
        sweep)."""
        if record.task_id == completing_task_id:
            return False
        task = self._fork_task_tasks.get(record.task_id)
        if task is not None and not task.done():
            return True
        if active_task_ids is not None:
            return record.task_id in active_task_ids
        return any(record.task_id in state.active_fork_task_ids for state in self._states_by_route.values())

    def _idle_claude_process_candidates(
        self,
        *,
        completing_task_id: str | None = None,
        skip_reasons: dict[str, int] | None = None,
    ) -> list[_IdleClaudeProcessCandidate]:
        def skip(reason: str) -> None:
            if skip_reasons is not None:
                skip_reasons[reason] = skip_reasons.get(reason, 0) + 1

        candidates: list[_IdleClaudeProcessCandidate] = []
        active_task_ids = self._active_fork_task_ids()
        for record in self._fork_tasks_by_id.values():
            if not record.idle_ready:
                skip("not_idle_ready")
                continue
            if not (record.team_name or "").strip() or not (record.agent_name or "").strip():
                skip("missing_team_or_agent")
                continue
            if self._is_fork_task_running(
                record, completing_task_id=completing_task_id, active_task_ids=active_task_ids,
            ):
                skip("running")
                continue
            child_state = self._states_by_route.get(record.child_route)
            if child_state is None:
                skip("missing_child_state")
                continue
            if child_state.busy:
                skip("busy")
                continue
            if child_state.hook_state.execution_active:
                skip("execution_active")
                continue
            if not child_state.session_manager.has_connected_client():
                skip("no_connected_client")
                continue
            candidates.append(
                _IdleClaudeProcessCandidate(
                    record=record,
                    state=child_state,
                    idle_at=record.completed_at or record.created_at,
                )
            )
        candidates.sort(key=lambda candidate: (candidate.idle_at, candidate.record.task_id))
        return candidates

    async def _prune_idle_claude_processes(
        self,
        *,
        completing_task_id: str | None = None,
    ) -> int:
        pruned = await self._prune_idle_task_processes(completing_task_id=completing_task_id)
        return pruned + await self._prune_idle_route_processes(completing_task_id=completing_task_id)

    def _evictable_idle_state(
        self,
        state: TelegramSessionState,
        active_task_ids: set[str],
        *,
        completing_task_id: str | None = None,
    ) -> bool:
        """An idle route whose CLI may be closed: not working, nothing waiting, no live children."""
        if state.busy or state.hook_state.execution_active:
            return False
        if state.pending_messages or state.inbox_wake_pending:
            return False
        lock = self._route_locks.get(state.route)
        if lock is not None and lock.locked():
            return False
        if not state.session_manager.has_connected_client() or _cli_has_child_processes(state):
            return False
        task_id = self._fork_task_by_child_route.get(state.route)
        record = self._fork_tasks_by_id.get(task_id) if task_id else None
        return record is None or not self._is_fork_task_running(
            record, completing_task_id=completing_task_id, active_task_ids=active_task_ids,
        )

    def _route_idle_kill_after(self) -> float | None:
        """Seconds of idleness after which any route's CLI closes; None disables.

        Daniel 2026-12-02 13:12Z: kill every agent's CLI the moment it goes idle and
        rebuild it from JSONL on the next message. claude_kill_on_idle (on in prod)
        now covers every route kind; without it the age eviction still applies.
        """
        if self._config.claude_kill_on_idle:
            return 0.0
        evict_after = float(getattr(self._config, "claude_idle_evict_seconds", 0.0) or 0.0)
        return evict_after if evict_after > 0 else None

    def _make_cli_slot_acquirer(self, state: TelegramSessionState):
        async def _acquire():
            return await self._acquire_cli_slot(state)

        return _acquire

    def _is_active_cli_state(self, state: TelegramSessionState) -> bool:
        return state.session_manager.has_connected_client() and (
            state.busy or state.hook_state.execution_active
        )

    def _parent_waiting_on_child(self, state: TelegramSessionState) -> bool:
        """True when this start is a child whose parent is blocked on it right now.

        Only the launching parent's own AgentTaskOutput(block=true) on this child
        counts (``_fork_task_output`` records it). A parent that is merely mid-turn
        does not: it may be doing unrelated work (review of ops-1028.3).
        """
        task_id = self._fork_task_by_child_route.get(state.route)
        if not task_id:
            return False
        return self._cli_parent_waits.get(task_id, 0) > 0

    def _cli_waiter_may_take_slot(self, token: int, now: float, valve_seconds: float) -> bool:
        """Who gets a free slot: starts that have waited the valve time go first, oldest
        first, whatever their model, so neither hosted nor local work can starve. Among
        the rest, hosted or user-facing starts go before local ones."""
        since, priority = self._cli_waiters[token]
        aged = [(start, seq) for seq, (start, _) in self._cli_waiters.items() if now - start >= valve_seconds]
        if aged:
            return min(aged) == (since, token)
        if self._cli_boosts:
            return token == max(self._cli_boosts, key=self._cli_boosts.get)
        return token == min(self._cli_waiters, key=lambda k: (not self._cli_waiters[k][1], k))

    async def _acquire_cli_slot(self, state: TelegramSessionState):
        """Admit CLI starts under a real ceiling (ops-1028.3, vault-twd7d).

        Active CLIs and admitted-but-unconnected starts count toward the cap. A free
        slot goes first to starts that have waited the valve time, oldest first, then
        to hosted or user-facing starts, then to local ones (_cli_waiter_may_take_slot).
        Nothing starts beyond the cap except Daniel's and Pati's own messages and a
        child whose parent is blocked on it in AgentTaskOutput (Daniel 2026-12-09
        00:18Z: "20 is a conservative limit"); that child goes over only while host
        and container memory meet the floor, one over-cap start connecting at a time.
        """
        cap = int(getattr(self._config, "claude_live_process_cap", 0) or 0)
        if cap <= 0:
            return None
        model = self._state_model_name(state)
        user_facing = state.route not in self._fork_task_by_child_route or (
            "new_chat_guard.py" in str(state.session_manager.user_hooks or "")
        )
        priority = not _maint.is_local_model(model) or user_facing
        valve_seconds = float(
            getattr(self._config, "claude_cap_overflow_after_seconds", _CLI_CAP_MAX_WAIT_SECONDS)
        )
        token: int | None = None
        overflow_reserved = False
        waited_since: float | None = None
        overflow_refusal_logged = False
        entry_stop = state.hook_state.stop_requested_at
        try:
            while True:
                stop = state.hook_state.stop_requested_at
                if stop is not None and stop != entry_stop:
                    # vault-twd7d.3: a start stopped while it waits takes no slot.
                    _event_tap.emit_route("cli_wait_stopped", self, state.route, state=state, cap=cap)
                    logger.info("[cli_cap] start on route=%s stopped while waiting", state.route)
                    raise SessionConnectStopped()
                if getattr(state.session_manager, "turn_direct_human", False):
                    active = sum(
                        1 for other in self._states_by_route.values()
                        if other is not state and self._is_active_cli_state(other)
                    )
                    if waited_since is not None or active + self._cli_slots_pending >= cap:
                        logger.warning("[cli_cap] direct human message on route=%s bypasses the cap", state.route)
                    break
                now = time.monotonic()
                if token is None:
                    self._cli_waiter_seq += 1
                    token = self._cli_waiter_seq
                    self._cli_waiters[token] = (now, priority)
                    self._cli_waiter_routes[token] = state.route
                active = sum(
                    1 for other in self._states_by_route.values()
                    if other is not state and self._is_active_cli_state(other)
                )
                full = active + self._cli_slots_pending >= cap
                if not full and self._cli_waiter_may_take_slot(token, now, valve_seconds):
                    break
                if waited_since is None:
                    waited_since = now
                    _event_tap.emit_route("cli_wait", self, state.route, state=state, cap=cap)
                    logger.warning(
                        "[cli_cap] cap=%d active=%d pending=%d; start on route=%s waits "
                        "(model=%s priority=%s waiting=%d)",
                        cap, active, self._cli_slots_pending, state.route, model, priority, len(self._cli_waiters),
                    )
                if (
                    full
                    and not self._cli_overflow_pending
                    and self._parent_waiting_on_child(state)
                ):
                    floor = float(getattr(self._config, "claude_cap_overflow_min_available_gib", 16.0) or 0.0)
                    available = _available_memory_gib()
                    if available is not None and available >= floor:
                        logger.warning(
                            "[cli_cap] cap=%d full; admitting route=%s over the cap: its parent waits on it "
                            "(waited %.0fs, available %.1f GiB >= %.1f GiB) model=%s",
                            cap, state.route, now - waited_since, available, floor, model,
                        )
                        self._cli_overflow_pending += 1
                        overflow_reserved = True
                        break
                    if not overflow_refusal_logged:
                        overflow_refusal_logged = True
                        logger.warning(
                            "[cli_cap] route=%s: parent waits on it but memory is short "
                            "(available %s GiB < %.1f GiB); it waits for a slot",
                            state.route,
                            "unknown" if available is None else f"{available:.1f}", floor,
                        )
                await asyncio.sleep(_CLI_CAP_WAIT_SECONDS)
        finally:
            if token is not None:
                self._cli_waiters.pop(token, None)
                self._cli_waiter_routes.pop(token, None)
                self._cli_boosts.pop(token, None)
        if waited_since is not None:
            logger.info("[cli_cap] start on route=%s admitted after %.1fs", state.route, time.monotonic() - waited_since)
        self._cli_slots_pending += 1
        released = False

        def _release() -> None:
            nonlocal released
            if not released:
                released = True
                self._cli_slots_pending -= 1
                if overflow_reserved:
                    self._cli_overflow_pending -= 1

        return _release

    def _schedule_idle_route_kill(self, state: TelegramSessionState) -> None:
        """Close this route's CLI right after its turn, once nothing else claims the route."""
        if self._route_idle_kill_after() != 0.0:
            return

        async def _kill_when_idle() -> None:
            await asyncio.sleep(_IDLE_KILL_SETTLE_SECONDS)
            if self._states_by_route.get(state.route) is not state:
                return
            if not self._evictable_idle_state(state, self._active_fork_task_ids()):
                return
            if await state.session_manager.disconnect_idle_client(direct_kill=True):
                logger.info("[idle_kill] closed CLI of idle route=%s", state.route)

        task = asyncio.create_task(_kill_when_idle())
        self._idle_kill_tasks.add(task)
        task.add_done_callback(self._idle_kill_tasks.discard)

    async def _prune_idle_route_processes(self, *, completing_task_id: str | None = None) -> int:
        """vault-s40i5: close any route's idle CLI, whatever kind of agent it is.

        The task sweep only sees idle-ready AgentTask records, so trunks, direct chats,
        the Registry, schedule-driven roots and tasks resumed after a restart (which never
        get idle_ready back) kept their CLIs forever: 153-158 of them held 32-34 GB RAM
        plus 16 GB swap before the 2026-12-02 host OOM storm. The turn-end kill
        (_schedule_idle_route_kill) is the main path; this sweep catches the rest.
        The next message resumes the session from its JSONL.
        """
        kill_after = self._route_idle_kill_after()
        if kill_after is None:
            return 0
        now = time.time()
        active_task_ids = self._active_fork_task_ids()
        pruned = 0
        selected: list[str] = []
        for route, state in list(self._states_by_route.items()):
            if state.busy:
                continue
            last_activity = getattr(state.session_manager, "last_activity", None)
            if last_activity is None or now - last_activity < kill_after:
                continue
            if not self._evictable_idle_state(state, active_task_ids, completing_task_id=completing_task_id):
                continue
            if await state.session_manager.disconnect_idle_client(direct_kill=True):
                pruned += 1
                selected.append(f"{route.chat_id}:{route.thread_id}")
        if pruned:
            logger.info(
                "Claude idle route pruning kill_after=%.0fs pruned=%d routes=%s",
                kill_after, pruned, selected,
            )
        return pruned

    async def _prune_idle_task_processes(
        self,
        *,
        completing_task_id: str | None = None,
    ) -> int:
        skip_reasons: dict[str, int] = {}
        candidates = self._idle_claude_process_candidates(
            completing_task_id=completing_task_id,
            skip_reasons=skip_reasons,
        )
        cap = self._config.claude_idle_process_cap
        kill_on_idle = self._config.claude_kill_on_idle
        mode = "disabled"
        overage = 0
        to_prune: list[_IdleClaudeProcessCandidate] = []

        if kill_on_idle:
            mode = "kill_on_idle"
            to_prune = candidates
            overage = len(candidates)
        else:
            if cap is not None:
                mode = "cap"
                overage = len(candidates) - max(cap, 0)
                if overage > 0:
                    to_prune = candidates[:overage]
            evict_after = float(getattr(self._config, "claude_idle_evict_seconds", 0.0) or 0.0)
            if evict_after > 0:
                # vault-u3b.78: age-based eviction on top of any cap.
                now = time.time()
                selected = {id(candidate) for candidate in to_prune}
                aged = [
                    candidate
                    for candidate in candidates
                    if id(candidate) not in selected and now - candidate.idle_at >= evict_after
                ]
                to_prune = to_prune + aged
                mode = "cap+age" if mode == "cap" else "age"
                overage = max(overage, 0) + len(aged)

        if mode == "disabled":
            logger.debug(
                "Claude idle process pruning skipped mode=%s cap=%s kill_on_idle=%s candidates=%d overage=%d skips=%s completing_task_id=%s",
                mode,
                cap,
                kill_on_idle,
                len(candidates),
                overage,
                skip_reasons,
                completing_task_id,
            )
            return 0
        if not to_prune:
            logger.info(
                "Claude idle process pruning skipped mode=%s cap=%s kill_on_idle=%s candidates=%d overage=%d skips=%s completing_task_id=%s",
                mode,
                cap,
                kill_on_idle,
                len(candidates),
                overage,
                skip_reasons,
                completing_task_id,
            )
            return 0

        selected_task_ids = [candidate.record.task_id for candidate in to_prune]
        pruned = 0
        prune_skip_reasons: dict[str, int] = {}
        for candidate in to_prune:
            if self._is_fork_task_running(candidate.record, completing_task_id=completing_task_id):
                prune_skip_reasons["became_running"] = prune_skip_reasons.get("became_running", 0) + 1
                continue
            if candidate.state.busy:
                prune_skip_reasons["became_busy"] = prune_skip_reasons.get("became_busy", 0) + 1
                continue
            if candidate.state.hook_state.execution_active:
                prune_skip_reasons["became_execution_active"] = prune_skip_reasons.get("became_execution_active", 0) + 1
                continue
            if await candidate.state.session_manager.disconnect_idle_client(direct_kill=True):
                pruned += 1
            else:
                prune_skip_reasons["disconnect_no_client"] = prune_skip_reasons.get("disconnect_no_client", 0) + 1

        logger.info(
            "Claude idle process pruning mode=%s cap=%s kill_on_idle=%s candidates=%d selected=%d pruned=%d overage=%d skips=%s prune_skips=%s selected_task_ids=%s completing_task_id=%s",
            mode,
            cap,
            kill_on_idle,
            len(candidates),
            len(to_prune),
            pruned,
            overage,
            skip_reasons,
            prune_skip_reasons,
            selected_task_ids,
            completing_task_id,
        )
        return pruned

    def _build_session_state(
        self,
        route: TelegramRoute,
        *,
        topic_title: str | None = None,
    ) -> TelegramSessionState:
        # vault-b22t: queued input reaches the agent at its next tool boundary.
        hook_state = HookState(soft_queue_delivery=True)
        state = TelegramSessionState(
            route=route,
            hook_state=hook_state,
            session_manager=SessionManager(config=self._config, hook_state=hook_state),
            topic_title=topic_title
            or self._topic_metadata_for_route(route).title
            or self._default_topic_title(route),
            topic_icon_custom_emoji_id=self._topic_metadata_for_route(route).icon_custom_emoji_id,
        )
        hook_state.fork_task_launcher = self._make_fork_task_launcher(route)
        hook_state.launch_names_private = lambda: self._r38_mode(route) is not None or self._r38_route_is_local(route)
        state.session_manager.client_slot_acquirer = self._make_cli_slot_acquirer(state)
        hook_state.fork_task_outputter = self._make_fork_task_outputter(route)
        hook_state.fork_task_stopper = self._make_fork_task_stopper(route)
        hook_state.cron_creator = self._make_cron_creator(route)
        hook_state.cron_lister = self._make_cron_lister(route)
        hook_state.cron_deleter = self._make_cron_deleter(route)
        hook_state.inbox_recipient_validator = self._make_inbox_recipient_validator(route)
        hook_state.inbox_message_notifier = self._make_inbox_message_notifier(route)
        hook_state.external_agent_router = _ExternalAgentRouterProxy(self)
        hook_state.inbox_content_gate = self._make_inbox_content_gate(route)
        hook_state.inbox_read_gate = self._make_inbox_read_gate(route)
        def acknowledge_reset_inbox(team: str, agent: str) -> None:
            if not state.idle_reset_pending or self._state_inbox_projection(state, allow_jsonl_lookup=False) != (team, agent):
                return
            state.idle_reset_pending = False
            try:
                self._persist_state_for_route(route)
            except Exception:
                state.idle_reset_pending = True
                logger.warning("Could not persist reset inbox acknowledgment for route=%s", route)
        hook_state.inbox_read_acknowledged = acknowledge_reset_inbox
        hook_state.stop_event_notifier = self._make_stop_event_notifier(route)
        hook_state.context_snapshot_provider = self._make_context_snapshot_provider(route)
        hook_state.team_status_provider = self._make_team_status_provider(route)
        hook_state.vault_path = self._config.vault_path
        return state

    def _get_state(
        self,
        route: TelegramRoute,
        *,
        create: bool = True,
        topic_title: str | None = None,
        apply_default_new_chat_hooks: bool = True,
    ) -> TelegramSessionState | None:
        state = self._states_by_route.get(route)
        if state is None and create:
            state = self._build_session_state(route, topic_title=topic_title)
            if apply_default_new_chat_hooks and self._default_new_chat_hooks is not None:
                state.session_manager.user_hooks = dict(self._default_new_chat_hooks)
            new_effort = getattr(self._config, "new_session_effort_level", None)
            if new_effort and state.session_manager.effort_override is None:
                # Saved per route: restored sessions never reach this branch.
                state.session_manager.effort_override = new_effort
            self._states_by_route[route] = state
            self._persist_state_for_route(route)
            self._maybe_seed_default_schedule(route=route)
            if route.thread_id is not None:
                self._schedule_name_refresh(route.chat_id)
        if state is not None and topic_title:
            if not state.topic_title:
                state.topic_title = topic_title
            self._set_topic_metadata(route=route, title=topic_title)
        return state

    def _bind_state_session(self, state: TelegramSessionState) -> None:
        session_id = state.session_id
        if session_id:
            self._r38_note_session(state)
            self._route_by_session_id[session_id] = state.route
            self._upsert_route_inbox_target(state)
            self._persist_state_for_route(state.route)
            self._record_task_session(state, session_id)

    def _record_task_session(self, state: TelegramSessionState, session_id: str) -> None:
        """Put the route's current session id on its AgentTask handle, durably (vault-1i53).

        Runs on every event of a run, so a fresh child's handle names its session
        from the CLI's init message on, not from its first wake or resume:
        AgentTaskOutput, AgentTaskStop, the rounds watchdog and crash recovery
        can find a child that is still in, or died in, its first turn.
        """
        record = self._find_task_by_child_route(state.route)
        if record is None or record.child_session_id == session_id:
            return
        self._r38_note_session(state)
        previous = record.child_session_id
        record.child_session_id = session_id
        self._persist_task_handle_record(record)
        self._persist_team_worker_record(record)
        logger.info(
            "[agent_task] session recorded task_id=%s agent=%s session_id=%s previous=%s route=%s",
            record.task_id,
            record.agent_name,
            session_id,
            previous or None,
            state.route,
        )

    def _unbind_route_sessions(self, route: TelegramRoute) -> None:
        stale = [session_id for session_id, mapped_route in self._route_by_session_id.items() if mapped_route == route]
        for session_id in stale:
            self._route_by_session_id.pop(session_id, None)

    def _get_route_lock(self, route: TelegramRoute) -> asyncio.Lock:
        lock = self._route_locks.get(route)
        if lock is None:
            lock = asyncio.Lock()
            self._route_locks[route] = lock
        return lock

    def _make_fork_task_launcher(self, route: TelegramRoute):
        async def _launch(args: dict[str, Any]) -> dict[str, Any]:
            return await self._launch_fork_task(route=route, args=args)

        return _launch

    def _make_fork_task_outputter(self, route: TelegramRoute):
        async def _output(args: dict[str, Any]) -> dict[str, Any]:
            return await self._fork_task_output(route=route, args=args)

        return _output

    def _make_fork_task_stopper(self, route: TelegramRoute):
        async def _stop(args: dict[str, Any]) -> dict[str, Any]:
            return await self._fork_task_stop(route=route, args=args)

        return _stop

    def _make_cron_creator(self, route: TelegramRoute):
        async def _create(args: dict[str, Any]) -> dict[str, Any]:
            return await self._cron_create(route=route, args=args)

        return _create

    def _make_cron_lister(self, route: TelegramRoute):
        async def _list(args: dict[str, Any]) -> dict[str, Any]:
            _ = args
            return await self._cron_list(route=route)

        return _list

    def _make_cron_deleter(self, route: TelegramRoute):
        async def _delete(args: dict[str, Any]) -> dict[str, Any]:
            return await self._cron_delete(route=route, args=args)

        return _delete

    def _make_inbox_message_notifier(self, route: TelegramRoute):
        async def _notify(payload: dict[str, Any]) -> dict[str, Any] | None:
            return await self._handle_inbox_message_notification(
                sender_route=route,
                payload=payload,
            )

        return _notify

    @staticmethod
    def _notification_failure_reason(exc: Exception) -> str:
        if isinstance(exc, _TopicDeletedError):
            return "recipient topic was deleted"
        message = str(exc).strip()
        if "child_state is none" in message.lower():
            return "recipient has no current route binding"
        return message or "recipient wake failed"

    def _make_inbox_read_gate(self, route: TelegramRoute):
        def _gate(payload: dict[str, Any]) -> str | None:
            if self._r38_route_is_local(route):
                return None
            team_name = str(payload.get("team_name") or "").strip()
            agent = str(payload.get("agent") or "").strip()
            target = self._control_agent_state(team_name, agent) if team_name and agent else None
            target_route = target.route if target is not None else None
            if target_route is None and team_name and agent:
                # Not loaded in this process: the task record still names its route (review-2 B3).
                record = self._resolve_team_worker_record(team_name=team_name, agent_name=agent)
                target_route = record.child_route if record is not None else None
            if target_route is not None and self._r38_mode(target_route) is not None:
                return (
                    "R38: that agent reads Daniel's recordings and its inbox may hold what derives from "
                    "them, so only a local model may read it"
                )
            return None

        return _gate

    def _make_inbox_content_gate(self, route: TelegramRoute):
        def _gate(payload: dict[str, Any]) -> dict[str, Any]:
            content = payload.get("content")
            summary = payload.get("summary")
            if self._r38_mode(route) is None:
                return {"content": content, "summary": summary}
            team_name = str(payload.get("team_name") or "").strip()
            recipient = str(payload.get("recipient") or "").strip()
            target = None
            if team_name and recipient and not recipient.startswith("external:"):
                target_state = self._control_agent_state(team_name, recipient)
                target = target_state.route if target_state is not None else None
            # The sender label is free text the agent chooses; a marked agent sends under its own
            # OBS identity only (review B4), and logs carry only that.
            own_state = self._get_state(route, create=False)
            projection = self._state_inbox_projection(own_state, allow_jsonl_lookup=False) if own_state is not None else None
            sender = (projection[1] if projection and projection[1] else None) or f"r38-route-{route.chat_id}-{route.thread_id}"
            label = f"{team_name}/{recipient}"
            gated_content, applied = self._r38_outbound(
                source=route, recipient=target, text=content, surface="inbox",
                sender=sender, recipient_label=label,
            )
            if not applied:
                return {"content": content, "summary": summary, "sender": sender}
            # The summary is the sender's own words too; the recipient sees only the status word.
            status = (gated_content or "").split("\n", 1)[0].split(".", 1)[0].strip()
            return {"content": gated_content, "summary": status[:40] or None, "sender": sender}

        return _gate

    def _make_inbox_recipient_validator(self, route: TelegramRoute):
        async def _validate(payload: dict[str, Any]) -> dict[str, Any]:
            _ = route
            team_name = str(payload.get("team_name") or "").strip() or None
            agent_name = str(payload.get("recipient") or "").strip() or None
            status = self._recipient_delivery_status(team_name=team_name, agent_name=agent_name)
            if not status.get("deliverable") or payload.get("allow_cold_wake"):
                return status
            readiness = self._recipient_cache_readiness(team_name=team_name, agent_name=agent_name)
            if readiness is not None and readiness.cold:
                logger.info(
                    "[cache_readiness] blocked inbox wake team=%s recipient=%s idle=%.0fs family=%s",
                    team_name,
                    agent_name,
                    readiness.idle_seconds or 0,
                    readiness.family,
                )
                return {
                    "deliverable": False,
                    "cold": True,
                    "reason": _cache_readiness.cold_warning(
                        readiness, action="message to", target=agent_name or "recipient"
                    ),
                    "transcript": str(readiness.jsonl_path) if readiness.jsonl_path else None,
                }
            return status

        return _validate

    def _fork_source_model(
        self,
        *,
        state: TelegramSessionState,
        source_session_id: str | None,
        source_jsonl_path: Path | None,
        explicit: bool,
    ) -> "_fork_model.SourceModel":
        """Model and effort of the session a fork copies (fork_model.py)."""
        if not explicit or not source_session_id or source_session_id == state.session_id:
            return _fork_model.SourceModel(
                state.session_manager.effective_model,
                state.session_manager.effective_effort,
                "launcher",
            )
        route = self._route_by_session_id.get(source_session_id)
        owner = self._get_state(route, create=False) if route is not None else None
        if owner is not None and owner.session_id == source_session_id:
            return _fork_model.SourceModel(
                owner.session_manager.effective_model,
                owner.session_manager.effective_effort,
                "route",
            )
        jsonl_path = source_jsonl_path or find_session_jsonl(
            session_id=source_session_id, cwd=self._config.vault_path
        )
        model = _fork_model.jsonl_model(jsonl_path)
        if model:
            # The source's topic has moved to another session: carry the effort it ran at (obs-145).
            effort = self._state_store.load_session_effort(source_session_id)
            return _fork_model.SourceModel(model, effort, "jsonl")
        raise _fork_model.ForkModelError(
            f"cannot determine the model of session_source {source_session_id}: no live route owns "
            "it and its transcript has no model record. Pass model explicitly."
        )

    def _state_cache_readiness(
        self,
        *,
        state: TelegramSessionState | None,
        session_id: str | None,
    ) -> "_cache_readiness.Readiness | None":
        """Read-only cache-readiness of a target session (vault-vokl); None when unknown."""
        session_id = session_id or (state.session_id if state is not None else None)
        if not session_id:
            return None
        running = bool(state is not None and (state.busy or state.hook_state.execution_active))
        model_hint = None
        if state is not None:
            try:
                model_hint = state.session_manager.effective_model
                if callable(model_hint):
                    model_hint = model_hint()
            except Exception:
                model_hint = None
        try:
            jsonl_path = find_session_jsonl(session_id=session_id, cwd=self._config.vault_path)
            return _cache_readiness.assess(
                jsonl_path=jsonl_path,
                model_hint=model_hint if isinstance(model_hint, str) else None,
                running=running,
            )
        except Exception:
            logger.debug("cache readiness check failed session=%s", session_id, exc_info=True)
            return None

    def _recipient_cache_readiness(
        self,
        *,
        team_name: str | None,
        agent_name: str | None,
    ) -> "_cache_readiness.Readiness | None":
        record = self._resolve_team_worker_record(team_name=team_name, agent_name=agent_name)
        if record is not None:
            state = self._get_state(record.child_route, create=False)
            return self._state_cache_readiness(
                state=state,
                session_id=(state.session_id if state is not None else None) or record.child_session_id,
            )
        state = self._resolve_route_inbox_target(team_name=team_name, agent_name=agent_name)
        if state is None:
            return None
        return self._state_cache_readiness(state=state, session_id=state.session_id)

    def _make_stop_event_notifier(self, route: TelegramRoute):
        async def _notify(payload: dict[str, Any]) -> None:
            self._schedule_stop_events.put_nowait((route, payload))

        return _notify

    def _make_context_snapshot_provider(self, route: TelegramRoute):
        def _snapshot(**_: Any) -> dict[str, Any]:
            return self._build_hook_context_snapshot(route)

        return _snapshot

    def _make_team_status_provider(self, route: TelegramRoute):
        _ = route

        def _status(*, team_name: str | None = None, **_: Any) -> dict[tuple[str, str], dict[str, Any]]:
            requested_team = (team_name or "").strip()
            records: dict[tuple[str, str], dict[str, Any]] = {}
            active_task_ids = self._active_fork_task_ids()
            for record in self._fork_tasks_by_id.values():
                record_team = (record.team_name or "").strip()
                record_agent = (record.agent_name or "").strip()
                if not record_team or not record_agent or (requested_team and record_team != requested_team):
                    continue
                running = self._is_fork_task_running(record, active_task_ids=active_task_ids)
                child_state = self._states_by_route.get(record.child_route)
                if child_state is not None:
                    running = running or child_state.busy or child_state.hook_state.execution_active
                if running and record.stalled_since is not None:
                    runtime_status = "stalled"
                elif running:
                    runtime_status = "running"
                elif record.idle_ready:
                    runtime_status = "idle"
                elif record.status in {"completed", "failed", "stopped"}:
                    runtime_status = record.status
                else:
                    runtime_status = "unknown"
                payload: dict[str, Any] = {
                    "team_name": record_team,
                    "agent_name": record_agent,
                    "session_id": record.child_session_id,
                    "running": running,
                    "runtime_status": runtime_status,
                    "task_status": record.status,
                    "idle_ready": record.idle_ready,
                    "created_at": record.created_at,
                }
                if record.completed_at is not None:
                    payload["completed_at"] = record.completed_at
                if runtime_status == "stalled":
                    payload["stalled_since"] = record.stalled_since
                    # vault-kng7c (2): a stalled agent is not working; it only still
                    # holds its route (Daniel 2026-12-02: "should not show as running").
                    payload["running"] = False
                    payload["holds_route"] = True
                if child_state is not None and child_state.session_manager.last_activity is not None:
                    payload["last_activity"] = child_state.session_manager.last_activity
                records[(record_team, record_agent)] = payload
            for state in self._states_by_route.values():
                projection = self._state_inbox_projection(state, allow_jsonl_lookup=False)
                if projection is None or (requested_team and projection[0] != requested_team):
                    continue
                state_team, state_agent = projection
                payload = records.setdefault(
                    (state_team, state_agent),
                    {
                        "team_name": state_team,
                        "agent_name": state_agent,
                        "session_id": state.session_id,
                    },
                )
                running = bool(state.busy or state.hook_state.execution_active)
                if payload.get("runtime_status") != "stalled":
                    payload["running"] = running
                    payload["runtime_status"] = "running" if running else payload.get("runtime_status", "unknown")
                if state.session_manager.last_activity is not None:
                    payload["last_activity"] = state.session_manager.last_activity
            return records

        return _status

    def _is_authorized(self, user_id: int) -> bool:
        # SECURITY: empty allowed list = NO ONE can use the bot (deny by default)
        allowed = self._config.telegram_allowed_user_ids
        return bool(allowed) and user_id in allowed

    def _route_has_active_fork_tasks(self, state: TelegramSessionState) -> bool:
        return bool(state.active_fork_task_ids)

    def _should_emit_completion_summary(self, state: TelegramSessionState) -> bool:
        # Keep completion markers consistent across user topics, forks, and
        # delegated workers. Per-route suppression caused missing terminal
        # markers in child topics while scheduled runs still emitted summaries.
        _ = state
        return True

    def _current_topic_base(self, state: TelegramSessionState) -> str:
        return (state.topic_title or self._default_topic_title(state.route)).strip()

    def _current_topic_title(self, route: TelegramRoute) -> str:
        state = self._get_state(route, create=False)
        if state is None:
            return self._default_topic_title(route)
        return self._current_topic_base(state)

    def _build_hook_context_snapshot(self, route: TelegramRoute) -> dict[str, Any]:
        state = self._get_state(route, create=False)
        route_payload: dict[str, Any] = {
            "chat_id": route.chat_id,
            "thread_id": route.thread_id,
        }
        topic_metadata = self._topic_metadata_for_route(route)
        topic_title = (
            state.topic_title
            if state is not None and state.topic_title
            else topic_metadata.title
            or self._default_topic_title(route)
        )
        topic_payload: dict[str, Any] = {"title": topic_title}
        if topic_metadata.icon_custom_emoji_id:
            topic_payload["icon_custom_emoji_id"] = topic_metadata.icon_custom_emoji_id
        session_payload: dict[str, Any] = {
            "session_id": state.session_id if state is not None else None,
        }
        if state is not None:
            head = self._session_heads.get(state.session_id or "")
            if head:
                session_payload["head_uuid"] = head
        team_payload: dict[str, Any] | None = None
        if state is not None:
            projection = self._state_inbox_projection(state)
            if projection is not None:
                lineage = state.agent_lineage
                bootstrap = None
                if state.pending_obs_bootstrap:
                    try:
                        bootstrap = parse_obs_bootstrap_xml(state.pending_obs_bootstrap)
                    except Exception:
                        bootstrap = None
                if not lineage and bootstrap is not None and bootstrap.lineage:
                    lineage = bootstrap.lineage
                team_payload = {
                    "team_name": projection[0],
                    "agent_name": projection[1],
                    "lineage": list(lineage or ()),
                }
        effective_model = None
        if state is not None:
            effective_model = state.session_manager.effective_model or self._config.model
        return {
            "route": route_payload,
            "team": team_payload,
            "session": session_payload,
            "topic": topic_payload,
            "effective_model": effective_model or self._config.model,
        }

    def _next_auto_child_alias(self, state: TelegramSessionState) -> str:
        base = self._current_topic_base(state)
        if state.child_fork_base_title != base:
            state.child_fork_base_title = base
            state.child_fork_count = 0
        state.child_fork_count += 1
        self._persist_state_for_route(state.route)
        return f"F{state.child_fork_count}"

    def _child_topic_title_from_alias(self, state: TelegramSessionState, alias: str) -> str:
        _ = state
        label = normalize_lineage_name(alias)
        return (label or "F").strip()[:128]

    def _next_auto_child_title(self, state: TelegramSessionState) -> str:
        return self._child_topic_title_from_alias(state, self._next_auto_child_alias(state))

    def _next_topic_alias_and_title(
        self,
        state: TelegramSessionState,
        explicit: str | None,
    ) -> tuple[str, str]:
        alias = normalize_lineage_name(explicit)
        if alias:
            return alias, self._child_topic_title_from_alias(state, alias)
        alias = self._next_auto_child_alias(state)
        return alias, self._child_topic_title_from_alias(state, alias)

    def _ensure_state_lineage(
        self,
        state: TelegramSessionState,
        *,
        session_id: str | None = None,
    ) -> tuple[str, ...]:
        if state.agent_lineage:
            return state.agent_lineage
        if state.pending_obs_bootstrap:
            try:
                pending_bootstrap = parse_obs_bootstrap_xml(state.pending_obs_bootstrap)
            except Exception:
                pending_bootstrap = None
            if pending_bootstrap is not None and pending_bootstrap.lineage:
                state.agent_lineage = pending_bootstrap.lineage
                return pending_bootstrap.lineage
        bootstrap = find_latest_obs_bootstrap_for_session(
            session_id=session_id or state.session_id,
            cwd=self._config.vault_path,
        )
        if bootstrap is not None and bootstrap.lineage:
            state.agent_lineage = bootstrap.lineage
            return bootstrap.lineage
        root_name = normalize_lineage_name(self._current_topic_base(state)) or "General"
        state.agent_lineage = (root_name,)
        return state.agent_lineage

    def _default_team_projection(
        self,
        lineage: tuple[str, ...],
    ) -> tuple[str, str]:
        team_key = root_team_key_for_lineage(lineage)
        if len(lineage) <= 1:
            # Trunk: agent_name = team_key (they must be identical)
            return team_key, team_key
        return team_key, agent_name_for_lineage(lineage)

    def _get_parent_team_key(self, state: TelegramSessionState) -> str | None:
        """Extract the root_team_key from a state's SDK env overrides or bootstrap."""
        env = state.session_manager.sdk_env_overrides
        team = env.get("CLAUDE_CODE_TEAM_NAME", "").strip()
        if team:
            return team
        # Fallback: check pending bootstrap
        if state.pending_obs_bootstrap:
            try:
                bootstrap = parse_obs_bootstrap_xml(state.pending_obs_bootstrap)
                if bootstrap.root_team_key:
                    return bootstrap.root_team_key
            except Exception:
                pass
        return None

    def _own_inboxes(self, state: TelegramSessionState) -> set[tuple[str, str]]:
        """obs-145: the inboxes whose notices this route's turns may expand."""
        owners = {
            self._route_inbox_target_keys_by_route.get(state.route),
            self._state_inbox_projection(state, allow_jsonl_lookup=False),
        }
        record = self._fork_tasks_by_id.get(self._fork_task_by_child_route.get(state.route))
        if record is not None and record.team_name and record.agent_name:
            owners.add((record.team_name.strip(), record.agent_name.strip()))
        owners.discard(None)
        return owners

    def _state_inbox_projection(
        self,
        state: TelegramSessionState,
        *,
        allow_jsonl_lookup: bool = True,
        allow_default_projection: bool = True,
    ) -> tuple[str, str] | None:
        bootstrap = None
        if state.pending_obs_bootstrap:
            try:
                bootstrap = parse_obs_bootstrap_xml(state.pending_obs_bootstrap)
            except Exception:
                bootstrap = None
        lineage = state.agent_lineage
        if not lineage and bootstrap is not None and bootstrap.lineage:
            lineage = bootstrap.lineage
        session_bootstrap = (
            find_latest_obs_bootstrap_for_session(
                session_id=state.session_id,
                cwd=self._config.vault_path,
            )
            if allow_jsonl_lookup
            else None
        )
        if session_bootstrap is not None and not lineage and session_bootstrap.lineage:
            lineage = session_bootstrap.lineage
        if not lineage:
            return None
        env = state.session_manager.sdk_env_overrides
        team_name = (
            bootstrap.root_team_key
            if bootstrap is not None and bootstrap.root_team_key
            else None
        ) or env.get("CLAUDE_CODE_TEAM_NAME", "").strip() or (
            session_bootstrap.root_team_key if session_bootstrap is not None else ""
        )
        agent_name = (
            bootstrap.agent_name
            if bootstrap is not None and bootstrap.agent_name
            else None
        ) or env.get("CLAUDE_CODE_AGENT_NAME", "").strip() or (
            session_bootstrap.agent_name if session_bootstrap is not None else ""
        )
        if allow_default_projection and (not team_name or not agent_name):
            default_team_name, default_agent_name = self._default_team_projection(lineage)
            team_name = team_name or default_team_name
            if not agent_name:
                agent_name = team_name if len(lineage) <= 1 else default_agent_name
        key = self._team_worker_key(team_name, agent_name)
        if key is None:
            return None
        return key

    def _remove_route_inbox_target(self, route: TelegramRoute) -> None:
        existing_key = self._route_inbox_target_keys_by_route.pop(route, None)
        if existing_key is None:
            return
        mapped_route = self._route_inbox_targets.get(existing_key)
        if mapped_route == route:
            self._route_inbox_targets.pop(existing_key, None)

    def _upsert_route_inbox_target(
        self,
        state: TelegramSessionState,
        *,
        allow_jsonl_lookup: bool = True,
        persist_projection_config: bool = True,
    ) -> None:
        key = self._state_inbox_projection(
            state,
            allow_jsonl_lookup=allow_jsonl_lookup,
            allow_default_projection=True,
        )
        if key is None:
            self._remove_route_inbox_target(state.route)
            return
        bootstrap = None
        if state.pending_obs_bootstrap:
            try:
                bootstrap = parse_obs_bootstrap_xml(state.pending_obs_bootstrap)
            except Exception:
                bootstrap = None
        lineage = state.agent_lineage
        if (not lineage) and bootstrap is not None and bootstrap.lineage:
            lineage = bootstrap.lineage
        obs_metadata = self._build_team_projection_obs_metadata(
            lineage=lineage,
            team_name=key[0],
            agent_name=key[1],
            route=state.route,
            parent_agent_name=bootstrap.parent_agent_name if bootstrap is not None else None,
            parent_display_name=bootstrap.parent_display_name if bootstrap is not None else None,
        )
        self._remove_route_inbox_target(state.route)
        self._route_inbox_targets[key] = state.route
        self._route_inbox_target_keys_by_route[state.route] = key
        if not persist_projection_config:
            return
        self._upsert_team_projection_config(
            team_name=key[0],
            agent_name=key[1],
            child_session_id=state.session_id,
            obs_metadata=obs_metadata,
        )

    def _prime_obs_bootstrap(
        self,
        state: TelegramSessionState,
        *,
        lineage: tuple[str, ...],
        origin: str,
        is_fork: bool,
        agent_id: str | None = None,
        parent_session_id: str | None = None,
        team_name: str | None = None,
        agent_name: str | None = None,
        session_id: str | None = None,
    ) -> str:
        normalized_lineage = tuple(
            item
            for item in (normalize_lineage_name(value) for value in lineage)
            if item
        )
        state.agent_lineage = normalized_lineage
        resolved_team_name = (team_name or "").strip() or None
        resolved_agent_name = (agent_name or "").strip() or None
        if resolved_team_name is None or resolved_agent_name is None:
            default_team_name, default_agent_name = self._default_team_projection(normalized_lineage)
            resolved_team_name = resolved_team_name or default_team_name
            resolved_agent_name = resolved_agent_name or default_agent_name
        parent_agent_name: str | None = None
        parent_display_name: str | None = None
        if len(normalized_lineage) > 1:
            parent_lineage = normalized_lineage[:-1]
            parent_display_name = parent_lineage[-1]
            if len(parent_lineage) == 1:
                parent_display_name = format_root_display_name(
                    resolved_team_name,
                    parent_display_name,
                )
            parent_agent_name = agent_name_for_lineage(
                parent_lineage,
                team_key=resolved_team_name,
            )
        bootstrap_xml = build_obs_bootstrap_xml(
            lineage=normalized_lineage,
            origin=origin,
            is_fork=is_fork,
            session_id=session_id or state.session_id,
            agent_id=agent_id,
            parent_session_id=parent_session_id,
            root_team_key=resolved_team_name,
            agent_name=resolved_agent_name,
            parent_agent_name=parent_agent_name,
            parent_display_name=parent_display_name,
        )
        bootstrap_env = {
            **state.session_manager.sdk_env_overrides,
            **self._build_team_worker_env(
                team_name=resolved_team_name,
                agent_name=resolved_agent_name,
            ),
        }
        state.session_manager.set_sdk_env_overrides(bootstrap_env)
        self._upsert_team_projection_config(
            team_name=resolved_team_name,
            agent_name=resolved_agent_name,
            child_session_id=session_id or state.session_id,
            obs_metadata=self._build_team_projection_obs_metadata(
                lineage=normalized_lineage,
                team_name=resolved_team_name,
                agent_name=resolved_agent_name,
                route=state.route,
                parent_agent_name=parent_agent_name,
                parent_display_name=parent_display_name,
            ),
        )
        state.pending_obs_bootstrap = bootstrap_xml
        # Also store in hook_state so session_lineage can find it on first turn
        # (before the JSONL has the bootstrap written).
        if state.hook_state is not None:
            state.hook_state.pending_obs_bootstrap_xml = bootstrap_xml
        self._upsert_route_inbox_target(state)
        self._persist_state_for_route(state.route)
        return bootstrap_xml

    @staticmethod
    def _cron_error_result(text: str) -> dict[str, Any]:
        return {
            "content": [{"type": "text", "text": text}],
            "tool_use_result": {"error": text},
            "is_error": True,
        }

    @staticmethod
    def _cron_ok_result(payload: dict[str, Any]) -> dict[str, Any]:
        return {
            "content": [{"type": "text", "text": json.dumps(payload, ensure_ascii=True)}],
            "tool_use_result": payload,
        }

    @staticmethod
    def _parse_supported_cron_interval_seconds(expr: str) -> int | None:
        normalized = expr.strip().lower()
        if normalized == "@hourly":
            return 60 * 60
        if normalized == "@daily":
            return 24 * 60 * 60
        parts = normalized.split()
        if len(parts) != 5:
            return None
        minute, hour, day_of_month, month, day_of_week = parts

        def _step_value(token: str) -> int | None:
            if not token.startswith("*/"):
                return None
            raw = token[2:]
            if not raw.isdigit():
                return None
            value = int(raw)
            if value <= 0:
                return None
            return value

        if (
            (minutes := _step_value(minute)) is not None
            and hour == "*"
            and day_of_month == "*"
            and month == "*"
            and day_of_week == "*"
        ):
            return minutes * 60
        if (
            minute == "0"
            and (hours := _step_value(hour)) is not None
            and day_of_month == "*"
            and month == "*"
            and day_of_week == "*"
        ):
            return hours * 60 * 60
        if (
            minute == "0"
            and hour == "0"
            and (days := _step_value(day_of_month)) is not None
            and month == "*"
            and day_of_week == "*"
        ):
            return days * 24 * 60 * 60
        return None

    @staticmethod
    def _parse_rfc3339_timestamp(raw_value: str | None) -> float | None:
        if raw_value is None:
            return None
        normalized = raw_value.strip()
        if not normalized:
            return None
        if normalized.endswith("Z"):
            normalized = f"{normalized[:-1]}+00:00"
        parsed = datetime.fromisoformat(normalized)
        return parsed.timestamp()

    @staticmethod
    def _try_parse_rfc3339_timestamp(raw_value: object) -> float | None:
        if not isinstance(raw_value, str):
            return None
        try:
            return TelegramBot._parse_rfc3339_timestamp(raw_value)
        except Exception:
            return None

    # Schedule overlap validation removed — multiple schedules coexist freely.
    # Shorter intervals fire first; after max_runs exhaustion, longer ones take over.

    def _next_cron_fire_ts(
        self,
        *,
        cron_expr: str,
        base_ts: float,
        not_before_ts: float | None = None,
    ) -> float:
        if croniter is None:
            raise ValueError("croniter is not installed")
        # Explicit per-schedule UTC survives persistence and fresh-context repairs.
        # Plain expressions retain the ordinary user-timezone behavior.
        schedule_timezone = self._user_timezone
        if cron_expr.startswith("CRON_TZ=UTC "):
            cron_expr = cron_expr[len("CRON_TZ=UTC "):].strip()
            schedule_timezone = timezone.utc
        anchor = datetime.fromtimestamp(base_ts, timezone.utc).astimezone(schedule_timezone)
        try:
            itr = croniter(cron_expr, anchor)
            candidate = float(itr.get_next(float))
        except Exception as exc:
            raise ValueError(str(exc)) from exc
        if not_before_ts is not None and candidate < not_before_ts:
            anchor_nb = datetime.fromtimestamp(
                not_before_ts - 1.0, timezone.utc
            ).astimezone(schedule_timezone)
            try:
                itr = croniter(cron_expr, anchor_nb)
                candidate = float(itr.get_next(float))
            except Exception as exc:
                raise ValueError(str(exc)) from exc
        return candidate

    def _persist_topic_schedule(self, record: _TopicScheduleRecord) -> None:
        self._state_store.upsert_topic_schedule(
            schedule_id=record.schedule_id,
            chat_id=record.route.chat_id,
            thread_id=record.route.thread_id,
            description=record.description,
            schedule_mode=record.schedule_mode,
            cron_expr=record.cron_expr,
            trigger_kind=record.trigger_kind,
            interval_seconds=record.interval_seconds,
            prompt=record.prompt,
            run_mode="reset_session" if record.reset_session else "continue",
            recurring=record.recurring,
            enabled=record.enabled,
            run_count=record.run_count,
            max_runs=record.max_runs,
            from_ts=record.from_ts,
            until_ts=record.until_ts,
            inherit_mode=record.inherit_mode,
            next_run_at=record.next_run_at,
            last_run_at=record.last_run_at,
            last_success_at=record.last_success_at,
            last_error=record.last_error,
            max_retry_attempts=record.max_retry_attempts,
            retry_delay_seconds=record.retry_delay_seconds,
            retry_attempt_count=record.retry_attempt_count,
            prompt_file=record.prompt_file,
            generation=record.generation,
        )

    def _ensure_topic_schedule_owner(self, record: _TopicScheduleRecord, *, inherited_from=None):
        try:
            return self._resolve_topic_schedule_owner(record, inherited_from=inherited_from, background=False)
        except Exception:
            logger.warning("Schedule owner deferred; registration continues schedule_id=%s",
                           record.schedule_id, exc_info=True)
            if not hasattr(self, "_pending_schedule_owners"):
                self._pending_schedule_owners = {}
            prior_parent = self._pending_schedule_owners.get(record.schedule_id, (None, None))[1]
            self._pending_schedule_owners[record.schedule_id] = (record, inherited_from or prior_parent)
            return {"bead": None, "source": "pending", "pending": True,
                    "note": "Schedule registered; ownership repair queued off the event loop"}

    def _retire_topic_schedule_owner(self, sid):
        try:
            _schedule_scope.retire_schedule_owner(vault=self._config.vault_path, schedule_id=sid)
        except Exception:
            logger.warning("Schedule owner retirement deferred schedule_id=%s", sid, exc_info=True)
            if not hasattr(self, "_pending_schedule_owner_retirements"):
                self._pending_schedule_owner_retirements = set()
            self._pending_schedule_owner_retirements.add(sid)

    async def _repair_pending_schedule_owners(self):
        if self._schedule_owner_sweep_pending:
            ownership = await asyncio.to_thread(_schedule_scope.ScheduleOwnership.load, self._config.vault_path)
            if not any("owners map unreadable" in error for error in ownership.load_errors):
                self._pending_schedule_owner_retirements.update(
                    ownership.owners.keys() - self._topic_schedules_by_id.keys())
                self._schedule_owner_sweep_pending = False
        for sid in list(getattr(self, "_pending_schedule_owner_retirements", ())):
            try:
                await asyncio.to_thread(_schedule_scope.retire_schedule_owner,
                                        vault=self._config.vault_path, schedule_id=sid, blocking=True)
            except Exception:
                logger.warning("Schedule owner retirement remains pending schedule_id=%s", sid, exc_info=True)
            else:
                self._pending_schedule_owner_retirements.discard(sid)
        for sid, (record, inherited_from) in list(self._pending_schedule_owners.items()):
            if not self._owns_topic_schedule_record(record):
                self._pending_schedule_owners.pop(sid, None)
                self._retire_topic_schedule_owner(sid)
                continue
            try:
                await asyncio.to_thread(self._resolve_topic_schedule_owner, record,
                                        inherited_from=inherited_from, background=True)
            except Exception:
                logger.warning("Schedule ownership repair remains pending schedule_id=%s", sid, exc_info=True)
            else:
                self._pending_schedule_owners.pop(sid, None)
            finally:
                if not self._owns_topic_schedule_record(record):
                    self._retire_topic_schedule_owner(sid)

    def _resolve_topic_schedule_owner(self, record: _TopicScheduleRecord, *, inherited_from=None,
                                      background=False):
        owners = _schedule_scope.ScheduleOwnership.load(self._config.vault_path)
        bead, _ = owners.owner_of(schedule_id=record.schedule_id, description=record.description)
        if bead in owners.beads and owners.beads[bead].get("status") != "closed":
            return None
        state = self._get_state(record.route, create=False)
        if state is not None:
            team, agent, contexts = self._schedule_owner_contexts(state)
        else:
            team, agent = self._route_inbox_target_keys_by_route.get(
                record.route, (f"route-{record.route.chat_id}", f"route-{record.route.chat_id}-{record.route.thread_id}"))
            contexts = []
        if inherited_from is not None:
            parent_bead, parent_entry = owners.owner_of(
                schedule_id=inherited_from.schedule_id, description=inherited_from.description)
            if not parent_entry:
                parent_entry = owners.retired.get(inherited_from.schedule_id) or {}
                if parent_bead not in owners.beads or owners.beads[parent_bead].get("status") == "closed":
                    parent_bead = parent_entry.get("bead")
            if parent_bead in owners.beads and owners.beads[parent_bead].get("status") != "closed":
                contexts.insert(0, {"agent": parent_entry.get("owner_agent") or agent,
                                   "texts": [f"Task bead: {parent_bead}"], "source": "inherited-owner"})
                if state is None:
                    team = parent_entry.get("owner_team") or team
        texts = [record.prompt]
        if record.prompt_file:
            try:
                texts.append(self._read_schedule_prompt_file(record.prompt_file))
            except OSError:
                pass  # The existing fire-time prompt-file error remains separate from ownership.
        contexts.append({"agent": agent, "texts": texts, "source": "schedule-prompt"})
        return _schedule_scope.assign_creation_owner(
            vault=self._config.vault_path, schedule_id=record.schedule_id, description=record.description,
            team=team, agent=agent, session_id=state.session_id if state is not None else None, contexts=contexts,
            allow_create=background, blocking=background)

    def _register_topic_schedule(self, record: _TopicScheduleRecord) -> None:
        previous = self._topic_schedules_by_id.get(record.schedule_id)
        if previous is None:
            self._ensure_topic_schedule_owner(record)
        if previous is not None and previous.route != record.route:
            schedule_ids = self._schedule_ids_by_route.get(previous.route)
            if schedule_ids is not None:
                schedule_ids.discard(record.schedule_id)
                if not schedule_ids:
                    self._schedule_ids_by_route.pop(previous.route, None)
        self._topic_schedules_by_id[record.schedule_id] = record
        self._schedule_ids_by_route.setdefault(record.route, set()).add(record.schedule_id)
        self._persist_topic_schedule(record)

    def _delete_topic_schedule(self, schedule_id: str) -> None:
        self._schedule_spark_holds_notified.discard(schedule_id)
        record = self._topic_schedules_by_id.pop(schedule_id, None)
        if record is not None:
            schedule_ids = self._schedule_ids_by_route.get(record.route)
            if schedule_ids is not None:
                schedule_ids.discard(schedule_id)
                if not schedule_ids:
                    self._schedule_ids_by_route.pop(record.route, None)
        self._state_store.delete_topic_schedule(schedule_id=schedule_id)
        getattr(self, "_pending_schedule_owners", {}).pop(schedule_id, None)
        self._retire_topic_schedule_owner(schedule_id)

    def _owns_topic_schedule_record(self, record: _TopicScheduleRecord) -> bool:
        """Return True when *record* is still the registered schedule instance."""
        return self._topic_schedules_by_id.get(record.schedule_id) is record

    def _delete_topic_schedules_for_route(self, route: TelegramRoute) -> None:
        for schedule_id in list(self._schedule_ids_by_route.get(route, set())):
            self._delete_topic_schedule(schedule_id)
        self._schedule_ids_by_route.pop(route, None)
        self._state_store.delete_topic_schedules_for_route(
            chat_id=route.chat_id,
            thread_id=route.thread_id,
        )

    def _schedule_should_inherit(self, *, record: _TopicScheduleRecord, is_fork: bool) -> bool:
        mode = (record.inherit_mode or "none").strip().lower()
        if mode == "all":
            return True
        if mode == "fork":
            return is_fork
        return False

    def _inherit_topic_schedules(
        self,
        *,
        parent_route: TelegramRoute,
        child_route: TelegramRoute,
        is_fork: bool,
    ) -> None:
        now = time.time()
        parent_records = [
            self._topic_schedules_by_id[schedule_id]
            for schedule_id in sorted(self._schedule_ids_by_route.get(parent_route, set()))
            if schedule_id in self._topic_schedules_by_id
        ]
        for parent_record in parent_records:
            if not parent_record.enabled:
                continue
            if self._schedule_is_exhausted(parent_record, now):
                continue
            if not self._schedule_should_inherit(record=parent_record, is_fork=is_fork):
                continue
            child_record = _TopicScheduleRecord(
                schedule_id=uuid.uuid4().hex[:8],
                route=child_route,
                description=parent_record.description,
                schedule_mode=parent_record.schedule_mode,
                cron_expr=parent_record.cron_expr,
                trigger_kind=parent_record.trigger_kind,
                interval_seconds=parent_record.interval_seconds,
                prompt=parent_record.prompt,
                prompt_file=parent_record.prompt_file,
                reset_session=parent_record.reset_session,
                recurring=parent_record.recurring,
                enabled=True,
                run_count=0,
                max_runs=parent_record.max_runs,
                from_ts=parent_record.from_ts,
                until_ts=parent_record.until_ts,
                inherit_mode=parent_record.inherit_mode,
                next_run_at=None,
                last_run_at=None,
                last_success_at=None,
                last_error=None,
                max_retry_attempts=parent_record.max_retry_attempts,
                retry_delay_seconds=parent_record.retry_delay_seconds,
                retry_attempt_count=0,
            )
            if child_record.trigger_kind in {"interval", "cron"}:
                try:
                    child_record.next_run_at = self._next_timed_run_at(child_record, base_ts=now)
                except ValueError:
                    logger.debug(
                        "Skipping inherited schedule with invalid timed config parent=%s child=%s",
                        parent_record.schedule_id,
                        child_route,
                        exc_info=True,
                    )
                    continue
            self._ensure_topic_schedule_owner(child_record, inherited_from=parent_record)
            self._register_topic_schedule(child_record)

    def _schedule_summary_payload(self, record: _TopicScheduleRecord) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "id": record.schedule_id,
            "description": record.description,
            "schedule_mode": record.schedule_mode,
            "trigger_kind": record.trigger_kind,
            "interval_seconds": record.interval_seconds,
            "cron": record.cron_expr,
            "trigger": self._schedule_trigger_label(record),
            "reset_session": record.reset_session,
            "enabled": record.enabled,
            "run_count": record.run_count,
            "max_runs": record.max_runs,
            "from": self._schedule_iso_timestamp(record.from_ts),
            "until": self._schedule_iso_timestamp(record.until_ts),
            "next_run_at": self._schedule_iso_timestamp(record.next_run_at),
            "inherit": record.inherit_mode,
        }
        if record.prompt_file:
            payload["prompt_file"] = record.prompt_file
        if record.last_error:
            payload["last_error"] = record.last_error
        return payload

    def _schedule_owner_contexts(self, state: TelegramSessionState):
        context = self._current_tree_context(state)
        if context is None:
            team = agent = f"route-{state.route.chat_id}-{state.route.thread_id}"
            lineage = ()
        else:
            team, agent, lineage = context
        names = [agent] + [agent_name_for_lineage(lineage[:n], team_key=team)
                           for n in range(len(lineage) - 1, 0, -1)]
        contexts = []
        for name in dict.fromkeys(names):
            current = state if name == agent else self._resolve_existing_tree_state(
                team_name=team, agent_name=name)
            record = self._resolve_team_worker_record(team_name=team, agent_name=name)
            sid = current.session_id if current is not None else (record.child_session_id if record else None)
            texts = []
            if current is not None and current.inflight_user_text:
                texts.append(current.inflight_user_text)
            if record is not None:
                texts.extend(text for text in (record.prompt, record.prompt_file_content) if text)
            contexts.append({"agent": name, "session_id": sid, "texts": texts,
                             "jsonl": find_session_jsonl(session_id=sid, cwd=self._config.vault_path) if sid else None})
        return team, agent, contexts

    async def _cron_create(
        self,
        *,
        route: TelegramRoute,
        args: dict[str, Any],
    ) -> dict[str, Any]:
        state = self._get_state(route, create=False)
        if state is None:
            return self._cron_error_result("CronCreate is only available inside an active Telegram topic")

        prompt = str(args.get("prompt") or "").strip()
        prompt_file = str(args.get("prompt_file") or "").strip() or None
        if not prompt and not prompt_file:
            return self._cron_error_result("CronCreate failed: prompt is required unless prompt_file is given")
        if prompt_file:
            try:
                self._read_schedule_prompt_file(prompt_file)
            except OSError as exc:
                return self._cron_error_result(f"CronCreate failed: cannot read prompt_file: {exc}")
        schedule_mode = str(args.get("schedule_mode") or "").strip().lower()
        cron_expr = str(args.get("cron") or "").strip()
        if not schedule_mode:
            if args.get("interval_seconds") is not None:
                schedule_mode = "interval"
            elif cron_expr:
                schedule_mode = "cron"
        if schedule_mode not in {"interval", "cron"}:
            return self._cron_error_result(
                "CronCreate failed: schedule_mode must be interval or cron"
            )
        if schedule_mode == "cron" and not cron_expr:
            return self._cron_error_result(
                "CronCreate failed: cron is required for schedule_mode=cron"
            )

        interval_override = args.get("interval_seconds")
        interval_seconds: int | None
        trigger_kind: str
        if schedule_mode == "interval":
            if interval_override is None:
                return self._cron_error_result(
                    "CronCreate failed: interval_seconds is required for schedule_mode=interval"
                )
            try:
                parsed_override = int(interval_override)
            except (TypeError, ValueError):
                return self._cron_error_result("CronCreate failed: interval_seconds must be an integer")
            if parsed_override < 0:
                return self._cron_error_result("CronCreate failed: interval_seconds must be non-negative")
            if parsed_override == 0:
                trigger_kind = "on_topic_stop"
                interval_seconds = None
            else:
                trigger_kind = "interval"
                interval_seconds = parsed_override
        else:
            if croniter is None:
                return self._cron_error_result(
                    "CronCreate failed: cron mode unavailable because croniter is not installed"
                )
            trigger_kind = "cron"
            interval_seconds = None

        max_runs = args.get("max_runs")
        if max_runs is not None:
            try:
                max_runs = int(max_runs)
            except (TypeError, ValueError):
                return self._cron_error_result("CronCreate failed: max_runs must be an integer")
            if max_runs <= 0:
                return self._cron_error_result("CronCreate failed: max_runs must be positive")
        else:
            max_runs = 1

        reset_session = args.get("reset_session")
        if reset_session is None:
            run_mode = str(args.get("run_mode") or "").strip().lower()
            if run_mode and run_mode not in {"continue", "reset_session"}:
                return self._cron_error_result(
                    "CronCreate failed: run_mode must be continue or reset_session"
                )
            reset_session = run_mode == "reset_session"
        elif not isinstance(reset_session, bool):
            return self._cron_error_result("CronCreate failed: reset_session must be boolean")

        from_raw = str(args.get("from") or "").strip() or None
        until_raw = str(args.get("until") or "").strip() or None
        try:
            from_ts = self._parse_rfc3339_timestamp(from_raw)
            until_ts = self._parse_rfc3339_timestamp(until_raw)
        except ValueError:
            return self._cron_error_result(
                "CronCreate failed: from/until must be RFC3339 timestamp"
            )
        if from_ts is not None and until_ts is not None and from_ts > until_ts:
            return self._cron_error_result(
                "CronCreate failed: from must be <= until"
            )

        inherit_mode = str(args.get("inherit") or "none").strip().lower() or "none"
        if inherit_mode not in {"none", "fork", "all"}:
            return self._cron_error_result(
                "CronCreate failed: inherit must be none, fork, or all"
            )

        now = time.time()
        schedule_id = uuid.uuid4().hex[:8]
        record = _TopicScheduleRecord(
            schedule_id=schedule_id,
            route=route,
            description=str(args.get("description") or "").strip() or None,
            schedule_mode=schedule_mode,
            cron_expr=cron_expr,
            trigger_kind=trigger_kind,
            interval_seconds=interval_seconds,
            prompt=prompt,
            prompt_file=prompt_file,
            reset_session=bool(reset_session),
            recurring=max_runs != 1,
            enabled=True,
            run_count=0,
            max_runs=max_runs,
            from_ts=from_ts,
            until_ts=until_ts,
            inherit_mode=inherit_mode,
            next_run_at=None,
            max_retry_attempts=self._schedule_retry_max_attempts,
            retry_delay_seconds=self._schedule_retry_delay_seconds,
            retry_attempt_count=0,
        )
        if record.trigger_kind in {"interval", "cron"}:
            try:
                record.next_run_at = self._next_timed_run_at(record, base_ts=now)
            except ValueError as exc:
                return self._cron_error_result(f"CronCreate failed: invalid cron expression: {exc}")
        owner_assignment = await asyncio.to_thread(self._ensure_topic_schedule_owner, record)
        self._register_topic_schedule(record)

        bot = self._bot_for_state(state)
        if bot is not None:
            try:
                await self._send_system_message(
                    route=route,
                    bot=bot,
                    text=(
                        "schedule created: "
                        f"{self._schedule_display_name(record)} "
                        f"({self._schedule_trigger_label(record)})"
                    ),
                    disable_notification=True,
                )
            except Exception:
                logger.debug("Failed sending schedule create marker route=%s", route, exc_info=True)

        warnings = _schedule_scope.ScheduleOwnership.load(self._config.vault_path).creation_warnings(
            schedule_id=record.schedule_id, description=record.description)
        for warning in warnings:
            logger.warning("[schedule_ownership] %s", warning)
        payload = {
            "schedule": self._schedule_summary_payload(record),
            "warnings": warnings,
            "owner_assignment": owner_assignment,
        }
        return self._cron_ok_result(payload)

    async def _cron_list(self, *, route: TelegramRoute) -> dict[str, Any]:
        schedules = [
            self._topic_schedules_by_id[schedule_id]
            for schedule_id in sorted(self._schedule_ids_by_route.get(route, set()))
            if schedule_id in self._topic_schedules_by_id
        ]
        payload = {"schedules": [self._schedule_summary_payload(record) for record in schedules]}
        return self._cron_ok_result(payload)

    async def _cron_delete(
        self,
        *,
        route: TelegramRoute,
        args: dict[str, Any],
    ) -> dict[str, Any]:
        schedule_id = str(args.get("id") or "").strip()
        if not schedule_id:
            return self._cron_error_result("CronDelete failed: id is required")
        record = self._topic_schedules_by_id.get(schedule_id)
        if record is None or record.route != route:
            return self._cron_ok_result({"deleted": False, "id": schedule_id})
        self._delete_topic_schedule(schedule_id)
        state = self._get_state(route, create=False)
        bot = self._bot_for_state(state) if state is not None else self._primary_bot
        if bot is not None:
            try:
                await self._send_system_message(
                    route=route,
                    bot=bot,
                    text=f"schedule deleted: {schedule_id}",
                    disable_notification=True,
                )
            except Exception:
                logger.debug("Failed sending schedule delete marker route=%s", route, exc_info=True)
        return self._cron_ok_result({"deleted": True, "id": schedule_id})

    def _schedule_is_exhausted(self, record: _TopicScheduleRecord, now: float) -> bool:
        if record.max_runs is not None and record.run_count >= record.max_runs:
            return True
        if record.until_ts is not None and now >= record.until_ts:
            return True
        return False

    def _schedule_window_not_started(self, record: _TopicScheduleRecord, now: float) -> bool:
        return record.from_ts is not None and now < record.from_ts

    def _next_timed_run_at(self, record: _TopicScheduleRecord, *, base_ts: float) -> float | None:
        if record.trigger_kind == "interval":
            if record.interval_seconds is None:
                return None
            anchor = max(base_ts, record.from_ts or base_ts)
            return anchor + record.interval_seconds
        if record.trigger_kind == "cron":
            cron_expr = (record.cron_expr or "").strip()
            if not cron_expr:
                raise ValueError("missing cron expression")
            return self._next_cron_fire_ts(
                cron_expr=cron_expr,
                base_ts=base_ts,
                not_before_ts=record.from_ts,
            )
        return None

    def _reanchor_interval_schedules_for_route(
        self,
        *,
        route: TelegramRoute,
        base_ts: float | None = None,
    ) -> None:
        now = base_ts if base_ts is not None else time.time()
        schedule_ids = sorted(self._schedule_ids_by_route.get(route, set()))
        for schedule_id in schedule_ids:
            record = self._topic_schedules_by_id.get(schedule_id)
            if record is None or not record.enabled:
                continue
            if record.trigger_kind != "interval" or record.interval_seconds is None:
                continue
            if record.last_error and record.last_error.startswith((_SCHEDULE_IN_PROGRESS_PREFIX,
                                                                    _SCHEDULE_INTERRUPTED_PREFIX)):
                continue  # preserve this occurrence through a crash resume
            if (
                record.reset_session
                and record.max_runs == 1
                and record.next_run_at is not None
                and record.next_run_at <= now
            ):
                # vault-efwln: a one-shot reset that is already due keeps its time;
                # moving it behind every turn end let other schedules sort ahead of
                # it. One not yet due stays inactivity-based.
                continue
            if self._schedule_is_exhausted(record, now):
                record.enabled = False
                record.next_run_at = None
                self._register_topic_schedule(record)
                continue
            if self._schedule_window_not_started(record, now):
                continue
            try:
                record.next_run_at = self._next_timed_run_at(record, base_ts=now)
            except ValueError as exc:
                record.enabled = False
                record.last_error = f"schedule config error: {exc}"
                record.next_run_at = None
            hold_until = self._route_credit_limit_until.get(route)
            if (
                hold_until is not None
                and record.next_run_at is not None
                and record.next_run_at < hold_until
            ):
                record.next_run_at = hold_until
            self._register_topic_schedule(record)

    def _note_route_credit_limit(
        self,
        *,
        route: TelegramRoute,
        failed: bool,
        error_text: str | None,
        assistant_text: str | None = None,
        now: float | None = None,
    ) -> float | None:
        """Record (or clear) the route's credit-limit hold from one finished turn (vault-ns5)."""
        limit_text = _credit_limit.turn_limit_text(
            failed=failed, error_text=error_text, assistant_text=assistant_text
        )
        if limit_text is None:
            if not failed:
                self._route_credit_limit_until.pop(route, None)
            return None
        ts = now if now is not None else time.time()
        limit = _credit_limit.parse_credit_limit(limit_text, ts)
        if limit is None:
            return None
        hold_until = _credit_limit.rearm_at(limit, now=ts, consecutive_limit_fires=1)
        previous = self._route_credit_limit_until.get(route)
        if previous is None or previous < hold_until:
            self._route_credit_limit_until[route] = hold_until
        logger.info(
            "[credit_limit_hold] route=%s hold_until=%s reset_parsed=%s error=%.120s",
            route,
            self._schedule_iso_timestamp(self._route_credit_limit_until[route]),
            limit.reset_at is not None,
            limit.text,
        )
        return self._route_credit_limit_until[route]

    async def _defer_schedule_for_credit_limit(
        self,
        *,
        record: _TopicScheduleRecord,
        limit: _credit_limit.CreditLimit,
        now_after: float,
        bot: Any,
    ) -> None:
        """A fire that hit a credit limit: do not count it; re-arm it after the reset."""
        streak = self._schedule_limit_streak.get(record.schedule_id, 0) + 1
        self._schedule_limit_streak[record.schedule_id] = streak
        rearm = _credit_limit.rearm_at(limit, now=now_after, consecutive_limit_fires=streak)
        route_hold = self._route_credit_limit_until.get(record.route)
        if route_hold is None or route_hold < rearm:
            self._route_credit_limit_until[record.route] = rearm
        else:
            rearm = route_hold
        record.generation = self._schedule_message_id(record)
        record.retry_attempt_count = 0
        record.last_error = (
            f"credit limit; fire not counted; retry at {self._schedule_iso_timestamp(rearm)}: "
            f"{limit.text}"
        )
        if not self._owns_topic_schedule_record(record):
            return
        past_window = record.until_ts is not None and rearm > float(record.until_ts)
        if self._schedule_is_exhausted(record, now_after) or past_window:
            record.enabled = False
            record.next_run_at = None
        elif record.trigger_kind in {"interval", "cron"}:
            record.next_run_at = rearm
        self._register_topic_schedule(record)
        logger.info(
            "[schedule_limit_deferred] schedule_id=%s route=%s streak=%d next_run_at=%s run_count=%d",
            record.schedule_id,
            record.route,
            streak,
            self._schedule_iso_timestamp(record.next_run_at),
            record.run_count,
        )
        if record.enabled and record.next_run_at is not None:
            when = self._format_schedule_timestamp(ts=record.next_run_at, record=record, now_ts=now_after)
            text = (
                f"schedule deferred: {self._schedule_display_name(record)}: credit limit; "
                f"this fire was not counted; next try {when}"
            )
        else:
            text = (
                f"schedule ended: {self._schedule_display_name(record)}: credit limit "
                "and the schedule window has closed"
            )
        try:
            await self._send_system_message(
                route=record.route,
                bot=bot,
                text=text,
                disable_notification=True,
            )
        except Exception:
            logger.debug(
                "Failed sending schedule deferred marker route=%s schedule_id=%s",
                record.route,
                record.schedule_id,
                exc_info=True,
            )

    def _defer_schedule_for_spark(self, record: _TopicScheduleRecord, now: float) -> None:
        from obs_agent.spark_night import is_reservation_error

        if record.last_error and (
            record.last_error.startswith(_SCHEDULE_IN_PROGRESS_PREFIX)
            or is_reservation_error(record.last_error)
        ):
            record.last_error = None
        if record.trigger_kind in {"interval", "cron"} and self._owns_topic_schedule_record(record):
            retry_at = now + 300
            record.next_run_at = min(retry_at, record.until_ts) if record.until_ts is not None else retry_at
            self._register_topic_schedule(record)
        logger.info(
            "[schedule_spark_hold] schedule_id=%s route=%s next_run_at=%s",
            record.schedule_id, record.route, self._schedule_iso_timestamp(record.next_run_at),
        )

    @staticmethod
    def _schedule_message_id(record: _TopicScheduleRecord) -> str:
        # Inactivity, restart and clock changes can all move the due time of
        # the same occurrence. Only a genuine retry or new run gets a new id.
        return core_door.message_id('timer', record.route.chat_id, record.route.thread_id,
                                    record.schedule_id, record.generation, record.run_count, record.retry_attempt_count)

    def _advance_schedule(self, record, now_after, success):
        if success:
            record.run_count += 1
            record.retry_attempt_count = 0
            record.last_error = None
            record.last_success_at = now_after
            self._schedule_limit_streak.pop(record.schedule_id, None)
        if not self._owns_topic_schedule_record(record):
            return
        if self._schedule_is_exhausted(record, now_after):
            record.enabled = False
        if record.trigger_kind in {'interval', 'cron'}:
            try:
                record.next_run_at = self._next_timed_run_at(record, base_ts=now_after) if record.enabled else None
            except ValueError as exc:
                record.enabled = False
                record.last_error = f'schedule config error: {exc}'
                record.next_run_at = None
        self._register_topic_schedule(record)

    async def _execute_topic_schedule(
        self,
        *,
        record: _TopicScheduleRecord,
        trigger_kind: str,
    ) -> bool:
        if not record.enabled:
            return False
        now = time.time()
        if self._schedule_is_exhausted(record, now):
            self._schedule_spark_holds_notified.discard(record.schedule_id)
            record.enabled = False
            record.next_run_at = None
            self._register_topic_schedule(record)
            return False
        if self._schedule_window_not_started(record, now):
            if record.trigger_kind in {"interval", "cron"}:
                try:
                    record.next_run_at = self._next_timed_run_at(record, base_ts=now)
                except ValueError as exc:
                    record.enabled = False
                    record.last_error = f"schedule config error: {exc}"
                    record.next_run_at = None
                self._register_topic_schedule(record)
            return False
        hold_until = self._route_credit_limit_until.get(record.route)
        if hold_until is not None and now < hold_until:
            # vault-ns5: the route is inside a known credit-limit outage. Do not run (the
            # prompt would only append a limit error to the session and poison its tail,
            # forking a fresh session at the next wake) and do not count; fire after reset.
            if record.trigger_kind in {"interval", "cron"} and (
                record.next_run_at is None or record.next_run_at < hold_until
            ):
                record.next_run_at = hold_until
                self._register_topic_schedule(record)
            logger.info(
                "[schedule_limit_hold] schedule_id=%s route=%s hold_until=%s",
                record.schedule_id,
                record.route,
                self._schedule_iso_timestamp(hold_until),
            )
            return False

        state = self._get_state(record.route, create=False)
        if state is None:
            if is_reply_wake_schedule(record):
                record.enabled = False
                record.next_run_at = None
                self._register_topic_schedule(record)
            return False
        from obs_agent.spark import is_spark_model
        from obs_agent.spark_night import phase as spark_night_phase

        if (
            is_spark_model(resolve_model(self._state_model_name(state)))
            and self._spark_night_role(state) is None
            and spark_night_phase() != "off"
        ):
            self._defer_schedule_for_spark(record, now)
            bot = self._bot_for_state(state)
            if bot is not None and record.schedule_id not in self._schedule_spark_holds_notified:
                action = (
                    "deferred; will recheck within five minutes"
                    if record.trigger_kind in {"interval", "cron"} else "this stop-triggered fire was skipped"
                )
                try:
                    await self._send_system_message(
                        route=record.route, bot=bot,
                        text=f"schedule {action}: {self._schedule_display_name(record)}: Spark reservation",
                        disable_notification=True,
                    )
                    self._schedule_spark_holds_notified.add(record.schedule_id)
                except Exception:
                    logger.debug("Failed sending schedule hold status", exc_info=True)
            return False
        self._schedule_spark_holds_notified.discard(record.schedule_id)
        bot = self._bot_for_state(state)
        if bot is None:
            if is_reply_wake_schedule(record):
                record.enabled = False
                record.next_run_at = None
                self._register_topic_schedule(record)
            return False
        lock = self._get_route_lock(record.route)
        if lock.locked() or state.busy:
            if is_reply_wake_schedule(record):
                try:
                    record.next_run_at = self._next_timed_run_at(record, base_ts=now)
                except ValueError as exc:
                    record.enabled = False
                    record.last_error = f"schedule config error: {exc}"
                    record.next_run_at = None
                self._register_topic_schedule(record)
            return False

        now_after = now
        run_succeeded = False
        run_failed = False
        failure_text: str | None = None
        outcome: _RunOutcome | None = None

        async def _emit_post_schedule_summary() -> None:
            try:
                summary_text = self._build_completion_summary(
                    state,
                    triggered_schedule_id=record.schedule_id,
                )
                await self._send_system_message(
                    route=record.route,
                    bot=bot,
                    text=summary_text,
                    disable_notification=outcome is None or not outcome.completion_notifies,
                )
            except Exception:
                logger.debug(
                    "Failed sending post-schedule summary route=%s schedule_id=%s",
                    record.route,
                    record.schedule_id,
                    exc_info=True,
                )

        self._schedule_running_by_route.add(record.route)
        self._active_schedule_execution_by_route[record.route] = record.schedule_id
        try:
            async with lock:
                if state.busy:
                    return False
                mid = self._schedule_message_id(record)
                if self._update_table and _updates.delivering():
                    receipt = (await asyncio.to_thread(core_runner.door().receipts, [mid])).get(mid)
                    if receipt in ('open', 'waiting'):
                        return False  # The door, not a second fire, will finish this attempt.
                    if receipt in ('answered', 'nothing', 'stopped', 'dropped'):
                        self._advance_schedule(record, time.time(), True)
                        return True
                # vault-wlh: read the prompt file BEFORE any session reset, so an
                # unreadable file fails this fire without discarding the session.
                composed_schedule_prompt = self._compose_schedule_prompt(record)
                if self._update_table and _updates.delivering():
                    self._update_table.reserve(record.route.chat_id, record.route.thread_id, mid)
                if record.reset_session:
                    # vault-b22t / obs-16: a reset ends the session, never the
                    # input queued for it; it becomes the fresh session's first
                    # input. Its reply targets belong to the old session.
                    carried = [
                        _dc_replace(item, reply_to_message_id=None)
                        for item in [*state.pending_messages, *_drain_queue(state.hook_state.message_queue)]
                    ]
                    await self._reset_route_state(state)
                    state.pending_messages = carried
                    if carried:
                        logger.info("[route_reset] carried %d queued item(s) into the fresh session route=%s",
                                    len(carried), state.route)
                    state.last_bot = bot
                try:
                    await self._send_system_message(
                        route=record.route,
                        bot=bot,
                        text=self._schedule_trigger_line(record, now_ts=time.time()),
                        disable_notification=True, key=f'trigger:{mid}',
                    )
                except Exception:
                    logger.debug(
                        "Failed sending schedule trigger marker route=%s schedule_id=%s",
                        record.route,
                        record.schedule_id,
                        exc_info=True,
                    )
                scheduled_prompt = (
                    "(System: scheduled execution.)\n\n"
                    f"{composed_schedule_prompt}"
                )
                record.last_run_at = time.time()
                # ops-29: persist the start, so a fire cut off by a restart is visible
                # (the scheduler re-fires it because next_run_at only advances on completion).
                record.last_error = (
                    f"{_SCHEDULE_IN_PROGRESS_PREFIX}"
                    f"{self._schedule_iso_timestamp(record.last_run_at)}"
                )
                if self._owns_topic_schedule_record(record):
                    self._persist_topic_schedule(record)
                self._schedule_stop_suppress_until[record.route] = (
                    time.time() + _SCHEDULE_STOP_SUPPRESS_SECONDS
                )
                self._clear_stop_latch(state, "schedule")
                state.hook_state.schedule_run_active = True
                state.hook_state.triggered_schedule_id = record.schedule_id
                state.hook_state.active_schedule = self._schedule_summary_payload(record)
                _event_tap.emit_route("schedule_fired", self, record.route, state=state, schedule_id=record.schedule_id, trigger_kind=trigger_kind)
                try:
                    outcome = await self._run_and_send(
                        state=state,
                        user_text=scheduled_prompt,
                        bot=bot,
                        trigger_message=None,
                        triggered_schedule_id=record.schedule_id,
                        source_id=mid,
                        suppress_completion_summary=True,
                    )
                    now_after = time.time()
                    silent_limit = (
                        None
                        if outcome.failed
                        else _credit_limit.turn_limit_text(
                            failed=False,
                            error_text=None,
                            assistant_text=outcome.assistant_text,
                        )
                    )
                    if outcome.failed:
                        run_failed = True
                        failure_text = outcome.error or "scheduled run failed"
                    elif silent_limit is not None:
                        # vault-ns5: the reply is only the provider's limit line; it ran nothing.
                        run_failed = True
                        failure_text = silent_limit
                    else:
                        run_succeeded = True
                finally:
                    state.hook_state.schedule_run_active = False
                    state.hook_state.triggered_schedule_id = None
                    state.hook_state.active_schedule = None
        except asyncio.CancelledError:
            if record.last_error and record.last_error.startswith(_SCHEDULE_IN_PROGRESS_PREFIX):
                started = record.last_error[len(_SCHEDULE_IN_PROGRESS_PREFIX):]
                record.last_error = (
                    f"{_SCHEDULE_INTERRUPTED_PREFIX}{started} was cancelled before it "
                    "finished; the fire is retried"
                )
                if self._owns_topic_schedule_record(record):
                    try:
                        self._persist_topic_schedule(record)
                    except Exception:
                        logger.debug("Failed persisting interrupted schedule", exc_info=True)
            raise
        except Exception as exc:
            now_after = time.time()
            run_failed = True
            failure_text = f"{type(exc).__name__}: {exc}"
            logger.debug(
                "Scheduled run failed schedule_id=%s route=%s",
                record.schedule_id,
                record.route,
                exc_info=True,
            )
        finally:
            self._schedule_running_by_route.discard(record.route)
            self._active_schedule_execution_by_route.pop(record.route, None)

        from obs_agent.spark_night import is_reservation_error

        if (
            run_failed
            and is_spark_model(resolve_model(self._state_model_name(state)))
            and self._spark_night_role(state) is None
            and (outcome is None or not outcome.human_input_delivered)
            and is_reservation_error(failure_text)
        ):
            # This fire has started and may have made external changes. Count it
            # as skipped rather than replaying it after the reservation.
            record.run_count += 1
            record.retry_attempt_count = 0
            record.last_error = None
            if self._owns_topic_schedule_record(record):
                if self._schedule_is_exhausted(record, now_after):
                    record.enabled = False
                    record.next_run_at = None
                elif record.trigger_kind in {"interval", "cron"}:
                    try:
                        record.next_run_at = self._next_timed_run_at(record, base_ts=now_after)
                    except ValueError as exc:
                        record.enabled = False
                        record.last_error = f"schedule config error: {exc}"
                        record.next_run_at = None
                self._register_topic_schedule(record)
            try:
                await self._send_system_message(
                    route=record.route, bot=bot,
                    text=f"schedule skipped: {self._schedule_display_name(record)}: "
                    "Spark reservation interrupted an already-started fire; it will not be replayed",
                    disable_notification=True,
                )
            except Exception:
                logger.debug("Failed sending schedule skip status", exc_info=True)
            return False
        limit = (
            _credit_limit.parse_credit_limit(failure_text, now_after) if run_failed else None
        )
        if limit is not None:
            await self._defer_schedule_for_credit_limit(
                record=record,
                limit=limit,
                now_after=now_after,
                bot=bot,
            )
            await _emit_post_schedule_summary()
            return False
        elif run_failed:
            record.last_error = failure_text or "scheduled run failed"
            if (
                record.max_retry_attempts > 0
                and record.retry_attempt_count < record.max_retry_attempts
            ):
                record.retry_attempt_count += 1
                if record.trigger_kind in {"interval", "cron"}:
                    retry_delay = max(int(record.retry_delay_seconds), 1)
                    record.next_run_at = now_after + retry_delay
                if self._owns_topic_schedule_record(record):
                    self._register_topic_schedule(record)
                await _emit_post_schedule_summary()
                return False
            record.retry_attempt_count = 0
            record.run_count += 1
            try:
                await self._send_system_message(
                    route=record.route,
                    bot=bot,
                    text=(
                        "schedule failed: "
                        f"{self._schedule_display_name(record)}: "
                        f"{record.last_error}"
                    ),
                    disable_notification=False,
                )
            except Exception:
                logger.debug(
                    "Failed sending schedule failure marker route=%s schedule_id=%s",
                    record.route,
                    record.schedule_id,
                    exc_info=True,
                )

        self._advance_schedule(record, now_after, run_succeeded)
        await _emit_post_schedule_summary()
        return run_succeeded

    def _cleanup_finished_schedule_tasks(self) -> None:
        for schedule_id, task in list(self._schedule_execution_tasks.items()):
            if task.done():
                self._schedule_execution_tasks.pop(schedule_id, None)

    def _start_topic_schedule_task(self, record: _TopicScheduleRecord) -> bool:
        self._cleanup_finished_schedule_tasks()
        task = self._schedule_execution_tasks.get(record.schedule_id)
        if task is not None and not task.done():
            return False
        task = asyncio.create_task(
            self._execute_topic_schedule(record=record, trigger_kind=record.trigger_kind)
        )
        self._schedule_execution_tasks[record.schedule_id] = task

        def _discard(done_task: asyncio.Task) -> None:
            if self._schedule_execution_tasks.get(record.schedule_id) is done_task:
                self._schedule_execution_tasks.pop(record.schedule_id, None)
            try:
                done_task.result()
            except asyncio.CancelledError:
                pass
            except Exception:
                logger.debug(
                    "Scheduled task crashed outside execution handler schedule_id=%s route=%s",
                    record.schedule_id,
                    record.route,
                    exc_info=True,
                )

        task.add_done_callback(_discard)
        return True

    async def _run_due_interval_schedules(self) -> None:
        now = time.time()
        due_records = [
            record
            for record in self._topic_schedules_by_id.values()
            if record.enabled
            and record.trigger_kind in {"interval", "cron"}
            and record.next_run_at is not None
            and record.next_run_at <= now
        ]
        # vault-efwln: a due context reset (reset_session) starts before the
        # route's other due schedules, so overdue one-shots no longer take its
        # turn on the oversized context it exists to drop.
        due_records.sort(
            key=lambda record: (0 if record.reset_session else 1, float(record.next_run_at or now))
        )
        for record in due_records:
            self._start_topic_schedule_task(record)

    async def _process_stop_schedule_events(self) -> None:
        events: list[tuple[TelegramRoute, dict[str, Any]]] = []
        while not self._schedule_stop_events.empty():
            try:
                events.append(self._schedule_stop_events.get_nowait())
            except asyncio.QueueEmpty:
                break

        now = time.time()
        expired_routes = [
            route
            for route, until in self._schedule_stop_suppress_until.items()
            if now >= until
        ]
        for route in expired_routes:
            self._schedule_stop_suppress_until.pop(route, None)

        deferred_by_route: dict[TelegramRoute, dict[str, Any]] = {}

        def _defer_stop_event(route: TelegramRoute, payload: dict[str, Any]) -> None:
            raw_count = payload.get("_defer_count")
            if isinstance(raw_count, (int, float)):
                defer_count = int(raw_count)
            else:
                defer_count = 0
            if defer_count >= _SCHEDULE_STOP_MAX_DEFERS:
                logger.debug(
                    "Dropping deferred stop event after max defers route=%s payload=%s",
                    route,
                    payload,
                )
                return
            deferred_payload = dict(payload)
            # Replayed events should run after the active turn drains.
            deferred_payload["execution_active"] = False
            deferred_payload["schedule_run_active"] = False
            deferred_payload["_defer_count"] = defer_count + 1
            deferred_by_route[route] = deferred_payload

        for route, payload in events:
            if bool(payload.get("schedule_run_active")):
                continue
            if bool(payload.get("execution_active")):
                _defer_stop_event(route, payload)
                continue
            suppress_until = self._schedule_stop_suppress_until.get(route, 0.0)
            if now < suppress_until:
                continue
            state = self._get_state(route, create=False)
            if state is None:
                continue
            lock = self._get_route_lock(route)
            if state.busy or lock.locked() or route in self._schedule_running_by_route:
                _defer_stop_event(route, payload)
                continue
            session_id = payload.get("session_id")
            if (
                isinstance(session_id, str)
                and session_id
                and session_id in self._route_by_session_id
                and self._route_by_session_id.get(session_id) != route
            ):
                continue
            records = [
                self._topic_schedules_by_id[schedule_id]
                for schedule_id in sorted(self._schedule_ids_by_route.get(route, set()))
                if schedule_id in self._topic_schedules_by_id
            ]
            for record in records:
                if not record.enabled:
                    continue
                if self._schedule_is_exhausted(record, now):
                    record.enabled = False
                    record.next_run_at = None
                    self._register_topic_schedule(record)
                    continue
                if record.trigger_kind == "interval" and record.interval_seconds is not None:
                    if self._schedule_window_not_started(record, now):
                        continue
                    try:
                        record.next_run_at = self._next_timed_run_at(record, base_ts=now)
                    except ValueError as exc:
                        record.enabled = False
                        record.last_error = f"schedule config error: {exc}"
                        record.next_run_at = None
                    self._register_topic_schedule(record)
                    continue
                if record.trigger_kind != "on_topic_stop":
                    continue
                if self._schedule_window_not_started(record, now):
                    continue
                ran = await self._execute_topic_schedule(record=record, trigger_kind="on_topic_stop")
                if not ran and (state.busy or lock.locked() or route in self._schedule_running_by_route):
                    _defer_stop_event(route, payload)
                    break

        for route, payload in deferred_by_route.items():
            self._schedule_stop_events.put_nowait((route, payload))

    def _build_fork_task_topic_name(
        self,
        *,
        state: TelegramSessionState,
        alias: str | None,
    ) -> str:
        normalized_alias = normalize_lineage_name(alias)
        if normalized_alias:
            return self._child_topic_title_from_alias(state, normalized_alias)
        return self._next_auto_child_title(state)

    def _build_team_worker_env(
        self,
        *,
        team_name: str | None,
        agent_name: str | None = None,
    ) -> dict[str, str]:
        """Build team identity env, not route-dependent tool configuration.

        CACHE-PREFIX WARNING: forked JSONL replays the parent's messages. Tool schemas precede those
        messages in the cache prefix, so child-only defaults would invalidate
        the entire shared prefix. Global CLI defaults belong in SessionManager.
        """
        normalized_team = (team_name or "").strip()
        if not normalized_team:
            return {}
        env = {
            "CLAUDE_CODE_ENABLE_TASKS": "1",
            "CLAUDE_CODE_EXPERIMENTAL_AGENT_TEAMS": "1",
            "CLAUDE_CODE_TASK_LIST_ID": normalized_team,
            "CLAUDE_CODE_TEAM_NAME": normalized_team,
        }
        normalized_agent = (agent_name or "").strip()
        if normalized_agent:
            env["CLAUDE_CODE_AGENT_NAME"] = normalized_agent
        return env

    @staticmethod
    def _with_explicit_env(
        state: TelegramSessionState,
        team_env: dict[str, str],
    ) -> dict[str, str]:
        """Overlay the session's persisted explicit launch env on a rebuilt team env.

        Restore and resume rebuild the team-identity env from scratch; without
        this overlay the AgentTask ``env`` a child was launched with (compaction
        policy, thresholds, backend URL, ...) silently disappears (vault-u3b.20).
        Explicit keys win, matching launch-time precedence.
        """
        explicit = state.session_manager.explicit_env_overrides or {}
        return {**team_env, **explicit}

    def _build_team_projection_obs_metadata(
        self,
        *,
        lineage: tuple[str, ...] | None,
        team_name: str | None,
        agent_name: str | None,
        route: TelegramRoute | None = None,
        parent_agent_name: str | None = None,
        parent_display_name: str | None = None,
    ) -> dict[str, Any] | None:
        normalized_lineage = tuple(
            item
            for item in (normalize_lineage_name(value) for value in (lineage or ()))
            if item
        )
        normalized_team = (team_name or "").strip()
        normalized_agent = (agent_name or "").strip()
        if not normalized_lineage or not normalized_team or not normalized_agent:
            return None
        resolved_parent_display = (parent_display_name or "").strip() or None
        resolved_parent_agent = (parent_agent_name or "").strip() or None
        if len(normalized_lineage) > 1:
            if resolved_parent_display is None:
                resolved_parent_display = normalized_lineage[-2]
            if len(normalized_lineage) == 2:
                resolved_parent_display = format_root_display_name(
                    normalized_team,
                    resolved_parent_display,
                )
            if resolved_parent_agent is None:
                resolved_parent_agent = agent_name_for_lineage(
                    normalized_lineage[:-1],
                    team_key=normalized_team,
                )
        resolved_display_name = normalized_lineage[-1]
        if len(normalized_lineage) == 1:
            resolved_display_name = format_root_display_name(
                normalized_team,
                resolved_display_name,
            )
        payload = {
            "root_team_key": normalized_team,
            "agent_name": normalized_agent,
            "display_name": resolved_display_name,
            "parent_agent_name": resolved_parent_agent,
            "parent_display_name": resolved_parent_display,
            "lineage": list(normalized_lineage),
            "lineage_length": len(normalized_lineage),
            "updated_at": int(time.time() * 1000),
        }
        if route is not None:
            payload["topic_chat_id"] = route.chat_id
            payload["topic_thread_id"] = route.thread_id
        return payload

    def _load_team_projection_metadata(
        self,
        team_name: str,
    ) -> dict[str, dict[str, Any]]:
        config_path = Path.home() / ".claude" / "teams" / team_name / "config.json"
        if not config_path.exists():
            return {}
        try:
            payload = json.loads(config_path.read_text(encoding="utf-8"))
        except Exception:
            logger.debug("Failed to parse team config %s", config_path, exc_info=True)
            return {}
        members = payload.get("members")
        if not isinstance(members, list):
            return {}
        metadata: dict[str, dict[str, Any]] = {}
        for member in members:
            if not isinstance(member, dict):
                continue
            agent_name = str(member.get("name") or "").strip()
            if not agent_name or agent_name == "team-lead":
                continue
            obs = member.get("obs")
            if not isinstance(obs, dict):
                continue
            entry: dict[str, Any] = {"agent_name": agent_name}
            for text_key in (
                "display_name",
                "parent_agent_name",
                "parent_display_name",
                "root_team_key",
            ):
                value = obs.get(text_key)
                if isinstance(value, str) and value.strip():
                    entry[text_key] = value.strip()
            lineage = obs.get("lineage")
            if isinstance(lineage, list):
                normalized_lineage = [
                    str(item).strip()
                    for item in lineage
                    if isinstance(item, str) and str(item).strip()
                ]
                if normalized_lineage:
                    entry["lineage"] = normalized_lineage
                    entry["lineage_length"] = len(normalized_lineage)
            if isinstance(obs.get("lineage_length"), int):
                entry["lineage_length"] = int(obs["lineage_length"])
            for int_key in ("topic_chat_id", "topic_thread_id", "updated_at"):
                value = obs.get(int_key)
                if isinstance(value, int):
                    entry[int_key] = value
            metadata[agent_name] = entry
        return metadata

    def _upsert_team_projection_config(
        self,
        *,
        team_name: str | None,
        agent_name: str | None,
        child_session_id: str | None,
        obs_metadata: dict[str, Any] | None = None,
    ) -> None:
        normalized_team = (team_name or "").strip()
        normalized_agent = (agent_name or "").strip()
        if not normalized_team or not normalized_agent:
            return

        team_dir = Path.home() / ".claude" / "teams" / normalized_team
        config_path = team_dir / "config.json"
        # obs-54: this ran on every stream event of every run (_bind_state_session),
        # re-reading and rewriting team configs of up to 1.5 MB on the event loop.
        # Skip it while the same member data was written within the refresh
        # interval; only the joinedAt/updated_at stamps would differ. OBS's other
        # upserts read-modify-write and keep every member, so the config only
        # grows; a smaller file than this process last wrote means a member was
        # removed outside OBS, and the entry is written again at once.
        memo_key = (normalized_team, normalized_agent)
        fingerprint = self._team_projection_fingerprint(child_session_id, obs_metadata)
        written = self._team_projection_written.get(memo_key)
        if (
            written is not None
            and written[0] == fingerprint
            and time.monotonic() - written[1] < _TEAM_PROJECTION_REFRESH_SECONDS
            and (team_dir / "inboxes" / f"{normalized_agent}.json").exists()
        ):
            try:
                if config_path.stat().st_size >= written[2]:
                    return
            except OSError:
                pass
        if self._team_projection_batch is not None:
            # ops-1028.3: during restore, collect and write each team once.
            self._team_projection_batch.setdefault(normalized_team, []).append(
                (normalized_agent, child_session_id, obs_metadata)
            )
            return
        # The route and inbox must exist immediately. Only the derived team
        # file is deferred; one writer owns every read/modify/replace cycle.
        self._ensure_team_inbox_file(team_dir, normalized_agent)
        self._team_projection_written.pop(memo_key, None)
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            batch = {normalized_team: [(normalized_agent, child_session_id, obs_metadata)]}
            self._team_projection_written.update(self._flush_team_projection_batch(batch))
            return
        requested = self._projection_ready.get(memo_key)
        if requested and requested[0] == fingerprint:
            return
        ready = requested[1] if requested else loop.create_future()
        self._projection_ready[memo_key] = fingerprint, ready
        self._projection_pending[memo_key] = child_session_id, obs_metadata
        if self._projection_writer is None or self._projection_writer.done():
            self._projection_writer = asyncio.create_task(self._write_team_projections())

    async def _write_team_projections(self) -> None:
        while self._projection_pending:
            entries, self._projection_pending = self._projection_pending, {}
            batch = {}
            for (team, agent), (session, metadata) in entries.items():
                batch.setdefault(team, []).append((agent, session, metadata))
            try:
                written = await asyncio.to_thread(self._flush_team_projection_batch, batch, restoring=False)
            except Exception:
                logger.exception('[projection] writer failed')
                written = {}
            for key in entries:
                if key in self._projection_pending:
                    continue  # An update arrived while the snapshot was writing.
                if key in written:
                    self._team_projection_written[key] = written[key]
                _, ready = self._projection_ready.pop(key)
                ready.set_result(key in written)

    async def _wait_team_projections(self) -> None:
        if self._projection_writer is not None:
            await asyncio.shield(self._projection_writer)

    async def _wait_member_projection(self, key) -> None:
        requested = self._projection_ready.get(key)
        if requested and not await asyncio.shield(requested[1]):
            raise RuntimeError('team membership could not be published')

    @staticmethod
    def _load_team_config_payload(config_path: Path) -> dict[str, Any]:
        if config_path.exists():
            try:
                loaded = json.loads(config_path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    return loaded
            except Exception:
                logger.debug("Failed to parse team config %s; recreating", config_path, exc_info=True)
        return {}

    @staticmethod
    def _team_config_members(payload: dict[str, Any]) -> list[dict[str, Any]]:
        members_raw = payload.get("members")
        return [
            member for member in members_raw
            if isinstance(member, dict)
        ] if isinstance(members_raw, list) else []

    @staticmethod
    def _ensure_team_inbox_file(team_dir: Path, agent: str) -> None:
        inbox_dir = team_dir / "inboxes"
        inbox_dir.mkdir(parents=True, exist_ok=True)
        inbox_path = inbox_dir / f"{agent}.json"
        if not inbox_path.exists():
            try:
                with inbox_path.open('x', encoding='utf-8') as stream:
                    stream.write('[]')
            except FileExistsError:
                pass

    @staticmethod
    def _member_without_stamps(member: dict[str, Any]) -> dict[str, Any]:
        stripped = {key: value for key, value in member.items() if key != "joinedAt"}
        obs = stripped.get("obs")
        if isinstance(obs, dict):
            stripped["obs"] = {key: value for key, value in obs.items() if key != "updated_at"}
        return stripped

    def _apply_team_projection(
        self,
        payload: dict[str, Any],
        members: list[dict[str, Any]],
        index: dict[str, int] | None,
        *,
        team: str,
        agent: str,
        child_session_id: str | None,
        obs_metadata: dict[str, Any] | None,
        now_ms: int,
        keep_unchanged_stamps: bool,
    ) -> None:
        """Upsert the team lead and one worker into a loaded team config.

        ``index`` maps agentId to its position in ``members`` (kept current) so a
        batch of upserts does not rescan the list. With ``keep_unchanged_stamps``
        a member whose fields match apart from joinedAt and obs.updated_at keeps
        its stored entry, so a restore that changes nothing writes nothing.
        """
        if not isinstance(payload.get("name"), str) or not str(payload.get("name")).strip():
            payload["name"] = team
        if not isinstance(payload.get("createdAt"), int):
            payload["createdAt"] = now_ms
        lead_agent_id = str(payload.get("leadAgentId") or f"team-lead@{team}")
        payload["leadAgentId"] = lead_agent_id
        if child_session_id and (not isinstance(payload.get("leadSessionId"), str) or not payload.get("leadSessionId")):
            payload["leadSessionId"] = child_session_id

        def _upsert_member(member: dict[str, Any]) -> None:
            member_id = str(member.get("agentId") or "").strip()
            if not member_id:
                return
            if index is not None:
                position = index.get(member_id)
            else:
                position = next(
                    (
                        idx for idx, existing in enumerate(members)
                        if str(existing.get("agentId") or "").strip() == member_id
                    ),
                    None,
                )
            if position is not None:
                existing = members[position]
                merged = dict(existing)
                merged.update(member)
                if keep_unchanged_stamps and (
                    self._member_without_stamps(merged) == self._member_without_stamps(existing)
                ):
                    return
                members[position] = merged
                return
            members.append(member)
            if index is not None:
                index[member_id] = len(members) - 1

        _upsert_member(
            {
                "agentId": lead_agent_id,
                "name": "team-lead",
                "agentType": "team-lead",
                "model": getattr(self._config, "model", "claude-opus-4-7"),
                "joinedAt": now_ms,
                "tmuxPaneId": "",
                "cwd": str(self._config.vault_path),
                "subscriptions": [],
            }
        )
        _upsert_member(
            {
                "agentId": f"{agent}@{team}",
                "name": agent,
                "agentType": "general-purpose",
                "model": getattr(self._config, "model", "claude-opus-4-7"),
                "joinedAt": now_ms,
                "tmuxPaneId": "in-process",
                "cwd": str(self._config.vault_path),
                "subscriptions": [],
                "backendType": "in-process",
                **({"obs": obs_metadata} if obs_metadata else {}),
            }
        )

    def _flush_team_projection_batch(self, batch: dict[str, list[tuple[str, str | None, dict[str, Any] | None]]],
                                     *, restoring: bool = True) -> dict[tuple[str, str], tuple[str, float, int]]:
        """Run off-loop. Never access routing maps or the SQLite connection here."""
        written = {}
        teams_written = 0
        failures: list[tuple[str, Exception]] = []
        for team, upserts in batch.items():
            try:
                team_dir = Path.home() / ".claude" / "teams" / team
                config_path = team_dir / "config.json"
                team_dir.mkdir(parents=True, exist_ok=True)
                payload = self._load_team_config_payload(config_path)
                original = json.dumps(payload, sort_keys=True) if restoring else None
                members = self._team_config_members(payload)
                index: dict[str, int] = {}
                for position, member in enumerate(members):
                    index.setdefault(str(member.get("agentId") or "").strip(), position)
                now_ms = int(time.time() * 1000)
                for agent, child_session_id, obs_metadata in upserts:
                    self._apply_team_projection(
                        payload,
                        members,
                        index,
                        team=team,
                        agent=agent,
                        child_session_id=child_session_id,
                        obs_metadata=obs_metadata,
                        now_ms=now_ms,
                        keep_unchanged_stamps=restoring,
                    )
                payload["members"] = members
                if not restoring or json.dumps(payload, sort_keys=True) != original or not config_path.exists():
                    serialized = json.dumps(payload, indent=2, ensure_ascii=True)
                    temporary = config_path.with_name(f".config-{uuid.uuid4().hex}.tmp")
                    try:
                        with temporary.open('x', encoding='utf-8') as stream:
                            os.fchmod(stream.fileno(), 0o600)
                            stream.write(serialized)
                        temporary.replace(config_path)
                    finally:
                        temporary.unlink(missing_ok=True)
                    teams_written += 1
                size = config_path.stat().st_size
                stamp = time.monotonic()
                for agent, child_session_id, obs_metadata in upserts:
                    self._ensure_team_inbox_file(team_dir, agent)
                    written[(team, agent)] = (
                        self._team_projection_fingerprint(child_session_id, obs_metadata),
                        stamp,
                        size,
                    )
            except Exception as exc:
                # The old per-handle path let a filesystem error stop startup; keep that,
                # but finish the other teams first so one bad team does not hide the rest.
                logger.error("[projection] team config update failed team=%s", team, exc_info=True)
                failures.append((team, exc))
        if restoring:
            logger.info("[restore] team configs: %d touched, %d rewritten", len(batch), teams_written)
        if failures and restoring:
            raise RuntimeError(
                f"restore: {len(failures)} team config(s) could not be written: "
                + ", ".join(team for team, _ in failures)
            ) from failures[0][1]
        return written

    @staticmethod
    def _team_projection_fingerprint(
        child_session_id: str | None,
        obs_metadata: dict[str, Any] | None,
    ) -> str:
        stable = {key: value for key, value in (obs_metadata or {}).items() if key != "updated_at"}
        return json.dumps([child_session_id, stable], sort_keys=True, default=str)

    def _child_session_path(self, session_id: str) -> str | None:
        path = find_session_jsonl(
            session_id=session_id,
            cwd=self._config.vault_path,
        )
        return str(path) if path is not None else None

    def _persisted_jsonl_uuids(self, path: Path | str) -> list[str]:
        jsonl_path = Path(path).expanduser()
        uuids: list[str] = []
        seen: set[str] = set()
        try:
            with jsonl_path.open("rb") as handle:
                for line in committed_lines(handle):
                    raw = line.strip()
                    if not raw:
                        continue
                    try:
                        entry = json.loads(raw)
                    except json.JSONDecodeError:
                        continue
                    if not isinstance(entry, dict):
                        continue
                    entry_uuid = entry.get("uuid")
                    if isinstance(entry_uuid, str) and entry_uuid and entry_uuid not in seen:
                        seen.add(entry_uuid)
                        uuids.append(entry_uuid)
        except OSError:
            return []
        return uuids

    def _persisted_session_uuids(self, session_id: str) -> list[str]:
        path = find_session_jsonl(
            session_id=session_id,
            cwd=self._config.vault_path,
        )
        if path is None:
            return []
        return self._persisted_jsonl_uuids(path)

    def _resolve_safe_jsonl_target(
        self,
        *,
        session_id: str,
        preferred_uuid: str | None,
        purpose: str,
    ) -> tuple[str | None, JsonlSessionHealth | None]:
        target = resolve_safe_jsonl_target(
            session_id=session_id,
            cwd=self._config.vault_path,
            preferred_uuid=preferred_uuid,
        )
        if target is None:
            persisted = self._persisted_session_uuids(session_id)
            if preferred_uuid and preferred_uuid in persisted:
                return preferred_uuid, None
            if persisted:
                return persisted[-1], None
            return preferred_uuid, None
        if target.changed:
            logger.warning(
                "[jsonl_health] purpose=%s session_id=%s preferred_uuid=%s "
                "resolved_uuid=%s reason=%s first_unsafe=%s first_poison=%s safe_line=%s",
                purpose,
                session_id,
                preferred_uuid,
                target.target_uuid,
                target.reason,
                target.health.first_unsafe_tail_uuid,
                target.health.first_poison_uuid,
                target.health.safe_recovery_line,
            )
        return target.target_uuid, target.health

    # CACHE-PREFIX WARNING: restart/idle recovery must use a complete
    # JSONL-visible prefix; bootstraps, inbox/task notices and resume notes append.
    # A break is silent: no error, the API just re-bills the whole conversation.
    # Live check: scripts/cache_regression.py queued_resume recovery_multi resume_new_proc (docs/cache-proxy-safety.md).
    async def _recover_route_session_if_needed(
        self,
        *,
        state: TelegramSessionState,
        source: str,
    ) -> str | None:
        session_id = state.session_id
        if not session_id:
            return None
        preferred_uuid = self._session_heads.get(session_id)
        target = resolve_safe_jsonl_target(
            session_id=session_id,
            cwd=self._config.vault_path,
            preferred_uuid=preferred_uuid,
        )
        if target is not None and is_stale_session_head(target.health, preferred_uuid):
            # vault-1bc2: a head the pre-fix analyzer pinned before a since-recovered
            # API-error row. Resolve as if no head were known (latest safe boundary)
            # instead of rolling the session back to the pin.
            target = resolve_safe_jsonl_target(
                session_id=session_id,
                cwd=self._config.vault_path,
                preferred_uuid=None,
            )
            logger.warning(
                "[session_head] stale_head route=%s session_id=%s stale_uuid=%s resolved_uuid=%s",
                state.route,
                session_id,
                preferred_uuid,
                target.target_uuid if target is not None else None,
            )
            if target is not None and target.target_uuid and not target.health.needs_recovery:
                self._set_session_head(session_id=session_id, jsonl_uuid=target.target_uuid)
        if target is None or not target.health.needs_recovery or not target.target_uuid:
            return None
        # obs-52: a content refusal is driven by what the context holds, so a
        # recovery re-sends it and is refused again (2026-10-25: nine recoveries
        # of the proc-work trunk in 18 minutes, one per wake, none answered).
        # A refused session that answered nothing of its own was a futile retry
        # of that context; after _CONTENT_REFUSAL_FUTILE_LIMIT of them in a row
        # stop and tell the route. The count so far is recorded for each
        # recovery fork made here, so restarts keep it and later work in the
        # source session cannot change it; every other session (/clear, a
        # reply forking from an earlier message) starts its own count.
        # Nothing is reworded; any answer resets it.
        refusal, futile = futile_refusal_streak(target.health, target.target_uuid)
        if refusal is not None and futile >= _CONTENT_REFUSAL_FUTILE_LIMIT:
            logger.warning(
                "[refusal_loop] route=%s source=%s session_id=%s kind=%s futile=%d "
                "recovery_uuid=%s: not recovering into the same context again",
                state.route, source, session_id, refusal, futile, target.target_uuid,
            )
            raise ContentRefusalLoopError(session_id=session_id, kind=refusal, futile=futile)

        old_model_override = state.session_manager.model_override
        old_effort_override = state.session_manager.effort_override
        old_user_hooks = (
            dict(state.session_manager.user_hooks)
            if state.session_manager.user_hooks is not None
            else None
        )
        old_env = state.session_manager.sdk_env_overrides
        old_explicit_env = state.session_manager.explicit_env_overrides
        old_lineage = self._ensure_state_lineage(state, session_id=session_id)
        old_projection = self._state_inbox_projection(state)

        try:
            recovery_session_id = fork_session_jsonl(
                session_id=session_id,
                target_uuid=target.target_uuid,
                cwd=self._config.vault_path,
                new_session_id=str(uuid.uuid4()),
            )
        except Exception as exc:
            # Dead-topic diagnostics (2026-10-12): a failed recovery fork aborts
            # every run on this route, so record the full recovery context.
            logger.error(
                "[jsonl_recovery_failed] route=%s source=%s session_id=%s "
                "preferred_uuid=%s recovery_uuid=%s target_reason=%s reason=%s "
                "first_unsafe=%s first_poison=%s safe_line=%s error=%s: %s",
                state.route,
                source,
                session_id,
                preferred_uuid,
                target.target_uuid,
                target.reason,
                target.health.unsafe_tail_reason,
                target.health.first_unsafe_tail_uuid,
                target.health.first_poison_uuid,
                target.health.safe_recovery_line,
                type(exc).__name__,
                exc,
            )
            _event_tap.emit_route("recovery", self, state.route, state=state, source=source, outcome="failed", reason=target.reason, error=type(exc).__name__)
            raise
        logger.warning(
            "[jsonl_recovery] route=%s source=%s old_session_id=%s "
            "new_session_id=%s recovery_uuid=%s reason=%s first_unsafe=%s first_poison=%s",
            state.route,
            source,
            session_id,
            recovery_session_id,
            target.target_uuid,
            target.health.unsafe_tail_reason,
            target.health.first_unsafe_tail_uuid,
            target.health.first_poison_uuid,
        )
        if refusal is not None:
            try:
                record_refusal_streak(recovery_session_id, futile_before=futile, kind=refusal,
                                      source_session_id=session_id)
            except OSError as exc:
                logger.warning("[refusal_loop] could not record the streak for session_id=%s: %s",
                               recovery_session_id, exc)
        _event_tap.emit_route("recovery", self, state.route, state=state, source=source, outcome="forked", old_session_id=session_id, session_id=recovery_session_id, reason=target.health.unsafe_tail_reason)

        self._set_session_head(session_id=session_id, jsonl_uuid=target.target_uuid)
        self._set_session_head(session_id=recovery_session_id, jsonl_uuid=target.target_uuid)
        # Same conversation, same version (CACHE-PREFIX WARNING; session.session_model).
        _session_mod.record_session_model(
            recovery_session_id, _session_mod.session_model(session_id, self._config.vault_path), replace=True
        )
        await self._activate_route_session(state, recovery_session_id)
        state.session_manager.model_override = old_model_override
        state.session_manager.effort_override = old_effort_override
        state.session_manager.user_hooks = old_user_hooks
        state.session_manager.explicit_env_overrides = old_explicit_env
        state.session_manager.set_sdk_env_overrides(old_env)

        self._prime_obs_bootstrap(
            state,
            lineage=old_lineage,
            origin="session_recovery",
            is_fork=True,
            parent_session_id=session_id,
            session_id=recovery_session_id,
            team_name=old_projection[0] if old_projection is not None else None,
            agent_name=old_projection[1] if old_projection is not None else None,
        )

        record = self._find_task_by_child_route(state.route)
        if record is not None:
            record.child_session_id = recovery_session_id
            record.parent_source_uuid = target.target_uuid
            self._persist_team_worker_record(record)
            self._persist_task_handle_record(record)

        self._persist_state_for_route(state.route)
        return recovery_session_id

    # CACHE-PREFIX WARNING: same as _resolve_fork_source for persisted fork records.
    # A break is silent: no error, the API just re-bills the whole conversation.
    # Live check: scripts/cache_regression.py recovery parallel_fork (docs/cache-proxy-safety.md).
    def _resolve_persisted_fork_source(
        self,
        *,
        session_id: str,
        preferred_uuid: str,
        preferred_route: TelegramRoute,
    ) -> tuple[str, TelegramRoute, int | None]:
        resolved_uuid, _health = self._resolve_safe_jsonl_target(
            session_id=session_id,
            preferred_uuid=preferred_uuid,
            purpose="fork_source",
        )
        if not resolved_uuid:
            return preferred_uuid, preferred_route, None
        located = self._find_bound_message_id(
            session_id=session_id,
            jsonl_uuid=resolved_uuid,
            preferred_route=preferred_route,
        )
        if located is None:
            return resolved_uuid, preferred_route, None
        resolved_route, message_id = located
        return resolved_uuid, resolved_route, message_id

    def _find_task_by_child_route(self, route: TelegramRoute) -> _ForkTaskRecord | None:
        task_id = self._fork_task_by_child_route.get(route)
        if not task_id:
            return None
        return self._fork_tasks_by_id.get(task_id)

    @staticmethod
    def _team_worker_key(team_name: str | None, agent_name: str | None) -> tuple[str, str] | None:
        team = (team_name or "").strip().lower()
        agent = (agent_name or "").strip().lower()
        if not team or not agent:
            return None
        return team, agent

    def _remove_team_worker_mappings_for_task(self, task_id: str) -> None:
        stale = [key for key, mapped in self._team_worker_records.items() if mapped == task_id]
        for key in stale:
            self._team_worker_records.pop(key, None)
        self._state_store.delete_team_worker_state_by_task_id(task_id=task_id)

    def _sweep_route_team_worker_mappings(
        self,
        route: TelegramRoute,
        *,
        terminal_status: str | None = None,
    ) -> None:
        """Hard-unbind any worker projection that still points at a dropped route.

        Live topic deletion can bypass the normal task-cancel path when the
        route disappears under the transport. In that case the route_state can
        be gone while the team_worker binding still survives, which then blocks
        same-alias respawn. This sweep makes route teardown authoritative.
        """
        for task_id, record in list(self._fork_tasks_by_id.items()):
            if record.child_route != route:
                continue
            if terminal_status and record.terminal_request is None:
                record.terminal_request = terminal_status
            if terminal_status and record.status not in {"completed", "failed", "stopped"}:
                record.status = terminal_status
            record.idle_ready = False
            record.wake_requested = False
            if terminal_status and record.completed_at is None:
                record.completed_at = time.time()
            self._fork_task_by_child_route.pop(record.child_route, None)
            self._remove_team_worker_mappings_for_task(task_id)
            self._persist_task_handle_record(record)

    def _persist_team_worker_record(self, record: _ForkTaskRecord) -> None:
        team = (record.team_name or "").strip()
        agent = (record.agent_name or "").strip()
        if not team or not agent:
            self._state_store.delete_team_worker_state_by_task_id(task_id=record.task_id)
            return
        self._state_store.upsert_team_worker_state(
            team_name=team,
            agent_name=agent,
            task_id=record.task_id,
            child_chat_id=record.child_route.chat_id,
            child_thread_id=record.child_route.thread_id,
            child_session_id=record.child_session_id,
            description=record.description,
            status=record.status,
            idle_ready=record.idle_ready,
        )

    def _persist_task_handle_record(self, record: _ForkTaskRecord) -> None:
        self._state_store.upsert_task_handle_state(
            task_id=record.task_id,
            parent_chat_id=record.parent_route.chat_id,
            parent_thread_id=record.parent_route.thread_id,
            parent_session_id_at_launch=record.parent_session_id_at_launch or None,
            parent_source_uuid=record.parent_source_uuid or None,
            child_chat_id=record.child_route.chat_id,
            child_thread_id=record.child_route.thread_id,
            child_session_id=record.child_session_id,
            description=record.description,
            status=record.status,
            is_fork=record.is_fork,
            launch_tool_name=record.launch_tool_name,
            team_name=record.team_name,
            agent_name=record.agent_name,
            idle_ready=record.idle_ready,
            terminal_request=record.terminal_request,
            result_text=record.result_text,
            error=record.error,
            timeout_ms=record.timeout_ms,
            max_turns=record.max_turns,
            launch_parent_message_id=record.launch_parent_message_id,
            launch_child_message_id=record.launch_child_message_id,
            child_completion_message_id=record.child_completion_message_id,
            parent_callback_message_id=record.parent_callback_message_id,
            created_at=record.created_at,
            completed_at=record.completed_at,
            notify_parent_on_completion=record.notify_parent_on_completion,
            hold_parent_notice=record.hold_parent_notice,
            parent_callback_discarded=record.parent_callback_discarded,
        )

    def _record_launch_attempt(self, record: _ForkTaskRecord, args: dict[str, Any], *, launch_kind: str) -> None:
        """vault-6dmhk.1: persist the exact identifier the limits admission hook logged for this call.

        The hook logs the CLI's ``tool_use_id`` for agent calls and the control request's
        idempotency key for obs-agentctl launches. Advisory evidence: a failure here is
        logged and never fails or delays the launch.
        """
        keys: list[tuple[str, str]] = []
        tool_use_id = str(args.get("tool_use_id") or "").strip()
        if tool_use_id:
            keys.append((tool_use_id, "tool_use_id"))
        idem = str(args.get("launch_idempotency_key") or "").strip()
        if idem:
            keys.append((idem, "idempotency_key"))
        if not keys:
            return
        effective = None
        try:
            child = self._get_state(record.child_route, create=False)
            if child is not None:
                effective = child.session_manager.effective_model
        except Exception:  # noqa: BLE001
            effective = None
        for key, kind in keys:
            try:
                self._state_store.record_launch_attempt(
                    attempt_key=key,
                    key_kind=kind,
                    task_id=record.task_id,
                    launch_kind=launch_kind,
                    parent_session_id=record.parent_session_id_at_launch or None,
                    display_name=record.description,
                    requested_model=str(args.get("model") or "").strip() or None,
                    effective_model=str(effective) if effective else None,
                )
            except Exception:  # noqa: BLE001
                logger.warning("[launch_attempt] could not record %s %s", kind, key, exc_info=True)

    def _register_team_worker_record(self, record: _ForkTaskRecord, *, restoring: bool = False) -> None:
        if restoring:
            # ops-1028.3: at restore each task_id is loaded once and only the key
            # just set maps to it, so the O(n) mapping scan (5 s for 16k handles)
            # would remove and re-add that one key. The stored row is still reset.
            self._state_store.delete_team_worker_state_by_task_id(task_id=record.task_id)
        else:
            self._remove_team_worker_mappings_for_task(record.task_id)
        self._persist_task_handle_record(record)
        key = self._team_worker_key(record.team_name, record.agent_name)
        if key is not None:
            self._team_worker_records[key] = record.task_id
            child_state = self._get_state(record.child_route, create=False)
            obs_metadata = None
            if child_state is not None:
                bootstrap = None
                if child_state.pending_obs_bootstrap:
                    try:
                        bootstrap = parse_obs_bootstrap_xml(child_state.pending_obs_bootstrap)
                    except Exception:
                        bootstrap = None
                lineage = child_state.agent_lineage
                if (not lineage) and bootstrap is not None and bootstrap.lineage:
                    lineage = bootstrap.lineage
                obs_metadata = self._build_team_projection_obs_metadata(
                    lineage=lineage,
                    team_name=record.team_name,
                    agent_name=record.agent_name,
                    route=record.child_route,
                    parent_agent_name=bootstrap.parent_agent_name if bootstrap is not None else None,
                    parent_display_name=bootstrap.parent_display_name if bootstrap is not None else None,
                )
            self._upsert_team_projection_config(
                team_name=record.team_name,
                agent_name=record.agent_name,
                child_session_id=record.child_session_id,
                obs_metadata=obs_metadata,
            )
            self._persist_team_worker_record(record)

    def _resolve_task_record(
        self,
        *,
        task_id: str | None = None,
        team_name: str | None = None,
        agent_name: str | None = None,
        caller_route: TelegramRoute | None = None,
    ) -> _ForkTaskRecord | None:
        """Resolve an internal handle or stable identity within caller access."""
        normalized_task_id = (task_id or "").strip()
        if normalized_task_id:
            return self._fork_tasks_by_id.get(normalized_task_id)
        key = self._team_worker_key(team_name, agent_name)
        if key is None:
            return None
        if caller_route is not None and not self._is_task_team_accessible(caller_route, key[0]):
            return None
        active_task_id = self._team_worker_records.get(key)
        if active_task_id:
            active_record = self._fork_tasks_by_id.get(active_task_id)
            if active_record is not None:
                return active_record
        matches = [
            record
            for record in self._fork_tasks_by_id.values()
            if self._team_worker_key(record.team_name, record.agent_name) == key
        ]
        return max(matches, key=lambda record: (record.created_at, record.task_id), default=None)

    def _caller_team_name(self, route: TelegramRoute) -> str | None:
        state = self._get_state(route, create=False)
        if state is None:
            return None
        bootstrap = None
        if state.pending_obs_bootstrap:
            try:
                bootstrap = parse_obs_bootstrap_xml(state.pending_obs_bootstrap)
            except Exception:
                return None
        env_team = state.session_manager.sdk_env_overrides.get("CLAUDE_CODE_TEAM_NAME", "").strip()
        bootstrap_team = bootstrap.root_team_key.strip() if bootstrap and bootstrap.root_team_key else ""
        persisted_bootstrap = None
        if state.session_id:
            persisted_bootstrap = find_latest_obs_bootstrap_for_session(
                session_id=state.session_id,
                cwd=self._config.vault_path,
            )
        persisted_team = (
            persisted_bootstrap.root_team_key.strip()
            if persisted_bootstrap and persisted_bootstrap.root_team_key
            else ""
        )
        candidates: set[str] = set()
        for value in (env_team, bootstrap_team, persisted_team):
            if not value:
                continue
            try:
                normalized = self._normalize_task_identity(value, field_name="team_name")
            except ValueError:
                return None
            if normalized is not None:
                candidates.add(normalized.lower())
        if len(candidates) != 1:
            return None
        candidate = next(iter(candidates))

        # A process environment value is a caller identity source, but it must
        # not contradict an already-bound route or task record for this route.
        bound_teams: set[str] = set()
        inbox_key = self._route_inbox_target_keys_by_route.get(route)
        if inbox_key is not None:
            bound_teams.add(inbox_key[0])
        for record in self._fork_tasks_by_id.values():
            if record.child_route != route and record.parent_route != route:
                continue
            record_team = (record.team_name or "").strip().lower()
            if record_team:
                bound_teams.add(record_team)
        if bound_teams and candidate not in bound_teams:
            return None
        return candidate

    def _is_task_team_accessible(self, route: TelegramRoute, target_team_name: str) -> bool:
        caller_team = self._caller_team_name(route)
        return caller_team is not None and caller_team == target_team_name.strip().lower()

    def _resolve_task_lookup(
        self,
        *,
        route: TelegramRoute,
        task_id: str | None,
        team_name: str | None,
        agent_name: str | None,
    ) -> _ForkTaskRecord | None:
        caller_team = self._caller_team_name(route)
        if task_id:
            record = self._resolve_task_record(task_id=task_id)
            if record is None:
                return None
            if not record.team_name:
                return record
            if caller_team is None or record.team_name.strip().lower() != caller_team:
                return None
            return record
        resolved_team = (team_name or caller_team or "").strip().lower()
        if not resolved_team:
            return None
        if caller_team is None or resolved_team != caller_team:
            return None
        return self._resolve_task_record(
            team_name=resolved_team,
            agent_name=agent_name,
            caller_route=route,
        )

    def _resolve_team_worker_record(
        self,
        *,
        team_name: str | None,
        agent_name: str | None,
    ) -> _ForkTaskRecord | None:
        """Resolve only the currently registered worker for inbox delivery."""
        key = self._team_worker_key(team_name, agent_name)
        if key is None:
            return None
        task_id = self._team_worker_records.get(key)
        if not task_id:
            return None
        record = self._fork_tasks_by_id.get(task_id)
        if record is None:
            self._remove_team_worker_mappings_for_task(task_id)
            return None
        return record

    def _resolve_route_inbox_target(
        self,
        *,
        team_name: str | None,
        agent_name: str | None,
    ) -> TelegramSessionState | None:
        key = self._team_worker_key(team_name, agent_name)
        if key is None:
            return None
        route = self._route_inbox_targets.get(key)
        if route is None:
            return None
        state = self._get_state(route, create=False)
        if state is None:
            self._remove_route_inbox_target(route)
            return None
        return state

    def _recipient_delivery_status(
        self,
        *,
        team_name: str | None,
        agent_name: str | None,
    ) -> dict[str, Any]:
        """Check whether a recipient currently has a live route binding.

        This function MUST NOT have side effects. It answers one question only:
        can the runtime currently route a message to this agent identity?
        """
        record = self._resolve_team_worker_record(
            team_name=team_name,
            agent_name=agent_name,
        )
        if record is not None:
            child_state = self._get_state(record.child_route, create=False)
            if child_state is not None:
                return {"deliverable": True}
            return {
                "deliverable": False,
                "reason": "recipient has no current route binding",
            }
        state = self._resolve_route_inbox_target(
            team_name=team_name,
            agent_name=agent_name,
        )
        if state is not None:
            return {"deliverable": True}
        return {
            "deliverable": False,
            "reason": "recipient has no current route binding",
        }

    def _mark_task_terminal_request(self, route: TelegramRoute, status: str) -> None:
        for record in self._fork_tasks_by_id.values():
            if record.child_route != route and record.parent_route != route:
                continue
            if record.terminal_request is None:
                record.terminal_request = status

    def _mark_child_task_terminal_request(self, route: TelegramRoute, status: str) -> None:
        """Mark delegated tasks running in this child route as terminal."""
        for record in self._fork_tasks_by_id.values():
            if record.child_route != route:
                continue
            if record.terminal_request is None:
                record.terminal_request = status
                if record.status == 'launched':
                    with self._state_store.transaction():
                        self._persist_task_handle_record(record)
                        self._state_store._require_conn().execute(
                            'INSERT OR IGNORE INTO telegram_finishing VALUES(?,?,NULL,NULL,0,?,NULL,?)',
                            (record.task_id, time.time(), int(record.emit_parent_callback), '[]'))

    def _clear_revived_task_stop(self, route: TelegramRoute) -> None:
        """vault-cik3a: a turn that starts unstopped revives a stopped agent.

        The stop recorded on its finished tasks is over; left in place, it
        makes a restart drop this turn (and later ones) as stopped. A task
        whose own run is still going keeps the mark, so it ends as stopped.
        """
        for task_id, record in self._fork_tasks_by_id.items():
            if record.child_route != route or record.terminal_request is None:
                continue
            run = self._fork_task_tasks.get(task_id)
            if run is not None and not run.done():
                continue
            if record.status not in {"completed", "failed", "stopped"}:
                # A crash kept the stopped run "launched"; unmarked, it would
                # pass for a live launch and call its parent back.
                record.status = record.terminal_request
            record.terminal_request = None
            self._persist_task_handle_record(record)

    def _resolve_existing_tree_state(
        self,
        *,
        team_name: str,
        agent_name: str,
        member: dict[str, Any] | None = None,
    ) -> TelegramSessionState | None:
        record = self._resolve_team_worker_record(
            team_name=team_name,
            agent_name=agent_name,
        )
        if record is not None:
            state = self._get_state(record.child_route, create=False)
            if state is not None:
                return state

        state = self._resolve_route_inbox_target(
            team_name=team_name,
            agent_name=agent_name,
        )
        if state is not None:
            return state

        if isinstance(member, dict):
            topic_chat_id = member.get("topic_chat_id")
            topic_thread_id = member.get("topic_thread_id")
            if isinstance(topic_chat_id, int) and (
                topic_thread_id is None or isinstance(topic_thread_id, int)
            ):
                return self._get_state(
                    TelegramRoute(chat_id=topic_chat_id, thread_id=topic_thread_id),
                    create=False,
                )
        return None

    def _tree_stop_snapshot(
        self,
        *,
        state: TelegramSessionState,
        scope: str,
    ) -> tuple[list[TelegramSessionState], int, tuple[str, ...] | None]:
        context_tuple = self._current_tree_context(state)
        if context_tuple is None:
            return [], 0, None
        team_name, current_agent_name, current_lineage = context_tuple
        members = self._load_tree_members(
            team_name=team_name,
            current_agent_name=current_agent_name,
            current_lineage=current_lineage,
            current_route=state.route,
        )
        member_names = set(members)
        member_names.update(
            agent_name
            for team, agent_name in self._route_inbox_targets
            if team == team_name
        )
        member_names.update(
            agent_name
            for team, agent_name in self._team_worker_records
            if team == team_name
        )
        member_names.add(current_agent_name)

        targets: list[TelegramSessionState] = []
        seen_routes: set[TelegramRoute] = set()
        stale = 0
        for agent_name in sorted(member_names):
            member = members.get(agent_name) or {}
            lineage = member.get("lineage")
            if not isinstance(lineage, list):
                candidate = self._resolve_existing_tree_state(
                    team_name=team_name,
                    agent_name=agent_name,
                    member=member,
                )
                lineage = list(candidate.agent_lineage) if candidate is not None and candidate.agent_lineage else None
            normalized_lineage = tuple(
                normalize_lineage_name(item)
                for item in (lineage or ())
                if isinstance(item, str) and normalize_lineage_name(item)
            )
            if scope == "branch":
                if agent_name != current_agent_name and normalized_lineage[: len(current_lineage)] != current_lineage:
                    continue
            candidate = state if agent_name == current_agent_name else self._resolve_existing_tree_state(
                team_name=team_name,
                agent_name=agent_name,
                member=member,
            )
            if candidate is None:
                stale += 1
                continue
            if candidate.route in seen_routes:
                continue
            seen_routes.add(candidate.route)
            targets.append(candidate)

        if state.route not in seen_routes:
            targets.insert(0, state)
        return targets, stale, current_lineage

    async def _interrupt_scoped_states(
        self,
        *,
        states: list[TelegramSessionState],
        bot: Any,
        update_id: int,
    ) -> dict[str, int]:
        counts = {"interrupted": 0, "already_inactive": 0, "failed": 0}
        seen_routes: set[TelegramRoute] = set()
        legacy_routes = {state.route for state in await self._stop_on_core(states, update_id=update_id)}
        for state in states:
            if state.route in seen_routes:
                continue
            seen_routes.add(state.route)
            state.last_bot = bot
            was_active = bool(state.busy or state.hook_state.execution_active)
            try:
                sent = await self._request_route_interrupt(state, on_core=state.route not in legacy_routes)
                self._mark_child_task_terminal_request(state.route, "stopped")
                if sent:
                    counts["interrupted"] += 1
                elif was_active:
                    counts["failed"] += 1
                else:
                    counts["already_inactive"] += 1
            except Exception:
                counts["failed"] += 1
                logger.debug("Scoped route interrupt failed route=%s", state.route, exc_info=True)
        return counts

    def _mark_stop_requested(self, state: TelegramSessionState, *, stamp: float | None = None,
                             door_stopped: bool = False) -> None:
        """Record a stop for the running turn and arm the kill escalation (vault-u3b.65).

        While set, a CLI exit ends the turn instead of reconnecting with
        "Resume the interrupted response", and the route is left out of crash and
        maintenance snapshots.
        """
        self._superseded_resume_entries.pop(state.route, None)
        # obs-121.5: a stopped child owes its launcher no later result.
        self._cancel_launcher_waits(state.route)
        # vault-gqcu: a stopped agent waits for new input, not for the usage-limit reset.
        self._drop_limit_resume(state.route)
        self._remove_limit_resume_prompts(state)
        cancelled = self._pending_resume_entries.pop(state.route, None)
        if cancelled is not None:
            self._outbox.finish(state.route)
            # obs-113: a stop also cancels a restart resume still waiting its turn.
            logger.warning("[maintenance_restart] pending resume cancelled by a stop route=%s", state.route)
            if cancelled.queued:
                # vault-b22t.5: the stop ends the resume, not its saved input,
                # which is kept like any input queued at a stop.
                saved = [
                    QueuedMessage(
                        text=item.text,
                        telegram_message_id=item.telegram_message_id,
                        reply_to_message_id=item.reply_to_message_id,
                        direct_human=item.direct_human,
                        callback_id=item.callback_id,
                        teammate=_restore_teammate(item),
                        inbox_key=tuple(item.inbox_key) if item.inbox_key else None,
                    )
                    for item in cancelled.queued
                ]
                state.pending_messages = saved + list(state.pending_messages)
                self._hold_kept_notices(state, saved)
        if door_stopped or not (state.busy or state.hook_state.execution_active):
            return
        stamp = time.time() if stamp is None else stamp
        state.hook_state.stop_requested_at = stamp
        # vault-twd7d.3: a CLI still starting has no client yet for the escalation below;
        # kill it through its own handle so the start ends and releases its cap slot.
        if state.session_manager.abort_connect_for_stop():
            logger.warning("[task_stop] killed a CLI still starting route=%s", state.route)
        grace = _stop_kill_grace_seconds()
        if grace <= 0:
            return
        client = state.session_manager._client
        process = getattr(getattr(client, "_transport", None), "_process", None)
        pid = getattr(process, "pid", None)
        owned: dict[int, int] = {}
        if _is_killable_cli_pid(pid):
            try:
                # Capture before yielding or publishing the active-stop receipt: the
                # CLI can exit immediately on interrupt/SIGTERM and lose its ancestry.
                owned = _maint.capture_process_tree(pid)
            except (OSError, ValueError):
                logger.debug("Stop tree capture unavailable pid=%s", pid, exc_info=True)
        else:
            pid = None
        task = asyncio.create_task(
            self._escalate_stop(state, stamp=stamp, grace=grace, client=client, pid=pid, owned=owned)
        )
        self._stop_escalation_tasks.add(task)
        task.add_done_callback(self._stop_escalation_tasks.discard)

    def _latch_task_stop(self, state: TelegramSessionState) -> None:
        """Stop a task's route durably (obs-2): AgentTaskStop and task-scoped stops.

        Unlike a plain turn stop, the latch outlives the running turn. Queued
        work is kept (vault-b22t) but not auto-delivered while latched; it
        goes with the next explicit input. The route is left
        out of restart snapshots and the running turn, if any, gets the stop
        mark and kill escalation. Explicit new input clears the latch
        (``_clear_stop_latch``): agents stay idle, not dead.
        """
        hook_state = state.hook_state
        stamp = time.time()
        hook_state.stop_latched_at = stamp
        hook_state.interrupt_flag = True
        active = bool(state.busy or hook_state.execution_active)
        if active:
            # Discard the runner's leftover batch at turn end, like /stop.
            hook_state.interrupt_requested = True
        if not active:
            # An idle route's queue goes first in its next turn. A running
            # turn's runner takes the queue back itself when the turn ends.
            state.pending_messages.extend(_drain_queue(hook_state.message_queue))
        kept = hook_state.message_queue.qsize() + len(state.pending_messages)
        self._hold_kept_notices(state, state.pending_messages)
        state.inbox_wake_pending = False  # a wake queued before the stop
        self._mark_stop_requested(state, stamp=stamp)
        logger.info(
            "[task_stop] latched route=%s active=%s kept_queued=%d",
            state.route,
            active,
            kept,
        )

    @staticmethod
    def _clear_stop_latch(state: TelegramSessionState | None, reason: str) -> None:
        if state is None or state.hook_state.stop_latched_at is None:
            return
        state.hook_state.stop_latched_at = None
        logger.info("[task_stop] latch cleared route=%s reason=%s", state.route, reason)

    def _core_stop_receipt(self, update_id: int | None):
        if update_id is not None and self._update_table is not None and _updates.delivering():
            return self._update_table.claim_core_stop(update_id)
        return None

    async def _stop_on_core(self, states: list[TelegramSessionState], *, update_id: int | None = None
                            ) -> list[TelegramSessionState]:
        """Stops the agents on the new core among these, and gives back the others (obs-137.8)."""
        try:
            return await core_runner.stop(states, once=self._core_stop_receipt(update_id))
        except core_door.DoorClosed:
            logger.exception("[core] the door is closed; a stop falls back to ending the process")
            return states

    async def _interrupt_live_client(self, state: TelegramSessionState) -> None:
        """Interrupt the route's running CLI without starting one for an idle route."""
        if not await self._stop_on_core([state]):
            return
        session_mgr = state.session_manager
        client = session_mgr._client
        if client is None or not session_mgr._connected:
            return
        try:
            await client.interrupt()
        except Exception:
            logger.debug("Task stop interrupt failed route=%s", state.route, exc_info=True)

    async def _escalate_stop(
        self, state: TelegramSessionState, *, stamp: float, grace: float,
        client: Any, pid: object, owned: dict[int, int],
    ) -> None:
        captured_owned = dict(owned) if _event_tap.enabled() else {}
        deadline = asyncio.get_running_loop().time() + grace
        while True:
            stopped_turn_active = (
                state.hook_state.stop_requested_at == stamp
                and bool(state.busy or state.hook_state.execution_active)
                and state.session_manager._client is client
            )
            if not stopped_turn_active:
                # A new turn may reuse this CLI; only the old tool identities
                # remain ours to reap, not that CLI or its new tool children.
                owned.pop(pid, None)
            if owned:
                # Do not yield between the turn check, ancestry refresh and reap:
                # a replacement turn must not donate its new tools to this stop.
                owned = _maint.refresh_process_tree(owned)
            remaining = deadline - asyncio.get_running_loop().time()
            root_alive = pid in owned and _maint.process_identity_matches(pid, owned[pid])
            if not stopped_turn_active or (owned and not root_alive) or remaining <= 0:
                break
            await asyncio.sleep(min(0.1, remaining))
        if owned:
            try:
                killed = _maint.kill_process_identities(owned)
                logger.warning("[stop_escalation] killed retained pids=%s route=%s", killed, state.route)
            except Exception:
                logger.warning("[stop_escalation] retained tree kill failed route=%s", state.route, exc_info=True)
        if not stopped_turn_active:
            _event_tap.emit_route("stop_cleanup", self, state.route, state=state, outcome="turn_ended", owned=len(owned), owned_identities=lambda: dict(owned), captured_owned_identities=lambda: captured_owned, survivors=lambda: sum(1 for p, s in _maint.refresh_process_tree(dict(owned)).items() if _maint.process_identity_matches(p, s)))
            return
        logger.warning("[stop_escalation] disconnecting stopped CLI pid=%s route=%s", pid, state.route)
        session_mgr = state.session_manager
        try:
            async with asyncio.timeout(10.0):
                async with session_mgr._lock:
                    # Lock acquisition can outlive this turn. Revalidate at
                    # actuation, including a new turn reusing the SAME client.
                    if (
                        state.hook_state.stop_requested_at == stamp
                        and bool(state.busy or state.hook_state.execution_active)
                        and session_mgr._client is client
                    ):
                        await session_mgr._direct_kill_client_process_unlocked()
        except Exception:
            # The owned OS tree was already reaped above. Bypassing this lock
            # could instead kill a replacement client or clobber its reference.
            logger.warning("[stop_escalation] stopped client teardown unavailable route=%s", state.route, exc_info=True)
        _event_tap.emit_route("stop_cleanup", self, state.route, state=state, outcome="disconnected", owned=len(owned), owned_identities=lambda: dict(owned), captured_owned_identities=lambda: captured_owned, survivors=lambda: sum(1 for p, s in _maint.refresh_process_tree(dict(owned)).items() if _maint.process_identity_matches(p, s)))

    async def _request_route_interrupt(self, state: TelegramSessionState, *, on_core: bool | None = None) -> bool:
        """Set interrupt intent; a scoped stop has already marked the core routes."""
        if on_core is None:
            on_core = not await self._stop_on_core([state])
        if on_core:
            # The stop has already committed. An interrupt flag, SDK interrupt
            # or delayed escalation here would apply to the *next* tool too.
            self._mark_stop_requested(state, door_stopped=True)
            return bool(state.busy or state.hook_state.execution_active)
        state.hook_state.interrupt_flag = True
        state.hook_state.interrupt_requested = bool(
            state.busy or state.hook_state.execution_active
        )
        state.hook_state.interrupt_notice_pending = True
        self._mark_stop_requested(state)
        session_mgr = state.session_manager
        if session_mgr._client is None or not session_mgr._connected:
            return False
        try:
            await session_mgr._client.interrupt()
            return True
        except Exception:
            logger.debug("Route interrupt failed route=%s", state.route, exc_info=True)
            return False

    async def _cancel_route_fork_tasks(
        self, route: TelegramRoute, status: str, *, child_only: bool = False,
    ) -> None:
        for task_id, record in list(self._fork_tasks_by_id.items()):
            if record.child_route != route and (child_only or record.parent_route != route):
                continue
            await self._cancel_fork_task_record(task_id, record, status)

    async def _cancel_running_fork_tasks(self, status: str) -> int:
        """Cancel every AgentTask child whose task is still running, in every tree (/stop all)."""
        cancelled = 0
        for task_id, record in list(self._fork_tasks_by_id.items()):
            task = self._fork_task_tasks.get(task_id)
            if task is None or task.done():
                continue
            await self._cancel_fork_task_record(task_id, record, status)
            cancelled += 1
        return cancelled

    async def _cancel_fork_task_record(self, task_id: str, record: Any, status: str) -> None:
        if record.terminal_request is None:
            record.terminal_request = status
        if record.status not in {"completed", "failed", "stopped"}:
            record.status = status
        record.idle_ready = False
        record.wake_requested = False
        if record.completed_at is None:
            record.completed_at = time.time()

        parent_state = self._get_state(record.parent_route, create=False)
        if parent_state is not None:
            parent_state.active_fork_task_ids.discard(task_id)

        child_state = self._get_state(record.child_route, create=False)
        if child_state is not None:
            self._latch_task_stop(child_state)
            await self._interrupt_live_client(child_state)

        task = self._fork_task_tasks.get(task_id)
        if task is not None and not task.done():
            task.cancel()

        self._fork_task_by_child_route.pop(record.child_route, None)
        self._remove_team_worker_mappings_for_task(task_id)
        self._persist_task_handle_record(record)

    def _task_lookup_error_result(self, message: str) -> dict[str, Any]:
        text = f"Invalid task lookup: {message}"
        return {
            "content": [{"type": "text", "text": f"<tool_use_error>{html.escape(text)}</tool_use_error>"}],
            "tool_use_result": f"Error: {text}",
            "is_error": True,
        }

    def _task_not_found_result(self, task_id: str) -> dict[str, Any]:
        if "/" not in task_id:
            text = f"No task found with ID: {task_id}"
        else:
            text = f"No task found with ID or stable identity: {task_id}"
        return {
            "content": [
                {
                    "type": "text",
                    "text": f"<tool_use_error>{text}</tool_use_error>",
                }
            ],
            "tool_use_result": f"Error: {text}",
            "is_error": True,
        }

    def _task_not_running_result(self, task_id: str, *, status: str) -> dict[str, Any]:
        text = f"Task {task_id} is not running (status: {status})"
        return {
            "content": [{"type": "text", "text": f"<tool_use_error>{text}</tool_use_error>"}],
            "tool_use_result": f"Error: {text}",
            "is_error": True,
        }

    def _record_output_file(self, record: _ForkTaskRecord) -> str | None:
        if not record.child_session_id:
            return None
        return self._child_session_path(record.child_session_id)

    def _record_lineage_for_record(self, record: _ForkTaskRecord) -> tuple[str, ...]:
        state = self._get_state(record.child_route, create=False)
        if state is not None and state.agent_lineage:
            return tuple(state.agent_lineage)
        metadata = self._load_team_projection_metadata(record.team_name or "")
        entry = metadata.get(record.agent_name or "", {})
        lineage = entry.get("lineage")
        if isinstance(lineage, list):
            return tuple(str(item).strip() for item in lineage if str(item).strip())
        return ()

    def _record_output_snapshot(self, record: _ForkTaskRecord) -> str:
        output_file = self._record_output_file(record)
        if output_file is None:
            return ""
        try:
            with Path(output_file).open("rb") as handle:
                handle.seek(0, 2)
                size = handle.tell()
                handle.seek(max(size - _TASK_OUTPUT_SCAN_BYTES, 0))
                raw = handle.read(_TASK_OUTPUT_SCAN_BYTES)
        except OSError:
            return ""
        lines = raw.decode("utf-8", errors="replace").splitlines()
        if size > _TASK_OUTPUT_SCAN_BYTES and lines:
            lines = lines[1:]
        texts: list[str] = []
        for line in lines:
            try:
                entry = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(entry, dict):
                continue
            entry_type = str(entry.get("type") or "").strip().lower()
            candidates: list[str] = []
            if entry_type == "assistant":
                message = entry.get("message")
                content = message.get("content") if isinstance(message, dict) else None
                if isinstance(content, str):
                    candidates.append(content)
                elif isinstance(content, list):
                    for block in content:
                        if (
                            isinstance(block, dict)
                            and block.get("type") == "text"
                            and isinstance(block.get("text"), str)
                        ):
                            candidates.append(block["text"])
                            if len(candidates) >= _TASK_OUTPUT_MAX_TEXTS_PER_RECORD:
                                break
            elif entry_type == "progress":
                data = entry.get("data")
                if isinstance(data, dict):
                    for key in ("message", "text", "summary"):
                        value = data.get(key)
                        if isinstance(value, str):
                            candidates.append(value)
                            if len(candidates) >= _TASK_OUTPUT_MAX_TEXTS_PER_RECORD:
                                break
            else:
                continue
            record_texts: list[str] = []
            seen_texts: set[str] = set()
            for text in candidates[:_TASK_OUTPUT_MAX_TEXTS_PER_RECORD]:
                normalized = text.strip()
                if normalized and normalized not in seen_texts:
                    seen_texts.add(normalized)
                    record_texts.append(normalized[:_TASK_OUTPUT_MAX_RECORD_CHARS])
            if record_texts:
                texts.append("\n".join(record_texts))
        texts = texts[-_TASK_OUTPUT_MAX_RECORDS:]
        snapshot = "\n".join(texts)
        if len(snapshot) > _TASK_OUTPUT_MAX_CHARS:
            snapshot = "[truncated to the most recent output]\n" + snapshot[-_TASK_OUTPUT_MAX_CHARS:]
        return snapshot

    @staticmethod
    def _normalize_task_identity(value: Any, *, field_name: str) -> str | None:
        normalized = str(value or "").strip()
        if not normalized:
            return None
        pattern = _SAFE_TEAM_IDENTITY_RE if field_name == "team_name" else _SAFE_AGENT_IDENTITY_RE
        if len(normalized) > _TASK_IDENTITY_MAX_CHARS or not pattern.fullmatch(normalized.lower()):
            raise ValueError(f"{field_name} must be a hash-prefixed stable identity")
        return normalized

    def _task_lookup_args(self, args: dict[str, Any]) -> tuple[str | None, str | None, str | None]:
        task_id = str(args.get("task_id") or "").strip() or None
        team_name = self._normalize_task_identity(args.get("team_name"), field_name="team_name")
        agent_name = self._normalize_task_identity(args.get("agent_name"), field_name="agent_name")
        if task_id and (team_name or agent_name):
            raise ValueError("task_id cannot be combined with team_name or agent_name")
        if team_name and not agent_name:
            raise ValueError("team_name requires agent_name")
        if not task_id and not agent_name:
            raise ValueError("task_id or agent_name is required")
        return task_id, team_name, agent_name

    def _record_status_for_notification(self, record: _ForkTaskRecord) -> str:
        if record.status == "completed":
            return "idle"
        if record.status == "stopped":
            return "stopped"
        return "failed"

    def _record_status_label(self, record: _ForkTaskRecord) -> str:
        if record.status == "completed":
            return "went idle"
        if record.status == "stopped":
            return "stopped"
        if record.status == "failed" and record.error == "timed out":
            return "timed out"
        return record.status

    def _record_summary(self, record: _ForkTaskRecord) -> str:
        label = record.description or self._current_topic_title(record.child_route)
        status = self._record_status_label(record)
        task_noun = "Fork" if record.is_fork else "Agent task"
        if label:
            return f'{task_noun} "{label}" {status}'
        return f"{task_noun} {status}"

    def _build_fork_task_notification_xml(self, record: _ForkTaskRecord) -> str:
        result_text, r38_gated = self._r38_outbound(
            source=record.child_route,
            recipient=record.parent_route,
            text=_cap_notice_result(record.result_text or record.error or ""),
            surface="completion",
            sender=record.agent_name or record.task_id,
            recipient_label=f"parent {record.parent_route.chat_id}:{record.parent_route.thread_id}",
        )
        if r38_gated:
            # The launcher's own label only: a topic title can come from the child's words.
            task_noun = "Fork" if record.is_fork else "Agent task"
            label = f' "{record.description}"' if record.description else ""
            summary = f"{task_noun}{label} {self._record_status_label(record)}"
        else:
            summary = self._record_summary(record)
        lines = [
            "<task-notification>",
            f"  <task-id>{html.escape(record.task_id)}</task-id>",
        ]
        if record.tool_use_id:
            lines.append(f"  <tool-use-id>{html.escape(record.tool_use_id)}</tool-use-id>")
        lines.extend(
            [
                f"  <status>{html.escape(self._record_status_for_notification(record))}</status>",
                f"  <summary>{html.escape(summary)}</summary>",
                "  <result>",
                html.escape(result_text or ""),
                "  </result>",
                "  <usage>",
                f"    <total_tokens>{record.usage_total_tokens or 0}</total_tokens>",
                f"    <tool_uses>{record.usage_tool_uses or 0}</tool_uses>",
                f"    <duration_ms>{record.usage_duration_ms or 0}</duration_ms>",
                "  </usage>",
                "</task-notification>",
            ]
        )
        output_file = None if r38_gated else self._record_output_file(record)
        if output_file:
            lines.append(f"Full transcript available at: {output_file}")
        child_link = None
        if record.child_completion_message_id is not None:
            child_link = self._build_message_link(
                record.child_route, record.child_completion_message_id
            )
        if child_link:
            lines.extend(self._agent_link_lines("Telegram topic", "Telegram topic outside Telegram", child_link))
        return "\n".join(lines)

    def _build_fork_task_output_text(
        self,
        *,
        record: _ForkTaskRecord,
        retrieval_status: str,
        status: str,
        output: str | None,
        output_file: str | None = None,
    ) -> str:
        if output and len(output) > _TASK_OUTPUT_MAX_CHARS:
            output = "[truncated to the most recent output]\n" + output[-_TASK_OUTPUT_MAX_CHARS:]
        parts = [f"<retrieval_status>{retrieval_status}</retrieval_status>"]
        parts.append("")
        parts.append(f"<task_id>{record.task_id}</task_id>")
        parts.append("<task_id_scope>deprecated_internal_compatibility</task_id_scope>")
        if record.team_name:
            parts.append(f"<team_name>{html.escape(record.team_name)}</team_name>")
        if record.agent_name:
            parts.append(f"<agent_name>{html.escape(record.agent_name)}</agent_name>")
        lineage = self._record_lineage_for_record(record)
        parts.append(f"<lineage>{html.escape(' / '.join(lineage) if lineage else '<unavailable>')}</lineage>")
        if record.child_session_id:
            parts.append(f"<session_id>{html.escape(record.child_session_id)}</session_id>")
        if output_file:
            parts.append(
                f"<output_file scope=\"trusted_internal_record_derived\">"
                f"{html.escape(output_file)}</output_file>"
            )
        parts.append("")
        parts.append("<task_type>local_agent</task_type>")
        parts.append("")
        parts.append(f"<status>{status}</status>")
        if output:
            parts.append("")
            parts.append("<output>")
            parts.append(output)
            parts.append("</output>")
        return "\n".join(parts)

    def _build_fork_task_output_result(
        self,
        *,
        record: _ForkTaskRecord,
        retrieval_status: str,
        status: str,
        output: str | None,
        output_file: str | None = None,
    ) -> dict[str, Any]:
        bounded_output = output
        if bounded_output and len(bounded_output) > _TASK_OUTPUT_MAX_CHARS:
            bounded_output = "[truncated to the most recent output]\n" + bounded_output[-_TASK_OUTPUT_MAX_CHARS:]
        task = {
            "task_id": record.task_id,
            "task_id_scope": "deprecated_internal_compatibility",
            "lineage": list(self._record_lineage_for_record(record)),
            "team_name": record.team_name,
            "agent_name": record.agent_name,
            "session_id": record.child_session_id or None,
            "task_type": "local_agent",
            "status": status,
            "result": bounded_output or "",
        }
        if record.description:
            task["description"] = record.description
        if bounded_output:
            task["output"] = bounded_output
        if output_file:
            task["output_file"] = output_file
            task["output_file_scope"] = "trusted_internal_record_derived"
        return {
            "content": [
                {
                    "type": "text",
                    "text": self._build_fork_task_output_text(
                        record=record,
                        retrieval_status=retrieval_status,
                        status=status,
                        output=output,
                        output_file=output_file,
                    ),
                }
            ],
            "tool_use_result": {"retrieval_status": retrieval_status, "task": task},
        }

    def _build_fork_task_callback_payload(self, record: _ForkTaskRecord) -> str:
        return self._build_fork_task_notification_xml(record)

    async def _handle_confirmed_topic_loss(self, route: TelegramRoute) -> None:
        """obs-123: a topic confirmed gone: tell launchers, drop the route, bounce senders.

        The launcher notice is enqueued first, synchronously: this may run inside
        the lost child's own task, which the drop cancels at its next await. The
        drop and bounce-backs are shielded so they finish even then.
        """
        running = self._topic_loss_tasks.get(route)
        if running is not None:
            # Another send already confirmed this loss: one notice, one teardown.
            await asyncio.shield(running)
            return
        told = self._tell_launchers_topic_lost(self._launchers_of_child_route(route))
        task = asyncio.ensure_future(self._drop_lost_topic(route, told))
        self._topic_loss_tasks[route] = task
        task.add_done_callback(lambda _t, r=route: self._topic_loss_tasks.pop(r, None))
        await asyncio.shield(task)

    async def _drop_lost_topic(self, route: TelegramRoute, told: set[tuple[str, str]]) -> None:
        await self._drop_route_state(route, terminal_status="failed")
        await self._send_bounce_backs_for_dead_agent(route, skip_senders=told)

    def _launchers_of_child_route(self, route: TelegramRoute) -> list[tuple[_ForkTaskRecord, TelegramRoute]]:
        """obs-123: the task whose own topic is ``route`` and the agent that launched it."""
        found: list[tuple[_ForkTaskRecord, TelegramRoute]] = []
        interim = self._interim_launchers.get(route)
        for task_id, record in list(self._fork_tasks_by_id.items()):
            if record.child_route != route or record.terminal_request:
                continue
            running = (record.status or "completed") not in {"completed", "failed", "stopped"}
            awaited = interim is not None and interim[0] == task_id
            if not (running or awaited):
                # A finished run already reported to its launcher; only a run in
                # progress, or a launcher still waiting on a later result, is owed.
                continue
            launcher = self._task_launch_parent.get(task_id)
            if launcher is None and record.parent_route != route:
                launcher = record.parent_route
            if launcher is not None and launcher != route:
                found.append((record, launcher))
        return found

    def _tell_launchers_topic_lost(
        self, waiting: list[tuple[_ForkTaskRecord, TelegramRoute]]
    ) -> set[tuple[str, str]]:
        """obs-123: a child stopped because its topic is gone tells the agent that launched it.

        Before, the child was stopped and only senders of unread messages got a
        bounce, so a launcher waiting on the result never heard anything.
        Returns the (team, agent) identities told (their bounce-back is skipped).
        """
        told: set[tuple[str, str]] = set()
        seen: set[TelegramRoute] = set()
        for record, launcher in waiting:
            if launcher in seen:
                continue
            seen.add(launcher)
            launcher_state = self._get_state(launcher, create=False)
            if launcher_state is None:
                continue
            view = _dc_replace(
                record,
                parent_route=launcher,
                status="failed",
                error="its Telegram topic was deleted or lost, so OBS stopped it; relaunch it if the work is still needed",
                tool_use_id=None,
                child_completion_message_id=None,
            )
            if not self._owed_callback_deliverable(view):
                continue
            if launcher_state.last_bot is None:
                launcher_state.last_bot = self._bot_for_state(launcher_state)
            try:
                launcher_state.hook_state.enqueue(self._build_fork_task_callback_payload(view))
                logger.warning(
                    "[topic_lost] told launcher task_id=%s launcher=%s", record.task_id, launcher
                )
            except Exception:
                logger.exception("Failed topic-lost notice task_id=%s launcher=%s", record.task_id, launcher)
                continue
            key = self._route_inbox_target_keys_by_route.get(launcher)
            launcher_task = self._fork_tasks_by_id.get(self._fork_task_by_child_route.get(launcher) or "")
            if key:
                told.add((key[0], key[1]))
            elif launcher_task is not None and launcher_task.team_name and launcher_task.agent_name:
                told.add((launcher_task.team_name.strip(), launcher_task.agent_name.strip()))
        return told

    def _build_fork_task_terminal_html(
        self,
        *,
        record: _ForkTaskRecord,
        parent_callback_link: str | None,
    ) -> str:
        task_prefix = "fork task" if record.is_fork else "agent task"
        lines = [f"{task_prefix} {html.escape(self._record_status_label(record))}"]
        if parent_callback_link:
            lines.append(
                f'returned to <a href="{html.escape(parent_callback_link)}">parent topic</a>'
            )
        return "\n".join(lines)

    def _coerce_timeout_ms(self, value: Any) -> int | None:
        # No timeout by default — agents run until they finish naturally.
        # timeout_ms is hidden from MCP schema; only set internally if needed.
        if value is None:
            return None
        parsed = max(int(value), 1)
        return parsed

    def _coerce_max_turns(self, value: Any) -> int | None:
        if value is None:
            return None
        parsed = int(value)
        return parsed if parsed > 0 else None

    # CACHE-PREFIX WARNING: picks the JSONL point a fork/recovery copies from; a
    # mid-message or in-flight target makes the forked history differ (M5).
    # A break is silent: no error, the API just re-bills the whole conversation.
    # Live check: scripts/cache_regression.py recovery recovery_multi parallel_fork (docs/cache-proxy-safety.md).
    def _resolve_fork_source(
        self,
        *,
        state: TelegramSessionState,
        reply_message_id: int | None = None,
    ) -> tuple[str | None, str | None, TelegramRoute, int | None]:
        source_binding = (
            self._message_map.get((state.route.chat_id, reply_message_id))
            if isinstance(reply_message_id, int)
            else None
        )
        if source_binding is not None:
            return (
                source_binding.session_id,
                source_binding.jsonl_uuid,
                source_binding.route,
                reply_message_id,
            )

        source_session_id = state.session_id
        source_uuid = self._session_heads.get(source_session_id or "")
        source_route = state.route
        if source_session_id and not source_uuid:
            # Tool callbacks can race slightly ahead of session-head bookkeeping.
            # Fall back to the latest safe persisted UUID for this session.
            safe_uuid, _health = self._resolve_safe_jsonl_target(
                session_id=source_session_id,
                preferred_uuid=None,
                purpose="missing_head",
            )
            if safe_uuid:
                source_uuid = safe_uuid
        located = (
            self._find_bound_message_id(
                session_id=source_session_id,
                jsonl_uuid=source_uuid,
                preferred_route=state.route,
            )
            if source_session_id and source_uuid
            else None
        )
        source_message_id = located[1] if located else None
        if source_session_id and source_uuid:
            resolved_uuid, resolved_route, resolved_message_id = self._resolve_persisted_fork_source(
                session_id=source_session_id,
                preferred_uuid=source_uuid,
                preferred_route=source_route,
            )
            if resolved_uuid != source_uuid:
                logger.info(
                    "[fork_source] falling back to persisted uuid route=%s session_id=%s head_uuid=%s persisted_uuid=%s",
                    state.route,
                    source_session_id,
                    source_uuid,
                    resolved_uuid,
                )
                source_uuid = resolved_uuid
                source_route = resolved_route
                source_message_id = resolved_message_id
        return source_session_id, source_uuid, source_route, source_message_id

    def _remember_verified_name(self, user_id, username) -> None:
        name = self._known_usernames[user_id] = (username or "").casefold()
        digest = hashlib.sha256(name.encode()).hexdigest() if name else None
        if self._verified_names.get(user_id) != digest:
            self._verified_names[user_id] = digest
            self._state_store._require_conn().execute(
                "INSERT OR REPLACE INTO telegram_human_names VALUES(?,?)", (user_id, digest),
            )

    def _schedule_name_refresh(self, chat: int | None = None) -> None:
        if not self._primary_bot or not self._enable_background_poller:
            return
        if self._name_refresh_task is not None and not self._name_refresh_task.done():
            return
        if time.monotonic() < self._name_refresh_after:
            return
        if chat is None:
            chat = next((r.chat_id for r in self._states_by_route if r.thread_id is not None), None)
        if chat is None:
            return
        self._name_refresh_after = time.monotonic() + 900
        self._name_refresh_task = asyncio.create_task(self._refresh_human_names(chat))

    async def _refresh_human_names(self, chat: int) -> None:
        bot = self._primary_bot
        for uid in self._config.direct_human_user_ids:
            if not self._is_authorized(uid):
                continue
            before = self._known_usernames.get(uid)
            try:
                await self._wait_for_chat_send_slot(chat, sender=bot, lifecycle=True)
                member = await bot.get_chat_member(chat_id=chat, user_id=uid)
                if member.user.id != uid or member.user.is_bot or before != self._known_usernames.get(uid):
                    continue
                # A person absent from the probed chat (Pati may not be in
                # every OBS chat) keeps the name learned elsewhere; never
                # forget a handle for absence, or it stops being defused.
                if member.user.username:
                    self._remember_verified_name(uid, member.user.username)
            except RetryAfter as exc:
                self._outbox.flood(self._outbox.sender_id(bot), exc.retry_after)
                self._name_refresh_after = time.monotonic() + 60
                return
            except Exception as exc:
                logger.warning("Mention identity refresh deferred error=%s", type(exc).__name__)
                self._name_refresh_after = time.monotonic() + 60

    async def _ensure_background_poller(self, bot: Any | None) -> None:
        if bot is not None:
            self._primary_bot = bot
            self._outbox.start()
            self._schedule_name_refresh()
        if not self._enable_background_poller:
            return
        try:
            from obs_agent.loop_monitor import ensure_loop_stall_monitor

            ensure_loop_stall_monitor()
        except Exception:
            logger.debug("[loop_stall] monitor start failed", exc_info=True)
        if self._background_task is None or self._background_task.done():
            self._background_task = asyncio.create_task(self._background_poller_loop())
        self._start_external_agents()
        if self._schedule_poller_task is None or self._schedule_poller_task.done():
            self._schedule_poller_task = asyncio.create_task(self._schedule_poller_loop())
        if (
            float(getattr(self._config, "claude_idle_evict_seconds", 0.0) or 0.0) > 0
            and (self._idle_evict_task is None or self._idle_evict_task.done())
        ):
            self._idle_evict_task = asyncio.create_task(self._idle_evict_loop())
        if _cli_hang_watchdog_seconds() > 0 and (self._cli_hang_task is None or self._cli_hang_task.done()):
            self._cli_hang_task = asyncio.create_task(self._cli_hang_watchdog_loop())
        if (
            self._control_server is None
            and (self._control_start_task is None or self._control_start_task.done())
            and (os.environ.get("OBS_CONTROL_DISABLE") or "").strip().lower() not in ("1", "true", "yes", "on")
        ):
            self._control_start_task = asyncio.create_task(self._start_control_server())

    async def _start_control_server(self) -> None:
        """Start the external control socket (vault-h667); a failure never affects the bot."""
        from obs_agent.control import ControlServer

        server = ControlServer(self._control_dispatch)
        try:
            await server.start()
        except Exception:
            logger.warning("external control channel failed to start", exc_info=True)
            return
        self._control_server = server
        logger.info("external control channel listening")

    def _control_agent_state(self, team_name: str, agent_name: str) -> TelegramSessionState | None:
        record = self._resolve_team_worker_record(team_name=team_name, agent_name=agent_name)
        if record is not None:
            state = self._get_state(record.child_route, create=False)
            if state is not None:
                return state
        return self._resolve_route_inbox_target(team_name=team_name, agent_name=agent_name)

    async def _control_idle_reset(self, args: dict[str, Any]) -> dict[str, Any]:
        """Reset exactly one quiet, over-budget route without cancelling its task handles."""
        from obs_agent.config import resolve_model_context
        from obs_agent.context_jsonl import find_session_jsonl
        from obs_agent.jsonl_health import _is_real_assistant, _parse_entry
        from obs_agent.jsonl_replay import _default_replay_target, has_terminal_completion, select_replay_entries

        team, agent = str(args["team_name"]).strip(), str(args["agent_name"]).strip()
        route = TelegramRoute(chat_id=args["chat_id"], thread_id=args["thread_id"])
        state = self._control_agent_state(team, agent)
        if state is None or state.route != route or self._state_inbox_projection(state, allow_jsonl_lookup=False) != (team, agent):
            return {"ok": False, "error": "target identity and route do not match"}
        lock = self._get_route_lock(route)
        if lock.locked():
            return {"ok": False, "error": "route is active or locked"}

        def inspect() -> dict[str, Any]:
            if self._control_agent_state(team, agent) is not state or self._state_inbox_projection(state, allow_jsonl_lookup=False) != (team, agent):
                return {"ok": False, "error": "target binding changed"}
            hook = state.hook_state
            task = self._background_delivery_tasks.get(route)
            if (state.busy or hook.execution_active or hook.schedule_run_active or state.inflight_user_text
                or state.active_runner is not None or state.pending_messages or state.held_notices
                or state.child_held_notices or state.inbox_wake_pending or hook.post_stop_messages
                or not hook.message_queue.empty() or any(not t.done() for t in hook.background_tasks)
                or self._pending_inbound_message_ids_by_route.get(route) or (task is not None and not task.done())
                or route in self._pending_resume_entries or route in self._superseded_resume_entries
                or route in self._route_limit_resume_at or route in self._route_limit_resume_inflight
                or hook.stop_latched_at is not None or hook.stop_requested_at is not None
                or hook.interrupt_flag or hook.interrupt_requested or hook.pause_queue_delivery
                or not hook.status_queue.empty() or _cli_has_child_processes(state)):
                return {"ok": False, "error": "route has active or queued work"}
            active = self._active_fork_task_ids()
            if any((r.parent_route == route or r.child_route == route) and self._is_fork_task_running(r, active_task_ids=active)
                   for r in self._fork_tasks_by_id.values()):
                return {"ok": False, "error": "route has an active task handle"}
            owners = [r for r in self._fork_tasks_by_id.values() if r.child_route == route]
            if len(owners) > 1:
                return {"ok": False, "error": "route has ambiguous historical task ownership"}
            if owners:
                owner = owners[0]
                key = self._team_worker_key(owner.team_name, owner.agent_name)
                if key != (team, agent) or self._team_worker_records.get(key) != owner.task_id or owner.child_session_id != state.session_id:
                    return {"ok": False, "error": "route task ownership cannot be proven"}
            session = state.session_id
            head = self._session_heads.get(session or "")
            if not session or not head:
                return {"ok": False, "error": "session or current head unavailable"}
            if args.get("apply") and (session != args.get("expected_session") or head != args.get("expected_head")):
                return {"ok": False, "error": "session or head changed since inspection"}
            path = find_session_jsonl(session_id=session, cwd=self._config.vault_path)
            try:
                if path is None:
                    raise ValueError("missing session")
                before = path.stat()
                entries = []
                payloads = {}
                with path.open("r", encoding="utf-8") as source:
                    for raw in source:
                        if not raw.strip():
                            continue
                        entry = json.loads(raw)
                        if not isinstance(entry, dict):
                            raise ValueError("invalid entry")
                        uid = entry.get("uuid")
                        if uid:
                            signature = (entry.get("type"), entry.get("sessionId"), entry.get("isSidechain"), entry.get("message"))
                            if uid in payloads and payloads[uid] != signature:
                                return {"ok": False, "error": "ambiguous duplicate session row"}
                            payloads[uid] = signature
                        entries.append((entry, raw))
                effective = {entry.get("uuid"): entry for entry, _ in entries if entry.get("uuid")}
                if _default_replay_target(effective) != head:
                    return {"ok": False, "error": "persisted head differs from resume target"}
                recovered_error = False
                try:
                    selected = select_replay_entries(entries, target_uuid=head)
                except ValueError as exc:
                    if str(exc) != "Selected replay contains a synthetic API-error row":
                        raise
                    # The strict selector has already checked ancestry, branch ambiguity,
                    # and tool-round completeness before reporting synthetic rows.
                    selected = select_replay_entries(entries, target_uuid=head, require_complete=False)
                    recovered_error = True
                head_entry = effective[head]
                parsed_head = _parse_entry(0, json.dumps(head_entry))
                if (head_entry.get("sessionId") != session or parsed_head is None
                    or not _is_real_assistant(parsed_head)):
                    raise ValueError("head is not a same-session real assistant")
                assistants = [entry for entry, _ in selected if entry.get("type") == "assistant"]
                message = head_entry.get("message")
                if not isinstance(message, dict) or not message.get("id") or not assistants or assistants[-1].get("message", {}).get("id") != message["id"]:
                    raise ValueError("ambiguous latest message")
                if message.get("error") or message.get("stop_reason") == "refusal":
                    raise ValueError("latest answer is an error or refusal")
                if recovered_error:
                    ancestry = set()
                    cursor = head
                    while cursor:
                        if cursor in ancestry or cursor not in effective:
                            raise ValueError("invalid head ancestry")
                        ancestry.add(cursor)
                        cursor = effective[cursor].get("parentUuid")
                    for entry, _ in selected:
                        msg = entry.get("message", {})
                        if entry.get("isApiErrorMessage") or msg.get("model") == "<synthetic>":
                            if (entry.get("uuid") == head or entry.get("uuid") not in ancestry
                                or entry.get("type") != "assistant" or msg.get("role") != "assistant"
                                or any(isinstance(block, dict) and block.get("type") == "tool_use"
                                       for block in msg.get("content", []) or [])):
                                raise ValueError("synthetic row is not a recovered ancestor")
                    group = [entry for entry in assistants if entry.get("message", {}).get("id") == message["id"]]
                    if any(entry.get("isApiErrorMessage") or entry.get("message", {}).get("model") == "<synthetic>"
                           for entry in group):
                        raise ValueError("synthetic latest message group")
                    if (message.get("stop_reason") not in ("end_turn", "stop_sequence", "max_tokens")
                        and not has_terminal_completion(group)):
                        raise ValueError("latest real answer is not confirmed complete")
                usage = message.get("usage")
                if not isinstance(usage, dict):
                    raise ValueError("missing latest usage")
                fields = ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens")
                values = [usage.get(k, 0) for k in fields]
                if any(type(v) is not int or v < 0 for v in values) or not sum(values):
                    raise ValueError("invalid latest usage")
                for entry in assistants:
                    other = entry.get("message", {})
                    if other.get("id") != message["id"] or not isinstance(other.get("usage"), dict):
                        continue
                    observed = [other["usage"].get(k, 0) for k in fields]
                    if any(type(v) is not int or v < 0 for v in observed) or (sum(observed) and observed != values):
                        raise ValueError("conflicting latest usage")
                used = sum(values)
                after = path.stat()
            except (OSError, ValueError, KeyError, TypeError, AttributeError, UnicodeError, RecursionError):
                return {"ok": False, "error": "current branch usage unavailable or ambiguous"}
            if (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns) != (after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns):
                return {"ok": False, "error": "session changed during inspection"}
            revision = f"{after.st_dev:x}-{after.st_ino:x}-{after.st_size:x}-{after.st_mtime_ns:x}"
            if args.get("apply") and revision != args.get("expected_revision"):
                return {"ok": False, "error": "session changed since inspection"}
            budget = resolve_model_context(state.session_manager.effective_model, default_context_tokens=self._config.context_window_estimate_tokens).context_tokens
            result = {"ok": True, "session": session, "head": head, "revision": revision, "used_tokens": used, "budget_tokens": budget, "eligible": used >= budget}
            if used < budget:
                return {**result, "ok": False, "error": "session is below its configured budget"}
            return result

        async with lock:
            result = inspect()
            if not result.get("ok") or not args.get("apply"):
                return result
            await state.session_manager.disconnect()
            if args.get("apply"):
                result = inspect()
                if not result.get("ok"):
                    return result
                self._r38_note_session(state)
                store = self._r38_store()
                mode = self._r38_mode(route)
                if store.degraded:
                    return {"ok": False, "error": "privacy state unavailable"}
                if mode is not None:
                    try:
                        marks = json.loads(store.marks_path.read_text(encoding="utf-8"))
                        route_mode = marks[store.route_key(route.chat_id, route.thread_id)]["mode"]
                        session_mode = marks[store.session_key(state.session_id)]["mode"]
                        if _r38.stricter(route_mode, mode) != route_mode or _r38.stricter(session_mode, mode) != session_mode:
                            raise ValueError("privacy mark missing")
                    except (OSError, ValueError, KeyError, TypeError):
                        return {"ok": False, "error": "privacy state not durable"}
                records = [r for r in self._fork_tasks_by_id.values() if r.child_route == route]
                old_sessions = [(r, r.child_session_id) for r in records]
                old_session = state.session_id
                old_activity = state.session_manager.last_activity
                old_idle_reset_pending = state.idle_reset_pending
                state.session_manager.reset()
                state.idle_reset_pending = True
                try:
                    with self._state_store.transaction():
                        for record in records:
                            record.child_session_id = ""
                            self._persist_task_handle_record(record)
                            key = self._team_worker_key(record.team_name, record.agent_name)
                            if key is not None and self._team_worker_records.get(key) == record.task_id:
                                self._persist_team_worker_record(record)
                        self._state_store.delete_message_bindings_for_route(chat_id=route.chat_id, thread_id=route.thread_id)
                        self._state_store.delete_system_messages_for_route(chat_id=route.chat_id, thread_id=route.thread_id)
                        self._persist_state_for_route(route)
                except Exception:
                    state.session_manager.set_session_id(old_session)
                    state.session_manager.last_activity = old_activity
                    state.idle_reset_pending = old_idle_reset_pending
                    for record, previous in old_sessions:
                        record.child_session_id = previous
                    return {"ok": False, "error": "reset persistence failed; session retained"}
                self._unbind_route_sessions(route)
                sdk_env = dict(state.hook_state.sdk_env_overrides)
                state.hook_state.reset()
                state.hook_state.sdk_env_overrides = sdk_env
                state.warning_sent = False
                for key, binding in list(self._message_map.items()):
                    if binding.route == route:
                        self._message_map.pop(key, None)
                        self._system_message_ids.discard(key)
                        self._system_message_routes.pop(key, None)
                for key, mapped in list(self._system_message_routes.items()):
                    if mapped == route:
                        self._system_message_ids.discard(key)
                        self._system_message_routes.pop(key, None)
                return {**result, "reset": True}

    def _control_tools(self, *, hook_state: HookState, session_id: str | None) -> dict[str, Any]:
        """The agent tool handlers, so external actions take the exact agent code paths."""
        from obs_agent.tools import create_obs_tools

        tools = create_obs_tools(self._config, lambda: session_id, hook_state=hook_state, return_tools=True)
        return {tool.name: tool.handler for tool in tools}

    async def _control_dispatch(self, op: str, caller: str, args: dict[str, Any]) -> dict[str, Any]:
        from obs_agent.control import tool_result_to_control

        label = f"external:{caller}"
        # obs-76.3: obs-agentctl forwards the calling agent's identity; a recording-marked
        # agent's control calls get the same R38 gate as its tools.
        launch_idempotency_key = str(args.pop("_idempotency_key", "") or "").strip()
        caller_team = str(args.pop("_caller_team", "") or "").strip()
        caller_agent = str(args.pop("_caller_agent", "") or "").strip()
        caller_state = self._control_agent_state(caller_team, caller_agent) if caller_team and caller_agent else None
        caller_r38 = self._r38_mode(caller_state.route) if caller_state is not None else None
        if caller_r38 is not None and op in ("launch", "new_tree"):
            return {"ok": False, "error": (
                "R38: this agent is marked as reading Daniel's recordings; launch children with AgentTask, "
                "which keeps them local and gated. Nothing was launched.")}
        if op == "message":
            hook_state = HookState()
            sentinel = TelegramRoute(chat_id=0, thread_id=None)
            hook_state.inbox_recipient_validator = self._make_inbox_recipient_validator(sentinel)
            hook_state.inbox_message_notifier = self._make_inbox_message_notifier(sentinel)
            if caller_state is not None:
                identity = self._state_inbox_projection(caller_state, allow_jsonl_lookup=False)
                if identity:
                    hook_state.sdk_env_overrides = {
                        "CLAUDE_CODE_TEAM_NAME": identity[0], "CLAUDE_CODE_AGENT_NAME": identity[1],
                    }
            if caller_r38 is not None:
                hook_state.inbox_content_gate = self._make_inbox_content_gate(caller_state.route)
            tools = self._control_tools(hook_state=hook_state, session_id=None)
            result = await tools["SendInboxMessage"]({
                "team_name": str(args["team_name"]).strip(),
                "recipient": str(args["recipient"]).strip(),
                "content": str(args["content"]),
                "summary": str(args.get("summary") or "").strip() or f"from {label}",
                "sender": label,
                "allow_cold_wake": bool(args.get("allow_cold_wake")),
            })
            return tool_result_to_control(result)
        if op == "idle_reset":
            return await self._control_idle_reset(args)
        if op == "stop":
            return await self._control_stop_child(args)
        if op == "launch":
            parent = self._control_agent_state(str(args["parent_team"]).strip(), str(args["parent_agent"]).strip())
            if parent is None:
                return {"ok": False, "error": "parent agent has no current route binding"}
            if parent.last_bot is None:
                # vault-fipd: a parent restored from the store after a restart, with no
                # turn since, has no last_bot; the launch path needs one to open the
                # child's topic. Use the bot any other send to that route would use.
                parent.last_bot = self._bot_for_state(parent)
                if parent.last_bot is None:
                    return {"ok": False, "error": "no Telegram bot is available to open the child's topic"}
            fork = bool(args.get("fork", True))
            allow_cold_wake = bool(args.get("allow_cold_wake"))
            if fork and not args.get("session_source") and not allow_cold_wake:
                # Forking the parent's head re-reads its whole context, like a wake (vault-vokl).
                readiness = self._state_cache_readiness(state=parent, session_id=parent.session_id)
                if readiness is not None and readiness.cold:
                    return {
                        "ok": False,
                        "cold": True,
                        "error": _cache_readiness.cold_warning(
                            readiness, action="fork of", target=str(args["parent_agent"])
                        ),
                    }
            parent_hooks = parent.hook_state
            hook_state = HookState()
            hook_state.session_id = parent.session_id
            hook_state.pending_obs_bootstrap_xml = parent_hooks.pending_obs_bootstrap_xml
            hook_state.sdk_env_overrides = dict(parent_hooks.sdk_env_overrides)
            hook_state.fork_task_launcher = self._make_fork_task_launcher(parent.route)
            hook_state.launch_names_private = parent_hooks.launch_names_private
            prompt = str(args.get("prompt") or "")
            payload: dict[str, Any] = {
                "display_name": str(args["display_name"]),
                "prompt": f"[external trigger: {caller}]\n{prompt}".rstrip(),
                "fork": fork,
                "allow_cold_wake": allow_cold_wake,
            }
            for key in ("prompt_file", "model", "effort", "hooks", "session_source"):
                if args.get(key):
                    payload[key] = args[key]
            if launch_idempotency_key:  # vault-6dmhk.1: the key the admission hook logged
                payload["launch_idempotency_key"] = launch_idempotency_key
            if args.get("notify_parent_on_completion") is not None:  # obs-119
                payload["notify_parent_on_completion"] = args["notify_parent_on_completion"]
            tools = self._control_tools(hook_state=hook_state, session_id=parent.session_id)
            return tool_result_to_control(await tools["AgentTask"](payload))
        if op == "new_tree":
            return await self._control_new_tree(caller=caller, args=args)
        if op in ("agent_tools", "agent_tool"):
            return await self._control_agent_tool(op, args)
        return {"ok": False, "error": f"unsupported op {op}"}

    async def _control_agent_tool(self, op: str, args: dict[str, Any]) -> dict[str, Any]:
        """An Antigravity agent's OBS tools (ops-826.4): its tool server calls the agent's own
        handlers, bound to the agent's own route state, so sender identity, lineage, guards and
        schedules behave exactly as for a Claude agent. The per-connection token OBS gave that
        agent's Antigravity process is required; it changes at every reconnect."""
        import hmac as _hmac
        from obs_agent.acp_client import ACP_OBS_TOOLS
        from obs_agent.agy_mcp import tool_json_schema

        state = self._control_agent_state(str(args["team_name"]).strip(), str(args["agent_name"]).strip())
        expected = getattr(state.hook_state, "acp_tool_token", None) if state is not None else None
        if not expected or not _hmac.compare_digest(str(args["agent_token"]), expected):
            return {"ok": False, "error": "this agent has no live Antigravity session with that token"}
        handlers = self._control_tool_objects(hook_state=state.hook_state, session_id=state.session_id)
        if op == "agent_tools":
            return {"ok": True, "tools": [
                {"name": t.name, "description": t.description, "inputSchema": tool_json_schema(t.input_schema)}
                for t in handlers.values() if t.name in ACP_OBS_TOOLS]}
        name = str(args["tool"]).strip()
        if name not in ACP_OBS_TOOLS or name not in handlers:
            return {"ok": False, "error": f"tool {name!r} is not offered to Antigravity agents"}
        tool_input = args.get("input") or {}
        if not isinstance(tool_input, dict):
            return {"ok": False, "error": "tool input must be an object"}
        if name == "AgentTask":
            if tool_input.get("fork") in (True, "true", "True") and not tool_input.get("session_source"):
                return {"ok": False, "error": "an Antigravity conversation cannot be forked; use fork=false"}
            tool_input = {**tool_input, "fork": tool_input.get("fork", False)}
        try:
            result = await handlers[name].handler(tool_input)
        except Exception as exc:  # a tool's own failure goes back to the model, not the bot
            return {"ok": False, "error": f"{name} failed: {type(exc).__name__}: {exc}"}
        return {"ok": not bool(result.get("is_error") or result.get("isError")), "content": result.get("content") or []}

    def _control_tool_objects(self, *, hook_state: HookState, session_id: str | None) -> dict[str, Any]:
        from obs_agent.tools import create_obs_tools

        tools = create_obs_tools(self._config, lambda: session_id, hook_state=hook_state, return_tools=True)
        return {tool.name: tool for tool in tools}

    async def _control_stop_child(self, args: dict[str, Any]) -> dict[str, Any]:
        """Stop one pinned child generation without waking a model; retain cleanup evidence."""
        from obs_agent.control import control_dir, tool_result_to_control

        parent = self._control_agent_state(str(args["parent_team"]).strip(), str(args["parent_agent"]).strip())
        if parent is None:
            return {"ok": False, "error": "parent agent has no current route binding"}
        task_id = str(args["expected_task_id"])
        raw_generation = args["expected_launch_parent_message_id"]
        # obs-54: runs whose parent notice never reached Telegram get a negative
        # synthetic generation (_run_generation). Records written before that, or
        # by other paths, may still hold None; obs-agentctl and the rounds watchdog
        # spell it "None". It matches only a record whose generation is None.
        generation = (
            None if raw_generation is None or str(raw_generation).strip() in ("None", "null")
            else int(raw_generation)
        )
        key = hashlib.sha256(json.dumps([args["parent_team"], args["parent_agent"], task_id, generation]).encode()).hexdigest()
        locks = self.__dict__.setdefault("_control_stop_locks", {})
        async with locks.setdefault(key, asyncio.Lock()):
            record = self._resolve_task_lookup(route=parent.route, task_id=task_id, team_name=None, agent_name=None)
            if (record is None or record.parent_route != parent.route
                    or record.team_name != args["team_name"] or record.agent_name != args["agent_name"]):
                return {"ok": False, "error": "stop target does not match the recorded direct child of this parent"}
            # Owed maintenance wakes keep the original PARENT launch binding even while
            # their session/child-message/callback flags change. Explicit resume replaces
            # that binding; unrelated inbox turns reparent the record to its own route.
            if record.launch_parent_message_id != generation:
                return {"ok": False, "error": "stop generation mismatch; the old timer does not own this turn"}
            child = self._get_state(record.child_route, create=False)
            def capture_current():
                client = child.session_manager._client if child is not None else None
                pid = getattr(getattr(client, "_transport", None), "_process", None)
                pid = getattr(pid, "pid", None)
                error = None
                try:
                    owned = _maint.capture_process_tree(pid) if _is_killable_cli_pid(pid) else {}
                except (OSError, ValueError) as exc:
                    owned, error = {}, type(exc).__name__
                active = child is not None and bool(child.busy or child.hook_state.execution_active)
                return {"root_pid": pid, "owned": owned, "capture_error": error,
                        "capture_known": error is None and (bool(owned) or
                            (child is not None and not active and record.terminal_request != "stopped"))}

            path = control_dir() / f"stop-{key}.json"
            try:
                receipt = json.loads(path.read_text())
            except FileNotFoundError:
                receipt = {"task_id": task_id, "launch_parent_message_id": generation,
                           **capture_current(), "intent_at": time.time(), "stop_requested_at": None}

            def persist():
                path.parent.mkdir(parents=True, exist_ok=True)
                tmp = path.with_suffix(".tmp")
                tmp.write_text(json.dumps(receipt))
                tmp.replace(path)

            # A crash between intent and callback is retried; a confirmed native stop is not
            # repeated (relatching it would restart the existing escalation grace).
            persist()
            if not args.get("observe_only"):
                latch = child.hook_state.stop_latched_at if child is not None else None
                # A confirmed stop is not repeated against an agent woken since (vault-cik3a).
                if receipt["stop_requested_at"] is None and record.terminal_request != "stopped" and latch is None:
                    callbacks = self.__dict__.setdefault("_control_stop_callbacks", {})
                    callback = callbacks.get(key)
                    if callback is None:
                        async def stop_current_generation():
                            current = self._resolve_task_lookup(route=parent.route, task_id=task_id, team_name=None, agent_name=None)
                            if (current is not record or current.parent_route != parent.route
                                    or current.launch_parent_message_id != generation
                                    or current.team_name != args["team_name"] or current.agent_name != args["agent_name"]):
                                return self._task_lookup_error_result("stop generation changed before native dispatch")
                            # No yield between generation validation, latest ownership capture,
                            # durable merge and the native callback's latch. A pre-stop intent
                            # may have survived maintenance onto another CLI of this SAME item.
                            fresh = capture_current()
                            history = receipt.setdefault("ownership_snapshots", [{
                                "at": receipt["intent_at"], "root_pid": receipt["root_pid"],
                                "owned": dict(receipt["owned"]), "capture_known": receipt["capture_known"],
                                "capture_error": receipt.get("capture_error")}])
                            history.append({"at": time.time(), **fresh})
                            merged = {int(pid): int(start) for pid, start in receipt["owned"].items()}
                            for pid, start in fresh["owned"].items():
                                if pid in merged and merged[pid] != start:
                                    receipt.setdefault("retired_owned_identities", []).append([pid, merged[pid]])
                                merged[pid] = start
                            receipt["owned"] = merged
                            receipt["root_pid"] = fresh["root_pid"]
                            receipt["capture_known"] = receipt["capture_known"] and fresh["capture_known"]
                            receipt["capture_error"] = receipt.get("capture_error") or fresh["capture_error"]
                            receipt["dispatch_at"] = time.time()
                            persist()
                            return await self._make_fork_task_stopper(parent.route)({"task_id": task_id})
                        callback = asyncio.create_task(stop_current_generation())
                        callbacks[key] = callback
                    # The native callback latches before its first interrupt await. Preserve
                    # that callback if a slow CLI cannot acknowledge promptly; don't let IPC
                    # monopolize the deterministic watchdog or restart the escalation grace.
                    try:
                        result = tool_result_to_control(await asyncio.wait_for(asyncio.shield(callback), 1.0))
                    except TimeoutError:
                        result = {"ok": True, "pending": True}
                    if not result["ok"]:
                        return result
                    latch = child.hook_state.stop_latched_at if child is not None else None
                if receipt["stop_requested_at"] is None:
                    receipt["stop_requested_at"] = latch or receipt.get("dispatch_at") or receipt["intent_at"]
                    receipt["request_timestamp_basis"] = "native_latch" if latch else "dispatch_or_intent_lower_bound_native_time_unknown"
                    receipt["acknowledged_at"] = time.time()
                    persist()
            active = child is not None and bool(child.busy or child.hook_state.execution_active)
            survivors = [int(pid) for pid, start in receipt["owned"].items()
                         if (active or int(pid) != receipt["root_pid"])
                         and _maint.process_identity_matches(int(pid), int(start))]
            cleanup = receipt["capture_known"] and not active and not survivors and record.status in {"stopped", "failed", "completed"}
            receipt.update(cleanup_complete=cleanup, observed_at=time.time(), survivors=survivors, route_active=active,
                           native_status=record.status, native_completed_at=record.completed_at)
            persist()
            return {"ok": True, "text": "stopped and cleanup observed" if cleanup else "stop requested; cleanup pending",
                    "result": receipt}

    async def _control_new_tree(self, *, caller: str, args: dict[str, Any]) -> dict[str, Any]:
        prompt_file = str(args.get("prompt_file") or "").strip() or None
        prompt_file_content: str | None = None
        if prompt_file:
            try:
                prompt_file_content = self._read_vault_prompt_file(prompt_file)
            except Exception as exc:
                return {"ok": False, "error": f"cannot read prompt_file: {exc}"}
        hooks = args.get("hooks")
        if isinstance(hooks, str) and hooks.strip():
            try:
                hooks = json.loads(hooks)
            except json.JSONDecodeError as exc:
                return {"ok": False, "error": f"hooks must be a JSON object: {exc}"}
        env = args.get("env")
        if isinstance(env, str) and env.strip():
            try:
                env = json.loads(env)
            except json.JSONDecodeError as exc:
                return {"ok": False, "error": f"env must be a JSON object: {exc}"}
        if isinstance(env, dict) and _r38.ENV_MARKER in env:
            # obs-76.3: a new root has no parent for the gate to protect; readers are AgentTask children.
            return {"ok": False, "error": (
                f"R38: {_r38.ENV_MARKER} is not supported on a new tree; launch the reader with AgentTask "
                "from a parent instead. Nothing was launched.")}
        chat = args.get("chat")
        if chat is None:
            chat = args.get("chat_id")
        origin: dict[str, Any] = {"kind": "external", "caller": caller}
        trigger = f"external trigger: {caller}"
        # An agent launching through a fork names itself so the tree can report back (ops-61).
        origin_team = str(args.get("origin_team") or "").strip() or None
        origin_agent = str(args.get("origin_agent") or "").strip() or None
        if origin_team and origin_agent:
            origin.update(kind="agent", origin_team=origin_team, origin_agent=origin_agent)
            trigger = (
                f"new tree launched by {origin_agent} (team {origin_team}); report completion to it "
                f"with SendInboxMessage team_name={origin_team}"
            )
        return await self._create_new_tree(
            trigger_label=trigger,
            notice_text=f"new tree started by {origin_agent or 'external:' + caller}",
            chat=chat,
            title=str(args["title"]),
            prompt=str(args.get("prompt") or ""),
            prompt_file=prompt_file,
            prompt_file_content=prompt_file_content,
            hooks=hooks or None,
            model=str(args.get("model") or "").strip() or None,
            effort=str(args.get("effort") or "").strip() or None,
            env=env or None,
            origin=origin,
        )

    def _read_vault_prompt_file(self, prompt_file: str) -> str:
        file_path = Path(prompt_file)
        if prompt_file.startswith("~"):
            file_path = file_path.expanduser()
        elif not file_path.is_absolute():
            file_path = self._config.vault_path / file_path
        return file_path.read_text(encoding="utf-8").strip()

    def _known_forum_chat_ids(self) -> set[int]:
        return {route.chat_id for route in self._states_by_route if route.thread_id is not None}

    def _record_tree_origin(self, *, team_name: str | None, origin: dict[str, Any]) -> None:
        """Remember who launched a new root tree, beside its team config (ops-61 provenance).

        The launcher is not the tree's lineage parent: report-back and attribution read this
        record instead. Best effort: a write failure never fails the launch.
        """
        normalized = (team_name or "").strip()
        if not normalized:
            return
        try:
            team_dir = Path.home() / ".claude" / "teams" / normalized
            team_dir.mkdir(parents=True, exist_ok=True)
            record = {**origin, "recorded_at": datetime.now(timezone.utc).isoformat()}
            (team_dir / "origin.json").write_text(json.dumps(record, ensure_ascii=True, indent=2), encoding="utf-8")
        except Exception:
            logger.warning("Failed recording tree origin team=%s", normalized, exc_info=True)

    # CACHE-PREFIX NOTE: a new tree is a fresh root session (no copied history), so nothing is
    # shared with the launcher's cache. The launch only sets the root's model/effort/env/hooks
    # before its first turn, as a fresh AgentTask child does.
    async def _create_new_tree(
        self,
        *,
        trigger_label: str,
        notice_text: str,
        chat: Any,
        title: str,
        prompt: str,
        prompt_file: str | None = None,
        prompt_file_content: str | None = None,
        hooks: dict[str, str] | None = None,
        model: str | None = None,
        effort: str | None = None,
        env: dict[str, str] | None = None,
        origin: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Create a new root tree as a new topic in an EXISTING group chat (vault-h667, ops-61).

        Never creates a chat. Returns chat_id, thread_id, link and the new root's
        root_team_key/agent_name (ops-1.11.6).
        """
        from obs_agent import chat_registry

        bot = self._primary_bot
        if bot is None:
            return {"ok": False, "error": "bot is not connected yet"}
        resolution = chat_registry.resolve_chat(
            chat,
            known_chat_ids=self._known_forum_chat_ids(),
            entries=chat_registry.load_registry(chat_registry.registry_path(self._config.vault_path)),
        )
        if resolution.chat_id is None:
            return {"ok": False, "error": resolution.error or "no chat resolved"}
        chat_id = resolution.chat_id
        title = title.strip()[:120]
        if not title:
            return {"ok": False, "error": "title is required"}
        if not prompt.strip() and not prompt_file_content:
            return {"ok": False, "error": "prompt or prompt_file is required"}
        if hooks is not None:
            if not isinstance(hooks, dict) or not all(
                isinstance(spec, str) and "::" in spec for spec in hooks.values()
            ):
                return {"ok": False, "error": "hooks must map event names to 'file_path::function_name'"}
            from obs_agent.tools import _resolve_hook_spec_path

            try:
                # obs-54: validation runs Git subprocesses; keep them off the event loop.
                hooks = {
                    str(event): await asyncio.to_thread(_resolve_hook_spec_path, spec, self._config.vault_path)
                    for event, spec in hooks.items()
                }
            except ValueError as exc:
                return {"ok": False, "error": str(exc)}
        if env is not None and not isinstance(env, dict):
            return {"ok": False, "error": "env must be a JSON object"}
        resolved_model: str | None = None
        if model and model.lower() not in ("inherit", "source"):
            resolved_model = resolve_model(model)
            from obs_agent.spark import check_spark_available, is_spark_model

            if is_spark_model(resolved_model):
                try:
                    await asyncio.to_thread(
                        check_spark_available, resolved_model, parse_context_suffix(resolved_model)[1]
                    )
                except Exception as exc:
                    return {"ok": False, "error": str(exc)}
        selected_effort: str | None = None
        if effort and effort.lower() != "inherit":
            from obs_agent.effort import normalize_effort

            try:
                selected_effort = normalize_effort(effort)
            except ValueError as exc:
                return {"ok": False, "error": str(exc)}
        topic = await self._enqueue_create_topic(
            route=TelegramRoute(chat_id=int(chat_id), thread_id=None),
            topic_name=title,
            fallback_bot=bot,
            priority=_PRIORITY_SYSTEM,
        )
        thread_id = getattr(topic, "message_thread_id", None)
        if not isinstance(thread_id, int):
            return {"ok": False, "error": "create_forum_topic returned no message_thread_id"}
        route = TelegramRoute(chat_id=int(chat_id), thread_id=thread_id)
        # Explicit hooks replace the default new-chat hooks; none given keeps the defaults.
        state = self._get_state(route, topic_title=title, apply_default_new_chat_hooks=hooks is None)
        assert state is not None
        state.last_bot = bot
        self._set_topic_metadata(route=route, title=title, icon_custom_emoji_id=None)
        if hooks is not None:
            state.session_manager.user_hooks = hooks
        if resolved_model:
            state.session_manager.model_override = model_request(model)
        if selected_effort:
            state.session_manager.effort_override = selected_effort
        bootstrap_xml = self._prime_obs_bootstrap(state, lineage=(title,), origin="new_trunk", is_fork=False)
        if env:
            extra_env = {str(k): str(v) for k, v in env.items()}
            state.session_manager.set_sdk_env_overrides({**state.session_manager.sdk_env_overrides, **extra_env})
            state.session_manager.explicit_env_overrides = extra_env
        root_team_key: str | None = None
        root_agent_name: str | None = None
        try:
            bootstrap = parse_obs_bootstrap_xml(bootstrap_xml)
            root_team_key = bootstrap.root_team_key
            root_agent_name = bootstrap.agent_name
        except Exception:
            logger.debug("new tree bootstrap parse failed route=%s", route, exc_info=True)
        if origin:
            self._record_tree_origin(team_name=root_team_key, origin=origin)
        self._persist_state_for_route(route)
        body = self._compose_prompt_file_context(
            prompt=prompt.strip(), prompt_file=prompt_file, prompt_file_content=prompt_file_content,
        )
        text = f"[{trigger_label}]\n{body}"
        notice = await self._send_system_message(
            route=route, bot=bot, text=notice_text, disable_notification=True,
        )
        notice_id = self._sent_message_id(notice) if notice is not None else None
        task = asyncio.create_task(self._run_and_send(
            state=state, user_text=text, bot=bot,
            trigger_message=QueuedMessage(text=text, telegram_message_id=notice_id),
        ))
        self._detached_wake_tasks.add(task)
        task.add_done_callback(self._on_detached_wake_done)
        link = self._build_message_link(route, thread_id)
        chat_name = resolution.entry.name if resolution.entry is not None else None
        return {
            "ok": True,
            "text": (
                f"new tree '{title}' started in chat {chat_name or chat_id}: {link or thread_id}"
                f"{f' (in notes and files: {self._notes_link(link)})' if link else ''}"
                f" (root_team_key={root_team_key}, agent_name={root_agent_name})"
            ),
            "result": {
                "chat_id": int(chat_id),
                "chat_name": chat_name,
                "thread_id": thread_id,
                "link": link,
                "link_for_notes": self._notes_link(link) if link else None,
                "root_team_key": root_team_key,
                "team_name": root_team_key,
                "agent_name": root_agent_name,
            },
        }

    async def _idle_evict_loop(self, interval: float = 60.0) -> None:
        """Periodic idle-CLI sweep so eviction does not wait for a fork completion."""
        while True:
            await asyncio.sleep(interval)
            try:
                await self._prune_idle_claude_processes()
            except Exception:
                logger.warning("Claude idle process eviction sweep failed", exc_info=True)

    async def _cli_hang_watchdog_loop(self, interval: float = 60.0) -> None:
        while True:
            await asyncio.sleep(interval)
            try:
                await self._cli_hang_sweep()
            except Exception:
                logger.warning("[cli_hang_watchdog] sweep failed", exc_info=True)

    def _schedule_stall_update(self, route, *, show=None):
        """One Telegram task per stalled route. A sweep never waits for a slot."""
        old = self._stall_updates.get(route)
        if old is not None and not old.done():
            if show is not None or old.get_name() == "stall-clear":
                return
            old.cancel()
        if show is None and self._stall_marker(route) is None:
            return

        async def update():
            try:
                if show is None:
                    await self._clear_route_stall(route)
                else:
                    state, stalled, mtime = show
                    await self._show_route_stall(state, stalled=stalled, mtime=mtime)
            except Exception:
                logger.warning("Stall marker update failed route=%s", route, exc_info=True)
            finally:
                if self._stall_updates.get(route) is asyncio.current_task():
                    del self._stall_updates[route]

        self._stall_updates[route] = asyncio.create_task(
            update(), name="stall-clear" if show is None else "stall-show"
        )

    async def _cli_hang_sweep(self, *, now: float | None = None, read_cpu=None, read_rchar=None) -> int:
        """Kill a running turn's Claude CLI that spins without making progress.

        Seen 2026-10-12/13: a CLI stopped emitting output mid-turn while burning
        a full core (21 h on topic 83366, holding the route busy so every later
        message queued forever). A CLI that waits on the API, a tool subprocess
        or a hook uses almost no CPU itself, so "own CPU >= 80% of a core and the
        session JSONL unchanged for the whole window" only matches a hang.

        The kill goes through the normal CLI-exit path: the runner reconnects
        with ``resume`` and asks the model to continue. A second hang of the
        same route within 3 h ends the turn instead and says so in the topic.
        Long no-output stretches are also logged as ``[cli_stall]`` (no action)
        so stalls that are not CPU spins are visible next time.

        vault-rcbrn: a reply is written to the JSONL only when it ends, so a long
        local reply looked like a stall. While the CLI is still reading bytes
        (the model stream, which the local proxy keeps alive with pings, or tool
        output) the topic is not marked stalled and the parent is not told; only
        a stretch with no JSONL write AND nothing read counts. The CPU-spin kill
        above is unchanged.
        """
        threshold = _cli_hang_watchdog_seconds()
        if threshold <= 0:
            return 0
        now = time.time() if now is None else now
        if read_rchar is None:
            # Injected CPU readers are tests with made-up pids: never read a real process.
            read_rchar = _read_proc_rchar if read_cpu is None else (lambda pid: None)
        read_cpu = read_cpu or _read_proc_cpu_seconds
        live: set[tuple[TelegramRoute, int]] = set()
        killed = 0
        for route, state in list(self._states_by_route.items()):
            marker = self._stall_marker(route)
            active = state.busy or state.hook_state.execution_active
            if marker is not None and (
                marker["clearing"] or not active or marker["session_id"] != state.session_id
                or marker["mtime"] != self._session_jsonl_mtime(state.session_id)
            ):
                self._schedule_stall_update(route)
            if not active:
                continue
            client = state.session_manager._client
            process = getattr(getattr(client, "_transport", None), "_process", None)
            pid = getattr(process, "pid", None)
            if not _is_killable_cli_pid(pid) or getattr(process, "returncode", None) is not None:
                continue
            cpu = read_cpu(pid)
            if cpu is None:
                continue
            key = (route, pid)
            live.add(key)
            mtime = self._session_jsonl_mtime(state.session_id)
            rchar = read_rchar(pid)
            sample = self._cli_hang_samples.get(key)
            if sample is None or sample.get("mtime") != mtime:
                self._cli_hang_samples[key] = {"since": now, "cpu0": cpu, "mtime": mtime, "last_log": now,
                                               "rchar": rchar, "recv": now}
                if sample is not None:
                    self._schedule_stall_update(route)
                    record = self._stalled_child_record(route)
                    if record is not None:
                        record.stalled_since = None
                continue
            stalled = now - float(sample["since"] or now)
            busy = (cpu - float(sample["cpu0"] or 0.0)) / max(stalled, 1.0)
            previous = sample.get("rchar")
            if rchar is not None and previous is not None and rchar > previous:
                sample["recv"] = now
            if rchar is not None:
                sample["rchar"] = rchar
            quiet = now - float(sample.get("recv") or sample["since"] or now)
            if stalled >= 600 and now - float(sample["last_log"] or now) >= 600:
                sample["last_log"] = now
                logger.warning(
                    "[cli_stall] route=%s session_id=%s pid=%s no JSONL progress for %.0fs cpu=%.0f%% nothing read for %.0fs",
                    route, state.session_id, pid, stalled, busy * 100, quiet,
                )
            if stalled >= threshold and busy >= 0.8:
                self._cli_hang_samples.pop(key, None)
                self._schedule_stall_update(route)
                await self._kill_hung_cli(state, pid=pid, stalled=stalled, busy=busy, now=now)
                killed += 1
                continue
            notify_after = _cli_stall_notify_seconds()
            if notify_after > 0 and stalled >= notify_after and quiet < notify_after:
                # Still receiving: a long reply or tool output, not a stall.
                if sample.get("notified") or self._stall_marker(route) is not None:
                    sample.pop("notified", None)
                    self._schedule_stall_update(route)
                    record = self._stalled_child_record(route)
                    if record is not None:
                        record.stalled_since = None
                continue
            if notify_after > 0 and quiet >= notify_after:
                # obs-105: a quiet hang (tool or hook wait at ~0% CPU) is not
                # killed, but it must not pass for healthy work. Mark the child
                # stalled for discovery and tell its parent once per episode.
                record = self._stalled_child_record(route)
                if record is not None:
                    record.stalled_since = float(sample["since"] or now)
                if self._stall_marker(route) is None:
                    self._schedule_stall_update(route, show=(state, stalled, mtime))
                if not sample.get("notified"):
                    sample["notified"] = now
                    if record is not None:
                        await self._notify_parent_of_stall(record, stalled=stalled, busy=busy)
        for key in list(self._cli_hang_samples):
            if key not in live:
                self._cli_hang_samples.pop(key, None)
                state = self._states_by_route.get(key[0])
                if state is None or not (state.busy or state.hook_state.execution_active):
                    self._schedule_stall_update(key[0])
        return killed

    def _stalled_child_record(self, route: TelegramRoute) -> _ForkTaskRecord | None:
        task_id = self._fork_task_by_child_route.get(route)
        record = self._fork_tasks_by_id.get(task_id) if task_id else None
        if record is None or record.terminal_request:
            return None
        return record

    def _stall_marker(self, route: TelegramRoute):
        return self._state_store._require_conn().execute(
            "SELECT * FROM cli_stall_markers WHERE chat_id=? AND thread_id=?",
            (route.chat_id, route.thread_id or 0),
        ).fetchone()

    async def _show_route_stall(self, state: TelegramSessionState, *, stalled: float, mtime: float | None) -> None:
        bot = state.last_bot or self._bot_for_state(state)
        if bot is None or not (state.busy or state.hook_state.execution_active):
            return
        text = f"stalled: no progress for {int(stalled // 60)} min; message this agent to nudge it, or stop it"
        try:
            message_id = self._outbox.resolve(state.route, state.working_status_message_id)
            if message_id is not None:
                try:
                    await self._wait_for_chat_send_slot(state.route.chat_id, sender=bot)
                    await bot.edit_message_text(chat_id=state.route.chat_id, message_id=message_id,
                                                text=self._format_system_html(text), parse_mode=ParseMode.HTML)
                except RetryAfter as exc:
                    self._outbox.flood(self._outbox.sender_id(bot), exc.retry_after)
                    raise
                except BadRequest as exc:
                    error = str(exc).lower()
                    if "message is not modified" in error:
                        pass
                    elif "message to edit not found" in error or "message can't be edited" in error:
                        state.working_status_message_id = None
                        message_id = None
                    else:
                        raise
            if message_id is None:
                # The watchdog, unlike a runner, needs an editable confirmed ID.
                message = await self._send_plain_with_retry(route=state.route, bot=bot,
                    text=self._format_system_html(text), parse_mode=ParseMode.HTML,
                    disable_notification=True, max_attempts=1)
                message_id = self._sent_message_id(message)
                self._remember_system_message_id(route=state.route, message_id=message_id)
            if not isinstance(message_id, int):
                return
            self._state_store._require_conn().execute(
                "INSERT OR REPLACE INTO cli_stall_markers VALUES (?, ?, ?, ?, ?, 0)",
                (state.route.chat_id, state.route.thread_id or 0, message_id, state.session_id, mtime),
            )
            if not (state.busy or state.hook_state.execution_active):
                await self._clear_route_stall(state.route, defer_edit=True)
        except Exception:
            logger.warning("[cli_stall] topic stall marker failed route=%s", state.route, exc_info=True)

    async def _clear_route_stall(self, route: TelegramRoute, *, defer_edit: bool = False) -> None:
        task = self._stall_updates.get(route)
        if task and task is not asyncio.current_task() and task.get_name() == "stall-show":
            task.cancel()
        task_id = self._fork_task_by_child_route.get(route)
        record = self._fork_tasks_by_id.get(task_id) if task_id else None
        if record is not None:
            record.stalled_since = None
        marker = self._stall_marker(route)
        if marker is None:
            return
        conn = self._state_store._require_conn()
        conn.execute("UPDATE cli_stall_markers SET clearing=1 WHERE chat_id=? AND thread_id=?",
                     (route.chat_id, route.thread_id or 0))
        if defer_edit:
            return  # The watchdog picks up clearing=1 independently of the runner.
        state = self._states_by_route.get(route)
        if state is None:
            return
        bot = state.last_bot or self._bot_for_state(state)
        if bot is not None:
            text = "working" if state.busy or state.hook_state.execution_active else "turn ended"
            try:
                try:
                    await self._wait_for_chat_send_slot(route.chat_id, sender=bot)
                    await bot.edit_message_text(chat_id=route.chat_id, message_id=marker["message_id"],
                                                text=self._format_system_html(text), parse_mode=ParseMode.HTML)
                except RetryAfter as exc:
                    self._outbox.flood(self._outbox.sender_id(bot), exc.retry_after)
                    raise
                except BadRequest as exc:
                    error = str(exc).lower()
                    if "message is not modified" in error or "message to edit not found" in error:
                        pass
                    elif "message can't be edited" in error:
                        try:
                            await bot.delete_message(chat_id=route.chat_id, message_id=marker["message_id"])
                        except BadRequest as delete_exc:
                            if "message to delete not found" not in str(delete_exc).lower():
                                raise
                    else:
                        raise
                conn.execute("DELETE FROM cli_stall_markers WHERE chat_id=? AND thread_id=? AND message_id=?",
                             (route.chat_id, route.thread_id or 0, marker["message_id"]))
            except Exception:
                logger.warning("[cli_stall] clearing topic stall marker failed route=%s", route, exc_info=True)

    async def _notify_parent_of_stall(self, record: _ForkTaskRecord, *, stalled: float, busy: float) -> None:
        """Tell the launching parent that its child's open turn has made no progress."""
        if record.parent_callback_discarded:
            return
        if record.parent_route == record.child_route:
            # vault-kng7c: a wake re-pointed the record at the child itself; a
            # launcher still waiting for this child's result is told instead.
            interim = self._interim_launchers.get(record.child_route)
            if interim is None or interim[0] != record.task_id:
                return
            record = _dc_replace(record, parent_route=interim[1])
        if not self._owed_callback_deliverable(record):
            return
        parent_state = self._get_state(record.parent_route, create=False)
        if parent_state is None:
            return
        if parent_state.last_bot is None:
            parent_state.last_bot = self._bot_for_state(parent_state)
        minutes = int(stalled // 60)
        label = record.description or self._current_topic_title(record.child_route) or record.task_id
        logger.warning(
            "[cli_stall] notifying parent task_id=%s parent=%s child=%s stalled=%.0fs",
            record.task_id, record.parent_route, record.child_route, stalled,
        )
        if parent_state.last_bot is not None:
            child_anchor = record.launch_child_message_id
            link = self._build_message_link(record.child_route, child_anchor) if child_anchor else None
            marker = f"agent task stalled: no progress for {minutes} min"
            if link:
                marker += f': <a href="{html.escape(link)}">open child</a>'
            try:
                await self._send_system_html_message(
                    route=record.parent_route,
                    bot=parent_state.last_bot,
                    html_text=marker,
                    disable_notification=True,
                    reply_to_message_id=self._reply_anchor(record.launch_parent_message_id),
                )
            except Exception:
                logger.warning("[cli_stall] parent stall marker failed task_id=%s", record.task_id, exc_info=True)
        summary = (
            f'Agent task "{label}" stalled: its turn is still open but its transcript has not '
            f"changed for {minutes} min (CLI alive, {busy * 100:.0f}% CPU), so it is probably "
            "stuck on a tool or hook. It still holds its route. Check it with AgentTaskOutput, "
            "message it, or stop it with AgentTaskStop and relaunch."
        )
        parent_state.hook_state.enqueue(
            "\n".join(
                [
                    "<task-notification>",
                    f"  <task-id>{html.escape(record.task_id)}</task-id>",
                    "  <status>stalled</status>",
                    f"  <summary>{html.escape(summary)}</summary>",
                    "</task-notification>",
                ]
            )
        )

    def _session_jsonl_mtime(self, session_id: str | None) -> float | None:
        if not session_id:
            return None
        try:
            path = find_session_jsonl(session_id=session_id, cwd=self._config.vault_path)
            return path.stat().st_mtime if path is not None else None
        except OSError:
            return None

    async def _kill_hung_cli(
        self, state: TelegramSessionState, *, pid: int, stalled: float, busy: float, now: float,
    ) -> None:
        recent = [t for t in self._cli_hang_kills.get(state.route, []) if now - t < 3 * 3600]
        recent.append(now)
        self._cli_hang_kills[state.route] = recent
        give_up = len(recent) >= 2
        logger.warning(
            "[cli_hang_watchdog] killing hung Claude CLI route=%s session_id=%s pid=%s "
            "no_progress=%.0fs cpu=%.0f%% action=%s",
            state.route, state.session_id, pid, stalled, busy * 100,
            "end_turn" if give_up else "resume",
        )
        if give_up:
            # Same effect as /stop: the CLI exit ends the turn, no auto-resume.
            state.hook_state.stop_requested_at = time.time()
        try:
            await asyncio.to_thread(_maint.kill_process_tree, pid)
        except Exception:
            logger.warning("[cli_hang_watchdog] process-tree kill failed pid=%s", pid, exc_info=True)
        session_mgr = state.session_manager
        try:
            await asyncio.wait_for(session_mgr.disconnect_idle_client(direct_kill=True), timeout=10.0)
        except Exception:
            logger.warning("[cli_hang_watchdog] locked kill failed; killing without the session lock", exc_info=True)
            try:
                await session_mgr._direct_kill_client_process_unlocked()
            except Exception:
                logger.warning("[cli_hang_watchdog] direct kill failed route=%s", state.route, exc_info=True)
        bot = state.last_bot or self._primary_bot
        if bot is None:
            return
        minutes = int(stalled // 60)
        text = (
            f"The Claude CLI for this topic hung again (no progress for {minutes} min at full CPU) "
            "and was stopped. Send a message to continue; use /clear if it keeps hanging."
            if give_up
            else f"The Claude CLI for this topic hung (no progress for {minutes} min at full CPU); "
            "restarted it and resumed the turn."
        )
        try:
            await self._send_system_message(
                route=state.route, bot=bot, text=text, disable_notification=True, max_attempts=1,
            )
        except Exception:
            logger.debug("[cli_hang_watchdog] notice failed route=%s", state.route, exc_info=True)

    def _start_external_agents(self) -> None:
        """Start the external-agent worker once, if its journal exists (ops-826.5)."""
        if self._external_agents_checked:
            return
        self._external_agents_checked = True
        try:
            from obs_agent.external_agent_runtime import ExternalAgentRuntime

            runtime = ExternalAgentRuntime.from_environment(self._deliver_external_reply, self._external_reply_present)
        except Exception:
            logger.warning("external agents failed to start", exc_info=True)
            return
        if runtime is None:
            return
        self._external_agents = runtime
        runtime.start()
        logger.info("external agents running: %s", [b.agent for b in runtime.store.attached_bindings()])

    async def _external_reply_present(self, delivery: Any) -> bool:
        from obs_agent.tools import inbox_has_delivery

        return await inbox_has_delivery(delivery.to_team, delivery.to_agent, delivery.delivery_id)

    async def _deliver_external_reply(self, delivery: Any) -> Any:
        """Write an external agent's reply into the asking agent's inbox once, then wake it if it is warm."""
        from obs_agent.external_agents import ProviderResult
        from obs_agent.tools import append_inbox_entry_once

        summary = f"reply from {delivery.from_agent}"
        entry = {
            "from": delivery.from_agent,
            "from_team": delivery.from_team,
            "text": delivery.content,
            "summary": summary,
            "timestamp": datetime.fromtimestamp(delivery.created_at, timezone.utc).isoformat().replace("+00:00", "Z"),
            "read": False,
            "message_id": delivery.message_id,
            "correlation_id": delivery.correlation_id,
        }
        created = await append_inbox_entry_once(delivery.to_team, delivery.to_agent, entry, delivery_id=delivery.delivery_id)
        if not created:
            return ProviderResult("persisted", {"inbox_persisted": True, "wake_state": "unknown"})
        sentinel = TelegramRoute(chat_id=0, thread_id=None)
        wake = "unknown"
        try:
            status = await self._make_inbox_recipient_validator(sentinel)(
                {"team_name": delivery.to_team, "recipient": delivery.to_agent, "allow_cold_wake": False})
            if status.get("cold"):
                wake = "cold"  # kept in its inbox; read at its next wake
            elif not status.get("deliverable"):
                wake = "failed"
            if wake in {"cold", "failed"}:
                # The inbox poller wakes any agent with an unread message it has not seen; mark this one
                # seen, with the poller's own fingerprint, so a cold asker is not cold-woken a poll later.
                fingerprint = self._inbox_wake_id(
                    delivery.to_team, delivery.to_agent, delivery.from_agent.strip() or None,
                    summary.strip() or None, delivery.content.strip() or None, entry["timestamp"],
                )
                self._notified_inbox_keys.add((delivery.to_team, delivery.to_agent, fingerprint))
            else:
                notified = await self._make_inbox_message_notifier(sentinel)({
                    "team_name": delivery.to_team, "recipient": delivery.to_agent, "sender": delivery.from_agent,
                    "sender_team": delivery.from_team, "content": delivery.content, "summary": summary,
                    "_direct_send": True, "_inbox_timestamp": entry["timestamp"],
                })
                wake = "failed" if isinstance(notified, dict) and notified.get("delivered") is False else "woken"
        except Exception:
            logger.warning("external reply wake failed for %s", delivery.delivery_id, exc_info=True)
        return ProviderResult("persisted", {"inbox_persisted": True, "wake_state": wake})

    async def shutdown(self) -> None:
        """Stop background tasks owned by this adapter."""
        if self._crash_refresh_handle is not None:
            # vault-b22t.5: an old instance must not rewrite the snapshot after it.
            self._crash_refresh_handle.cancel()
            self._crash_refresh_handle = None
        if self._external_agents is not None:
            try:
                await self._external_agents.stop()
            except Exception:
                logger.warning("external agents stop failed", exc_info=True)
        for task in [self._name_refresh_task, *self._idle_kill_tasks, self._crash_snapshot_task, self._idle_evict_task, self._cli_hang_task, *self._stop_escalation_tasks, *self._voice_resumes]:
            if task is not None and not task.done():
                task.cancel()
                try:
                    await task
                except (asyncio.CancelledError, Exception):
                    pass
        if self._background_task is not None and not self._background_task.done():
            self._background_task.cancel()
            try:
                await self._background_task
            except asyncio.CancelledError:
                pass
        if self._schedule_poller_task is not None and not self._schedule_poller_task.done():
            self._schedule_poller_task.cancel()
            try:
                await self._schedule_poller_task
            except asyncio.CancelledError:
                pass
        if self._transport_worker_task is not None and not self._transport_worker_task.done():
            self._transport_worker_task.cancel()
            try:
                await self._transport_worker_task
            except asyncio.CancelledError:
                pass
        for task in list(self._typing_tasks.values()):
            if not task.done():
                task.cancel()
        for task in list(self._typing_tasks.values()):
            try:
                await task
            except asyncio.CancelledError:
                pass
        for task in list(self._detached_wake_tasks):
            if not task.done():
                task.cancel()
        for task in list(self._detached_wake_tasks):
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass
        for task in list(self._fork_task_tasks.values()):
            if not task.done():
                task.cancel()
        for task in list(self._fork_task_tasks.values()):
            try:
                await task
            except asyncio.CancelledError:
                pass
        for task in list(self._schedule_execution_tasks.values()):
            if not task.done():
                task.cancel()
        for task in list(self._schedule_execution_tasks.values()):
            try:
                await task
            except asyncio.CancelledError:
                pass
        self._schedule_execution_tasks.clear()
        updates = list(self._stall_updates.values())
        for task in updates:
            task.cancel()
        await asyncio.gather(*updates, return_exceptions=True)
        await self._outbox.stop()
        await self._wait_team_projections()
        self._state_store.close()

    async def _send_plain_with_retry(
        self,
        *,
        route: TelegramRoute,
        bot,
        text: str,
        disable_notification: bool,
        parse_mode: ParseMode | None = None,
        reply_to_message_id: int | None = None,
        priority: int = _PRIORITY_ASSISTANT,
        max_attempts: int | None = None,
    ):
        """Enqueue one Telegram message for paced prioritized transport delivery."""
        return await self._enqueue_send(
            route=route,
            text=text,
            disable_notification=disable_notification,
            parse_mode=parse_mode,
            reply_to_message_id=reply_to_message_id,
            fallback_bot=bot,
            priority=priority,
            max_attempts=max_attempts,
        )

    def _format_system_html(self, text: str) -> str:
        return f"<u><i>{html.escape(text)}</i></u>"

    def _wrap_system_html(self, html_text: str, *, underline: bool = True) -> str:
        if underline:
            return f"<u><i>{html_text}</i></u>"
        return f"<i>{html_text}</i>"

    def _underline_first_nonempty_line_html(self, html_text: str) -> str:
        lines = html_text.splitlines()
        for idx, line in enumerate(lines):
            stripped = line.strip()
            if not stripped:
                continue
            if stripped.startswith("<u>") and stripped.endswith("</u>"):
                break
            lines[idx] = f"<u>{stripped}</u>"
            break
        return "\n".join(lines)

    def _format_status_html(self, text: str) -> str:
        return f"<i>{html.escape(text)}</i>"

    def _remember_system_message_id(self, *, route: TelegramRoute, message_id: int | None) -> None:
        if isinstance(message_id, int) and message_id < 0:
            self._outbox.db.execute('UPDATE telegram_outbox SET system=1 WHERE seq=?', (-message_id,))
            message_id = self._outbox.resolve(route, message_id)
        if isinstance(message_id, int):
            key = (route.chat_id, message_id)
            self._system_message_ids.add(key)
            self._system_message_routes[key] = route
            self._state_store.upsert_system_message(
                chat_id=route.chat_id,
                message_id=message_id,
                route_chat_id=route.chat_id,
                route_thread_id=route.thread_id,
            )

    def _remember_system_message_ids(self, *, route: TelegramRoute, sent_messages: list) -> None:
        for sent in sent_messages:
            self._remember_system_message_id(
                route=route,
                message_id=self._sent_message_id(sent),
            )

    def _is_system_message_id(self, *, chat_id: int, message_id: int) -> bool:
        return (chat_id, message_id) in self._system_message_ids

    async def _send_system_message(
        self,
        *,
        route: TelegramRoute,
        bot,
        text: str,
        disable_notification: bool,
        reply_to_message_id: int | None = None,
        priority: int = _PRIORITY_SYSTEM,
        max_attempts: int | None = None,
        key: str | None = None,
    ):
        tickets = await self._send_html(
            route=route, bot=bot, html_text=self._format_system_html(text), system=True, key=key,
            disable_notification=disable_notification, reply_to_message_id=reply_to_message_id,
        )
        return tickets[0] if tickets else None

    async def _send_system_html_message(
        self,
        *,
        route: TelegramRoute,
        bot,
        html_text: str,
        disable_notification: bool,
        reply_to_message_id: int | None = None,
        priority: int = _PRIORITY_SYSTEM,
        underline: bool = True,
        max_attempts: int | None = None,
    ) -> list:
        sent_messages = await self._send_html(
            route=route,
            bot=bot,
            html_text=self._wrap_system_html(html_text, underline=underline), system=True,
            disable_notification=disable_notification,
            reply_to_message_id=reply_to_message_id,
            priority=priority,
            max_attempts=max_attempts,
        )
        self._remember_system_message_ids(route=route, sent_messages=sent_messages)
        return sent_messages

    async def _send_teammate_notices(
        self, route: TelegramRoute, bot, notices: tuple[tuple[str, str, str], ...],
    ) -> list:
        # Only local, non-yielding outbox writes. Keep even a large batch atomic.
        messages = []
        with self._state_store.transaction():
            for chunk in _teammate_html(notices):
                messages.extend(await self._send_system_html_message(
                    route=route, bot=bot, html_text=chunk,
                    disable_notification=True, underline=False,
                ))
        return messages

    async def _send_task_launch_notice(
        self,
        *,
        route: TelegramRoute,
        bot,
        html_text: str,
        underline: bool = True,
        purpose: str,
    ) -> list:
        """A launch or resume notice; the launch goes on without it if Telegram keeps failing.

        obs-54: on 2026-10-25 AgentTask launches aborted after the child topic
        was created, because the child's first service message timed out three
        times while the event loop stalled; that left empty topics and NoTask
        handles. The notice is retried with the transport's backoff
        (2, 4, 8, 16, 30 s), and a timeout, network error or flood wait after
        the last attempt returns no messages instead of failing the launch.
        Other errors (deleted topic, bad request) still raise.
        """
        flusher = self._tool_group_flushers.get(route)
        if flusher is not None:
            try:
                await flusher()
            except Exception:
                logger.warning("[tool_group] flush before launch notice failed route=%s", route, exc_info=True)
        try:
            return await self._send_system_html_message(
                route=route,
                bot=bot,
                html_text=html_text,
                disable_notification=True,
                underline=underline,
                max_attempts=_TASK_LAUNCH_SEND_MAX_ATTEMPTS,
            )
        except (TimedOut, NetworkError, RetryAfter) as exc:
            if isinstance(exc, BadRequest):
                raise
            logger.warning(
                "[launch_notice] %s not sent route=%s after %d attempts (%s: %s); continuing without it",
                purpose,
                route,
                _TASK_LAUNCH_SEND_MAX_ATTEMPTS,
                type(exc).__name__,
                exc,
            )
            return []

    def _active_schedules_for_route(self, route: TelegramRoute) -> list[_TopicScheduleRecord]:
        schedule_ids = self._schedule_ids_by_route.get(route, set())
        records = [
            self._topic_schedules_by_id[schedule_id]
            for schedule_id in schedule_ids
            if schedule_id in self._topic_schedules_by_id
        ]
        now = time.time()
        active: list[_TopicScheduleRecord] = []
        for record in records:
            if not record.enabled:
                continue
            if self._schedule_is_exhausted(record, now):
                record.enabled = False
                record.next_run_at = None
                self._register_topic_schedule(record)
                continue
            active.append(record)
        return active

    def _format_duration_human(self, seconds: float | int) -> str:
        total = max(int(seconds), 0)
        if total == 0:
            return "0s"
        days, rem = divmod(total, 86400)
        hours, rem = divmod(rem, 3600)
        minutes, secs = divmod(rem, 60)
        parts: list[str] = []
        if days:
            parts.append(f"{days}d")
        if hours:
            parts.append(f"{hours}h")
        if minutes:
            parts.append(f"{minutes}m")
        if secs and not parts:
            parts.append(f"{secs}s")
        return " ".join(parts[:2])

    def _schedule_display_name(self, record: _TopicScheduleRecord) -> str:
        if record.description:
            return record.description
        return record.schedule_id

    def _schedule_trigger_label(self, record: _TopicScheduleRecord) -> str:
        if record.trigger_kind == "on_topic_stop":
            return "on stop"
        if record.schedule_mode == "cron" and record.cron_expr:
            return f"cron {record.cron_expr}"
        if record.interval_seconds is not None:
            return f"every {self._format_duration_human(record.interval_seconds)}"
        return "interval"

    def _schedule_uses_second_precision(self, record: _TopicScheduleRecord) -> bool:
        if record.trigger_kind == "interval" and record.interval_seconds is not None:
            return record.interval_seconds < 60
        return False

    def _schedule_iso_timestamp(self, ts: float | None) -> str | None:
        if ts is None:
            return None
        return datetime.fromtimestamp(ts, timezone.utc).astimezone(
            self._user_timezone
        ).isoformat()

    def _format_schedule_timestamp(
        self,
        *,
        ts: float,
        record: _TopicScheduleRecord,
        now_ts: float | None = None,
    ) -> str:
        include_seconds = self._schedule_uses_second_precision(record)
        now_utc = datetime.fromtimestamp(now_ts if now_ts is not None else time.time(), timezone.utc)
        value_utc = datetime.fromtimestamp(ts, timezone.utc)
        now_dt = now_utc.astimezone(self._user_timezone)
        value_dt = value_utc.astimezone(self._user_timezone)
        tz_label = value_dt.tzname() or value_dt.strftime("%z") or "local"
        time_fmt = "%H:%M:%S" if include_seconds else "%H:%M"
        if value_dt.date() == now_dt.date():
            return f"today at {value_dt.strftime(time_fmt)} {tz_label}"
        if value_dt.date() == (now_dt + timedelta(days=1)).date():
            return f"tomorrow at {value_dt.strftime(time_fmt)} {tz_label}"
        full_fmt = "%Y-%m-%d %H:%M:%S" if include_seconds else "%Y-%m-%d %H:%M"
        return f"{value_dt.strftime(full_fmt)} {tz_label}"

    def _schedule_details(
        self,
        record: _TopicScheduleRecord,
        *,
        now_ts: float,
        remaining_offset: int = 0,
    ) -> list[str]:
        details: list[str] = [self._schedule_trigger_label(record)]
        if record.max_retry_attempts > 0:
            details.append(
                f"retries={record.retry_attempt_count}/{record.max_retry_attempts}"
            )
        if record.max_runs is not None:
            remaining = max(record.max_runs - record.run_count - remaining_offset, 0)
            details.append(f"remaining={remaining}")
        if record.from_ts is not None:
            details.append(
                "from="
                + self._format_schedule_timestamp(
                    ts=record.from_ts,
                    record=record,
                    now_ts=now_ts,
                )
            )
        if record.until_ts is not None:
            details.append(
                "until="
                + self._format_schedule_timestamp(
                    ts=record.until_ts,
                    record=record,
                    now_ts=now_ts,
                )
            )
        return details

    def _schedule_trigger_line(
        self,
        record: _TopicScheduleRecord,
        *,
        now_ts: float,
    ) -> str:
        details = self._schedule_details(
            record,
            now_ts=now_ts,
            remaining_offset=1,
        )
        if details:
            return (
                f"schedule_triggered: {self._schedule_display_name(record)} "
                f"({' ; '.join(details)})"
            )
        return f"schedule_triggered: {self._schedule_display_name(record)}"

    def _next_schedule_line(self, route: TelegramRoute) -> str | None:
        now = time.time()
        timed_records = [
            record
            for record in self._active_schedules_for_route(route)
            if record.next_run_at is not None
        ]
        record: _TopicScheduleRecord | None = None
        if timed_records:
            record = min(timed_records, key=lambda item: float(item.next_run_at or now))
        else:
            stop_records = [
                candidate
                for candidate in self._active_schedules_for_route(route)
                if candidate.trigger_kind == "on_topic_stop"
            ]
            if stop_records:
                record = stop_records[0]
        if record is None:
            return None

        if record.next_run_at is not None:
            run_at_text = self._format_schedule_timestamp(
                ts=record.next_run_at,
                record=record,
                now_ts=now,
            )
            pieces = [f"next_schedule: {self._schedule_display_name(record)} at {run_at_text}"]
        else:
            pieces = [f"next_schedule: {self._schedule_display_name(record)} on next stop"]
        details = self._schedule_details(record, now_ts=now)
        if details:
            pieces.append(f"({' ; '.join(details)})")
        return " ".join(pieces)

    @staticmethod
    def _context_window_tokens_for_state(state: TelegramSessionState, fallback_tokens: int) -> int:
        return session_context_window(state.session_manager, fallback_tokens)

    def _build_completion_summary(
        self,
        state: TelegramSessionState,
        *,
        subtask_status: str | None = None,
        return_to_parent_link: str | None = None,
        triggered_schedule_id: str | None = None,
        interrupt_discarded_count: int | None = None,
    ) -> str:
        snapshot = build_context_snapshot(
            session_id=state.session_id,
            data=state.hook_state.last_result_data,
            context_window_estimate_tokens=self._context_window_tokens_for_state(
                state,
                self._config.context_window_estimate_tokens,
            ),
            cwd=self._config.vault_path,
        )
        lines: list[str] = []
        if interrupt_discarded_count is not None:
            if interrupt_discarded_count > 0:
                lines.append(
                    f"interrupted; {interrupt_discarded_count} queued messages kept for the next turn"
                )
            else:
                lines.append("interrupted")
        lines.append(format_context_snapshot_compact(snapshot))
        if subtask_status:
            lines.append(f"subtask: {subtask_status}")
        if return_to_parent_link:
            lines.append(f"return_to_parent: {return_to_parent_link}")
        next_schedule = self._next_schedule_line(state.route)
        if next_schedule:
            lines.append(next_schedule)
        return "\n".join(lines)

    def _has_queue_idle_state(self, state: TelegramSessionState) -> bool:
        return not state.pending_messages and state.hook_state.message_queue.empty()

    def _bot_for_state(self, state: TelegramSessionState) -> Any | None:
        return state.last_bot or self._primary_bot

    # CACHE-PREFIX WARNING: activating another session on a route must keep that session's
    # recorded model version (session.session_model); never re-resolve an alias for it.
    async def _activate_route_session(
        self,
        state: TelegramSessionState,
        session_id: str | None,
    ) -> None:
        current_id = state.session_id
        if current_id == session_id:
            return

        self._r38_note_session(state)  # the session being left stays marked (obs-76.3)
        old_manager = state.session_manager
        state.session_manager = SessionManager(config=self._config, hook_state=state.hook_state)
        state.session_manager.client_slot_acquirer = self._make_cli_slot_acquirer(state)
        # The route's launch configuration belongs to the route, not to one
        # session id: carry it across session switches so a reply-to-older-
        # message switch does not silently drop model, hooks, or env.
        state.session_manager.model_override = old_manager.model_override
        state.session_manager.effort_override = old_manager.effort_override
        state.session_manager.user_hooks = old_manager.user_hooks
        state.session_manager.explicit_env_overrides = old_manager.explicit_env_overrides
        state.session_manager.set_sdk_env_overrides(dict(old_manager.sdk_env_overrides))
        if session_id:
            state.session_manager.set_session_id(session_id)
            self._route_by_session_id[session_id] = state.route
            self._r38_note_session(state)

        if current_id:
            self._route_by_session_id.pop(current_id, None)
        await old_manager.disconnect()
        self._upsert_route_inbox_target(state)
        self._persist_state_for_route(state.route)

    def _discard_reset_delivery(self, route: TelegramRoute) -> None:
        """Mirror the explicit queue discard in /new and /clear, never a scheduled reset.

        A worker can already be answering a recheck for this route while its
        current parent is itself. Cancelling tasks by parent alone misses it.
        Keep the worker's input and other recipients, retire only this reply.
        """
        db = self._state_store._require_conn()
        key = (route.chat_id, route.thread_id)
        # The caller commits these changes with the reset route state.
        self._outbox.finish(route)
        self._cancel_launcher_waits(route)
        db.execute("DELETE FROM telegram_launcher_waits WHERE chat=? AND topic IS ?", key)
        db.execute("DELETE FROM telegram_callbacks WHERE chat=? AND topic IS ?", key)
        db.execute("DELETE FROM telegram_route_resets WHERE chat=? AND topic IS ?", key)
        db.execute("INSERT INTO telegram_route_resets(chat,topic) VALUES(?,?)", key)
        # Finishing children can outlive the marker and keep consumed
        # rechecks independently. Preserve their results for other parents.
        for task, raw in db.execute("SELECT task,rechecks FROM telegram_finishing WHERE rechecks!='[]'").fetchall():
            checks = json.loads(raw)
            kept = [c for c in checks if (c[1], c[2]) != key]
            if len(kept) != len(checks):
                db.execute("UPDATE telegram_finishing SET rechecks=? WHERE task=?", (json.dumps(kept), task))
        for pending in (self._pending_resume_entries, self._superseded_resume_entries):
            pending.pop(route, None)
            for entry in pending.values():
                entry.parent_rechecks = [c for c in entry.parent_rechecks if (c[1], c[2]) != key]
        for child, owed in list(self._owed_route_callbacks.items()):
            remaining = [item for item in owed if item[2] != route and child != route]
            if remaining:
                self._owed_route_callbacks[child] = remaining
            else:
                del self._owed_route_callbacks[child]
        for task, launcher in list(self._task_launch_parent.items()):
            if launcher == route:
                del self._task_launch_parent[task]
        db.execute(
            "UPDATE task_handle_state SET parent_callback_discarded=1 "
            "WHERE parent_chat_id=? AND parent_thread_id IS ? "
            "AND NOT (child_chat_id=? AND child_thread_id IS ?)",
            (route.chat_id, route.thread_id, route.chat_id, route.thread_id),
        )
        for record in self._fork_tasks_by_id.values():
            if record.wake_source_route == route:
                # A detached wake still belongs to the recipient. Convert
                # it to ordinary input before removing its return address.
                child = self._get_state(record.child_route, create=False)
                if (child is not None and record.child_route != route
                        and self._fork_task_by_child_route.get(child.route) == record.task_id):
                    for item, _ in self._pending_parent_wake_items(child.route):
                        child.hook_state.enqueue(item)
                        record.wake_requested = False
                record.wake_source_route = None
            if record.parent_route == route:
                record.emit_parent_callback = record.callback_owed = False
                if record.child_route != route:
                    record.parent_callback_discarded = True
        self._refresh_crash_snapshot("explicit_reset")

    async def _reset_route_state(self, state: TelegramSessionState, *, discard_delivery: bool = False) -> None:
        if discard_delivery:  # obs-145: what waits in a cleared topic is dealt with
            self._updates_done(
                state.route.chat_id,
                [item.telegram_message_id for item, _ in self._route_kept_items(state)],
                "cleared",
            )
        logger.info(
            "[route_reset] route=%s old_session_id=%s model_override=%s effort_override=%s pending=%d",
            state.route,
            state.session_id,
            state.session_manager.model_override,
            state.session_manager.effort_override,
            len(state.pending_messages),
        )
        self._last_inbound_message_id_by_route.pop(state.route, None)
        self._pending_inbound_message_ids_by_route.pop(state.route, None)
        self._unbind_route_sessions(state.route)
        await state.session_manager.async_reset()
        if self._update_table and _updates.delivering():
            self._update_table.reset_route(state.route.chat_id, state.route.thread_id)
        state.pending_messages.clear()
        state.held_notices.clear()
        state.child_held_notices.clear()
        state.hook_state.reset()
        state.warning_sent = False
        with self._state_store.transaction():
            if discard_delivery:
                self._discard_reset_delivery(state.route)
                if state.agent_lineage and not state.pending_obs_bootstrap:
                    # /clear keeps the same agent even if we crash before
                    # the first message of the next session. /new has
                    # already removed the lineage and primes its own.
                    projection = self._state_inbox_projection(
                        state, allow_jsonl_lookup=False, allow_default_projection=False,
                    )
                    if projection:
                        self._prime_obs_bootstrap(
                            state, lineage=state.agent_lineage, origin="session_reset", is_fork=False,
                            team_name=projection[0], agent_name=projection[1],
                        )
            self._prune_bindings_for_route(state.route)
            self._upsert_route_inbox_target(state)
            self._persist_state_for_route(state.route)

    async def _maybe_send_route_warning(self, state: TelegramSessionState) -> None:
        _ = state

    async def _send_received_marker(
        self,
        *,
        route: TelegramRoute,
        bot,
        reply_to_message_id: int | None,
    ) -> list[int]:
        receipt_message = await self._send_system_message(
            route=route,
            bot=bot,
            text="received",
            disable_notification=True,
            reply_to_message_id=reply_to_message_id,
            max_attempts=1,
        )
        receipt_message_id = self._sent_message_id(receipt_message)
        if receipt_message_id is None:
            return []
        return [receipt_message_id]

    def _record_message_binding(
        self,
        *,
        route: TelegramRoute,
        message_id: int,
        jsonl_uuid: str,
        session_id: str,
        role: str,
    ) -> None:
        if message_id < 0:
            message_id = self._outbox.bind(route, message_id, session_id, jsonl_uuid, role)
            if message_id is None:
                return
        self._message_map[(route.chat_id, message_id)] = _TelegramMessageBinding(
            jsonl_uuid=jsonl_uuid,
            session_id=session_id,
            role=role,
            route=route,
        )
        self._state_store.upsert_message_binding(
            chat_id=route.chat_id,
            message_id=message_id,
            session_id=session_id,
            jsonl_uuid=jsonl_uuid,
            role=role,
            route_chat_id=route.chat_id,
            route_thread_id=route.thread_id,
        )
        logger.info(
            "[message_map] route=%s telegram_msg_id=%d session_id=%s role=%s uuid=%s",
            route,
            message_id,
            session_id,
            role,
            jsonl_uuid,
        )

    def _sent_message_id(self, message) -> int | None:
        candidate = getattr(message, "message_id", None)
        if isinstance(candidate, int):
            return candidate
        candidate = getattr(message, "id", None)
        if isinstance(candidate, int):
            return candidate
        return None

    def _run_generation(self, parent_message_id: int | None) -> int:
        """The run generation of a launch, resume or wake: its parent message id.

        obs-54: a run whose parent notice never reached Telegram still needs a
        distinct, durable generation, or a stale control-stop timer for one run
        could stop the next (`_control_stop_child` matches by equality). It gets
        a negative, strictly decreasing id from the clock instead, which no
        Telegram message has; `_reply_anchor` keeps it out of reply targets.
        """
        if parent_message_id is not None:
            return parent_message_id
        last = self.__dict__.get("_last_synthetic_generation", 0)
        generation = min(-(time.time_ns() // 1000), last - 1)
        self._last_synthetic_generation = generation
        return generation

    @staticmethod
    def _reply_anchor(message_id: int | None) -> int | None:
        """A message id to reply to, or None for a synthetic run generation."""
        # The outbox resolves local references against the destination route
        # at dispatch. Synthetic clock generations have no row and resolve to None.
        return message_id if isinstance(message_id, int) and message_id else None

    def _record_or_defer_message_bindings(
        self,
        *,
        state: TelegramSessionState,
        message_ids: list[int],
        jsonl_uuid: str,
        role: str,
        deferred_bindings: list[tuple[int, str, str]] | None = None,
    ) -> None:
        session_id = state.session_id
        for message_id in message_ids:
            if session_id:
                self._record_message_binding(
                    route=state.route,
                    message_id=message_id,
                    jsonl_uuid=jsonl_uuid,
                    session_id=session_id,
                    role=role,
                )
            elif deferred_bindings is not None:
                deferred_bindings.append((message_id, jsonl_uuid, role))

    def _flush_deferred_bindings(
        self,
        *,
        route: TelegramRoute,
        deferred_bindings: list[tuple[int, str, str]],
        session_id: str | None,
    ) -> None:
        if not session_id or not deferred_bindings:
            return
        while deferred_bindings:
            message_id, jsonl_uuid, role = deferred_bindings.pop(0)
            self._record_message_binding(
                route=route,
                message_id=message_id,
                jsonl_uuid=jsonl_uuid,
                session_id=session_id,
                role=role,
            )

    def _prune_bindings_for_route(self, route: TelegramRoute) -> None:
        self._outbox.forget_bindings(route)
        stale = [
            key for key, binding in self._message_map.items()
            if binding.route == route
        ]
        for key in stale:
            self._message_map.pop(key, None)
            self._system_message_ids.discard(key)
            self._system_message_routes.pop(key, None)
        stale_system = [
            key
            for key, mapped_route in self._system_message_routes.items()
            if mapped_route == route
        ]
        for key in stale_system:
            self._system_message_ids.discard(key)
            self._system_message_routes.pop(key, None)
        self._state_store.delete_message_bindings_for_route(
            chat_id=route.chat_id,
            thread_id=route.thread_id,
        )
        self._state_store.delete_system_messages_for_route(
            chat_id=route.chat_id,
            thread_id=route.thread_id,
        )
        self._state_store.delete_team_worker_states_for_route(
            chat_id=route.chat_id,
            thread_id=route.thread_id,
        )
        pruned_tasks = self._state_store.delete_task_handle_states_for_route(
            chat_id=route.chat_id,
            thread_id=route.thread_id,
        )
        if pruned_tasks:
            logger.info("[route_prune] task handle rows deleted route=%s task_ids=%s", route, pruned_tasks)
        self._last_inbound_message_id_by_route.pop(route, None)
        self._pending_inbound_message_ids_by_route.pop(route, None)
        self._persist_state_for_route(route)

    async def _await_persisted_session_uuid(
        self,
        *,
        session_id: str,
        jsonl_path: Path | str | None = None,
        timeout_seconds: float = 8.0,
    ) -> str | None:
        deadline = time.monotonic() + max(timeout_seconds, 0.0)
        while True:
            persisted = (
                self._persisted_jsonl_uuids(jsonl_path)
                if jsonl_path is not None
                else self._persisted_session_uuids(session_id)
            )
            if persisted:
                return persisted[-1]
            if time.monotonic() >= deadline:
                return None
            await asyncio.sleep(0.1)

    async def _await_jsonl_stability(
        self,
        *,
        session_id: str | None = None,
        jsonl_path: Path | str | None = None,
        stable_duration: float = 1.0,
        timeout_seconds: float = 10.0,
    ) -> str | None:
        """Wait for a session JSONL to stop receiving new entries.

        Polls persisted UUIDs every 150 ms and tracks the last UUID seen.
        Returns when no new UUIDs appear for *stable_duration* seconds,
        indicating the streaming response has fully flushed to disk.  A safety
        *timeout_seconds* prevents infinite blocking (e.g. if the source is
        executing a long tool).

        Exactly one of ``session_id`` or ``jsonl_path`` must be provided.
        ``jsonl_path`` is read directly so explicit path sources remain
        disambiguated from global session-id lookup.
        """
        if bool(session_id) == bool(jsonl_path):
            raise ValueError("Exactly one of session_id or jsonl_path is required")

        source_label = session_id or str(jsonl_path)
        deadline = time.monotonic() + max(timeout_seconds, 0.0)
        last_uuid: str | None = None
        last_change_time = time.monotonic()

        while True:
            if jsonl_path is not None:
                persisted = self._persisted_jsonl_uuids(jsonl_path)
            else:
                persisted = self._persisted_session_uuids(session_id or "")
            current_uuid = persisted[-1] if persisted else None

            if current_uuid != last_uuid:
                last_uuid = current_uuid
                last_change_time = time.monotonic()

            # Stable long enough — JSONL has stopped growing.
            if last_uuid is not None and (time.monotonic() - last_change_time) >= stable_duration:
                return last_uuid

            if time.monotonic() >= deadline:
                logger.warning(
                    "[jsonl_stability] timed out after %.1fs for source %s "
                    "(last_uuid=%s) — proceeding with current head",
                    timeout_seconds,
                    source_label,
                    last_uuid,
                )
                return last_uuid

            await asyncio.sleep(0.15)

    def _nearest_binding_for_route_message(
        self,
        *,
        route: TelegramRoute,
        target_message_id: int,
        max_distance: int = 3,
    ) -> _TelegramMessageBinding | None:
        candidates: list[tuple[int, int, _TelegramMessageBinding]] = []
        for (chat_id, message_id), binding in self._message_map.items():
            if chat_id != route.chat_id or binding.route != route:
                continue
            if binding.role == "system":
                continue
            if self._is_system_message_id(chat_id=chat_id, message_id=message_id):
                continue
            distance = abs(message_id - target_message_id)
            candidates.append((distance, message_id, binding))
        if not candidates:
            return None
        distance, _message_id, binding = min(candidates, key=lambda item: (item[0], item[1]))
        if distance > max_distance:
            return None
        return binding

    def _refresh_session_head(
        self,
        *,
        state: TelegramSessionState,
        latest_turn_uuid: str | None,
        source: str,
    ) -> None:
        session_id = state.session_id
        if not session_id or not latest_turn_uuid:
            return
        if source == "event_loop":
            # 2026-10-21 Telegram freeze: this runs for every stream event and used
            # to re-parse the whole session JSONL on the event loop each time
            # (3-4 s per call on 8-16 MB sessions). Within a turn the head uuid is
            # unchanged; user_turn/assistant_turn/done_event/post_run re-validate.
            if self._event_loop_head_checked.get(session_id) == latest_turn_uuid:
                return
            self._event_loop_head_checked[session_id] = latest_turn_uuid
        resolved_uuid = latest_turn_uuid
        target = resolve_safe_jsonl_target(
            session_id=session_id,
            cwd=self._config.vault_path,
            preferred_uuid=latest_turn_uuid,
        )
        if target is not None:
            # During tests and occasional SDK/file timing races, a freshly
            # streamed UUID may not be discoverable in JSONL yet. Do not roll a
            # healthy head backward merely because the UUID is missing; do
            # rewrite heads that are known to be unsafe.
            missing_but_healthy = (
                target.changed
                and target.reason == "preferred_uuid_missing"
                and not target.health.needs_recovery
            )
            if not missing_but_healthy:
                if target.changed:
                    logger.warning(
                        "[jsonl_health] purpose=%s session_id=%s preferred_uuid=%s "
                        "resolved_uuid=%s reason=%s first_unsafe=%s first_poison=%s "
                        "safe_line=%s",
                        f"session_head_{source}",
                        session_id,
                        latest_turn_uuid,
                        target.target_uuid,
                        target.reason,
                        target.health.first_unsafe_tail_uuid,
                        target.health.first_poison_uuid,
                        target.health.safe_recovery_line,
                    )
                resolved_uuid = target.target_uuid or latest_turn_uuid
        if self._session_heads.get(session_id) == resolved_uuid:
            return
        self._set_session_head(
            session_id=session_id,
            jsonl_uuid=resolved_uuid,
        )
        logger.info(
            "[session_head] route=%s session_id=%s uuid=%s source=%s",
            state.route,
            session_id,
            resolved_uuid,
            source,
        )

    def _set_session_head(self, *, session_id: str, jsonl_uuid: str) -> None:
        if not session_id or not jsonl_uuid:
            return
        self._session_heads[session_id] = jsonl_uuid
        self._state_store.upsert_session_head(
            session_id=session_id,
            jsonl_uuid=jsonl_uuid,
        )

    # CACHE-PREFIX WARNING: scheduled/inbox wakes resume or fork an idle session from
    # its JSONL in a new process; the replayed history must equal what the API saw.
    # A break is silent: no error, the API just re-bills the whole conversation.
    # Live check: scripts/cache_regression.py resume_new_proc ws_resume queued_resume (docs/cache-proxy-safety.md).
    async def _wait_reply_receipt(self, route: TelegramRoute, target: int) -> None:
        if (route.chat_id, target) in self._message_map or self._is_system_message_id(
            chat_id=route.chat_id, message_id=target,
        ):
            return
        delivery = self._outbox.active.get(route)
        if delivery is not None:
            _event_tap.emit_route("reply_receipt_wait", self, route, target=target)
            await asyncio.wait({delivery}, timeout=45)

    async def _resolve_session_for_trigger(
        self,
        *,
        state: TelegramSessionState,
        trigger_message: QueuedMessage | None,
        bot,
    ) -> tuple[bool, int | None]:
        reply_to_user_message_id = trigger_message.telegram_message_id if trigger_message else None
        target_message_id = trigger_message.reply_to_message_id if trigger_message else None
        if target_message_id is None:
            return True, reply_to_user_message_id

        target_is_system = self._is_system_message_id(
            chat_id=state.route.chat_id,
            message_id=target_message_id,
        )
        binding = self._message_map.get((state.route.chat_id, target_message_id))
        if binding is None and not target_is_system:
            # Telegram may show an answer before Bot API sendMessage returns.
            # Only this route's in-flight call can supply its receipt. A reply
            # never cancels that send and never forks from a guessed neighbor.
            await self._wait_reply_receipt(state.route, target_message_id)
            binding = self._message_map.get((state.route.chat_id, target_message_id))
        if binding is not None and binding.route != state.route:
            binding = None
        if (binding is not None and binding.role == "system") or target_is_system:
            nearest = self._nearest_binding_for_route_message(
                route=state.route,
                target_message_id=target_message_id,
            )
            if nearest is not None:
                binding = nearest
        logger.info(
            "[reply_lookup] route=%s target_message_id=%s found=%s",
            state.route,
            target_message_id,
            bool(binding),
        )
        if binding is None:
            await self._send_system_message(
                route=state.route,
                bot=bot,
                text="can't fork from this message",
                disable_notification=True,
                reply_to_message_id=reply_to_user_message_id,
            )
            return False, reply_to_user_message_id

        latest_uuid = self._session_heads.get(binding.session_id)
        safe_uuid, _health = self._resolve_safe_jsonl_target(
            session_id=binding.session_id,
            preferred_uuid=binding.jsonl_uuid,
            purpose="reply_fork",
        )
        # vault-w0eg: a bound uuid missing from the session JSONL (a streamed uuid
        # the CLI never persisted) must not silently fork a substitute row. A reply
        # to the latest message continues the session; any other reply is refused.
        # No health means no JSONL was found (same finder as _persisted_session_uuids),
        # so nothing can be judged; fork_session_jsonl's own KeyError is the backstop.
        bound_missing = _health is not None and not _health.has_uuid(binding.jsonl_uuid)
        if bound_missing:
            logger.warning(
                "[reply_fork] bound uuid missing from JSONL route=%s session_id=%s uuid=%s latest=%s",
                state.route, binding.session_id, binding.jsonl_uuid, latest_uuid == binding.jsonl_uuid,
            )
            if latest_uuid == binding.jsonl_uuid:
                await self._activate_route_session(state, binding.session_id)
                return True, reply_to_user_message_id
            safe_uuid = None
        if not safe_uuid:
            await self._send_system_message(
                route=state.route,
                bot=bot,
                text="can't fork from this message",
                disable_notification=True,
                reply_to_message_id=reply_to_user_message_id,
            )
            return False, reply_to_user_message_id

        # A stale head (vault-1bc2: pinned before a since-recovered API-error row)
        # is not the latest message: the session went on past it, and run-start
        # recovery would resolve past the replied-to message, so fork it instead.
        if (latest_uuid == binding.jsonl_uuid and safe_uuid == binding.jsonl_uuid
                and not (_health is not None and is_stale_session_head(_health, latest_uuid))):
            await self._activate_route_session(state, binding.session_id)
            return True, reply_to_user_message_id

        fork_session_id = fork_session_jsonl(
            session_id=binding.session_id,
            target_uuid=safe_uuid,
            cwd=self._config.vault_path,
            new_session_id=str(uuid.uuid4()),
        )
        _event_tap.emit_route("reply_resolved", self, state.route, target=target_message_id,
                              source_session=binding.session_id, source_uuid=safe_uuid)
        if self._config.fork_cache_warmup_delay_seconds > 0:
            await asyncio.sleep(self._config.fork_cache_warmup_delay_seconds)
        self._set_session_head(
            session_id=fork_session_id,
            jsonl_uuid=safe_uuid,
        )
        # vault-mngu: identity is read BEFORE the session switch, while the route's
        # env still describes the agent that owns the replied-to message.
        identity = self._resolve_agent_identity(state, source_session_id=binding.session_id)
        _session_mod.record_session_model(
            fork_session_id, _session_mod.session_model(binding.session_id, self._config.vault_path), replace=True
        )
        await self._activate_route_session(state, fork_session_id)
        if identity is not None:
            self._adopt_conversation_branch(
                state,
                ConversationBranch(
                    session_id=fork_session_id,
                    parent_session_id=binding.session_id,
                    fork_point_uuid=safe_uuid,
                    identity=identity,
                ),
            )
            return True, reply_to_user_message_id
        # No identity is recoverable (no env team, no bootstrap in the source
        # JSONL): the agent never had one, so the legacy priming is the only path.
        logger.warning(
            "[inline_fork] no recoverable identity route=%s source_session=%s; priming new bootstrap",
            state.route, binding.session_id,
        )
        lineage = self._ensure_state_lineage(state, session_id=binding.session_id)
        self._prime_obs_bootstrap(
            state,
            lineage=lineage,
            origin="inline_fork",
            is_fork=True,
            parent_session_id=binding.session_id,
            session_id=fork_session_id,
        )
        return True, reply_to_user_message_id

    def _resolve_agent_identity(
        self,
        state: TelegramSessionState,
        *,
        source_session_id: str | None,
    ) -> AgentIdentity | None:
        """Recover the existing identity of the agent on this route (vault-mngu).

        Order: the route's team env (the live identity), then the latest
        bootstrap recorded in the source session JSONL. Never derives a new
        root team key: ``root_team_key_for_lineage`` stamps the current time,
        which is exactly how inline forks used to mint new trees.
        """
        env = state.session_manager.sdk_env_overrides
        team_name = env.get("CLAUDE_CODE_TEAM_NAME", "").strip()
        agent_name = env.get("CLAUDE_CODE_AGENT_NAME", "").strip()
        lineage = tuple(state.agent_lineage or ())
        bootstrap = None
        if not (team_name and agent_name and lineage):
            bootstrap = find_latest_obs_bootstrap_for_session(
                session_id=source_session_id or state.session_id,
                cwd=self._config.vault_path,
            )
        if bootstrap is not None:
            team_name = team_name or (bootstrap.root_team_key or "").strip()
            agent_name = agent_name or (bootstrap.agent_name or "").strip()
            lineage = lineage or tuple(bootstrap.lineage or ())
        if not team_name or not lineage:
            return None
        if not agent_name:
            agent_name = team_name if len(lineage) <= 1 else agent_name_for_lineage(
                lineage, team_key=team_name,
            )
        return AgentIdentity(root_team_key=team_name, agent_name=agent_name, lineage=lineage)

    def _adopt_conversation_branch(
        self,
        state: TelegramSessionState,
        branch: ConversationBranch,
    ) -> None:
        """Make *branch* the route's active conversation without a new identity.

        No bootstrap is primed: the forked JSONL already carries the agent's own
        bootstrap in its copied history, so the agent sees nothing new and its
        team, agent name and inbox stay the same. The original session and its
        message bindings are untouched, so replying to a message on the original
        branch rewinds to it.
        """
        identity = branch.identity
        state.agent_lineage = identity.lineage
        state.session_manager.set_sdk_env_overrides({
            **state.session_manager.sdk_env_overrides,
            **self._build_team_worker_env(
                team_name=identity.root_team_key,
                agent_name=identity.agent_name,
            ),
        })
        state.pending_obs_bootstrap = None
        self._upsert_route_inbox_target(state)
        self._persist_state_for_route(state.route)
        logger.info(
            "[inline_fork] branch adopted route=%s team=%s agent=%s session=%s parent=%s fork_point=%s",
            state.route, identity.root_team_key, identity.agent_name,
            branch.session_id, branch.parent_session_id, branch.fork_point_uuid,
        )

    # ------------------------------------------------------------------
    # obs-145: the table of Telegram updates (see update_table.py)
    # ------------------------------------------------------------------
    def _open_update_table(self) -> None:
        if self._update_table is not None:
            return
        token = str(self._config.telegram_primary_bot_token or "")
        self._update_table = _updates.UpdateTable(
            _updates.door_path(), token.split(":", 1)[0] or "bot", self._update_table_trouble,
        )

    def record_updates(self, updates: list[dict]) -> None:
        """Save before confirmation. A damaged door leaves this batch at Telegram."""
        if self._update_table is not None:
            # Resolve Telegram command syntax and tree membership before taking
            # the writer lock. The transaction itself looks up current owners.
            admission = {u['update_id']: self._admission(u['message']) for u in updates
                         if u.get('message')} if _updates.delivering() else {}
            self._repeated_updates |= self._update_table.put(updates, admission=admission)

    def _admission(self, message: dict):
        sender = (message.get('from') or {}).get('id')
        if sender is None or not self._is_authorized(sender):
            return None
        command = _updates.command_of(message)
        if command is None:
            return 'transcribing' if message.get('voice') else 'normalizing'
        if command not in _updates.STOP_COMMANDS or not self._addresses_this_bot(message):
            return None
        route = TelegramRoute(message['chat']['id'], _updates._topic_of(message))
        scope = _schedule_scope.parse_scope_args(message['text'].split()[1:]).scope
        if command == 'stop' and scope in ('all', 'chat'):
            return [(None if scope == 'all' else route.chat_id, _updates.ANY_TOPIC)]
        routes = {route}
        current = self._states_by_route.get(route)
        if command != 'stop' and current:
            targets = self._tree_stop_snapshot(state=current, scope=command.split('_')[1])[0]
            routes.update(state.route for state in targets)
        return [(r.chat_id, r.thread_id) for r in routes]

    async def screen_update(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        """Runs before every handler: drop repeats; a command is done before it runs."""
        repeated = update.update_id in self._repeated_updates and id(update) not in self._replayed_updates
        self._repeated_updates.discard(update.update_id)
        # Dropped only when it is dealt with or already on its way: without the
        # table Telegram's own redelivery would have been handled.
        if repeated and self._update_table is not None and _updates.delivering() and (
            update.update_id in self._sent_again or self._update_table.is_done(update.update_id)
        ):
            logger.info("[update_table] repeated update dropped id=%s", update.update_id)
            raise ApplicationHandlerStop
        message = update.message
        if self._update_table is None or message is None or not message.text or not message.entities:
            return
        command = _updates.command_of(message.to_dict())
        # A /stop is done only when it has been carried out: twice is harmless, never is not.
        if command is not None and command not in _updates.STOP_COMMANDS:
            self._update_table.done_update(update.update_id, "command")

    async def settle_update(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        """Runs after every handler: what is not for an agent is dealt with now."""
        self._replayed_updates.pop(id(update), None)
        if update.update_id in self._claimed_updates:
            self._claimed_updates.discard(update.update_id)
        elif self._update_table is not None:
            self._update_table.done_update(update.update_id, "handled")

    def _updates_done(self, chat_id: int, message_ids, why: str) -> None:
        if self._update_table is not None:
            self._update_table.done_messages(chat_id, message_ids, why)

    def _updates_stopped(self, chat_id: int | None, topic: object, *, before: int) -> None:
        if self._update_table is not None:
            self._update_table.stop(chat=chat_id, topic=topic, before=before)

    def _updates_joined(self, first: Update, message_ids: list[int]) -> bool:
        if self._update_table is None or len(message_ids) < 2:
            return True
        message = first.effective_message
        return self._update_table.group(message.chat_id, message.message_id, message_ids) or not _updates.delivering()

    def _same_side_of_stop(self, first: Update, following: Update) -> bool:
        """Parts from before and after a /stop never become one message."""
        if self._update_table is None or not _updates.delivering():
            return True
        if (getattr(first.effective_message.reply_to_message, 'message_id', None) !=
                getattr(following.effective_message.reply_to_message, 'message_id', None)):
            return False
        return self._update_table.can_join(first.update_id, following.update_id)

    def _update_history(self, state: TelegramSessionState, message_id: int) -> tuple[bool, str]:
        """(it came before a stop or hold, the note it is delivered with)."""
        if self._update_table is None or not _updates.delivering():
            return False, ""
        stopped, came, tries = self._update_table.facts(state.route.chat_id, message_id)
        latched = state.hook_state.stop_latched_at
        before_stop = stopped or (latched is not None and came is not None and came < latched)
        note = ""
        if tries:
            what = "crashed" if self._restart_kind not in {"maintenance", "shutdown"} else "restarted"
            note = f"<system-note>OBS {what}; you may have read this already.</system-note>"
        return before_stop, note

    def _updates_begun(self, state: TelegramSessionState, message_ids: set[int]) -> None:
        """A turn began with these: from here they belong to OBS's resume, not to the table.

        Runs one loop step after the backend took them, when they have left the
        queue, so the snapshot written first holds the turn and not the queue.
        """
        self._snapshot_after_stop()
        self._updates_done(state.route.chat_id, message_ids, "turn_began")

    def _updates_first_turn(self, state: TelegramSessionState, message_id: int | None) -> None:
        """No session file yet: the message is done once the crash snapshot holds it for resume."""
        if message_id is None or self._crash_snapshot_task is None or self._crash_snapshot_task.done():
            return
        try:
            written = self.write_crash_snapshot()
        except Exception as exc:
            logger.warning("Snapshot at a first turn failed error=%s", type(exc).__name__)
            return
        if written is not None:
            self._updates_done(state.route.chat_id, [message_id], "turn_started")

    def _update_table_trouble(self, what: str) -> None:
        """Tell the agents who look after OBS, at most once an hour."""
        now = time.time()
        if now - getattr(self, "_update_table_alarm_at", 0.0) < 3600:
            return
        policy = ("OBS will not acknowledge updates it could not save." if _updates.delivering() else
                  "In watch mode, a hard crash may lose an update that was not saved.")
        self._alert_agents(
            "Telegram message table is failing",
            f"OBS could not use its table of Telegram updates (door.db): {what}. {policy} Check the file and the disk.",
            f"update-table:{int(now // 3600)}",
        )
        self._update_table_alarm_at = now

    def _alert_agents(self, summary: str, text: str, delivery_id: str) -> None:
        routes = json.loads(Path(os.environ.get(
            "OBS_ALERT_ROUTES", "/workspace/runtime/state/alert-routes.json")).read_text())
        owner = routes.get("routes", {}).get("update-table") or routes["trunk"]
        from obs_agent.tools import append_inbox_entry_once

        task = asyncio.get_running_loop().create_task(append_inbox_entry_once(owner["team"], owner["agent"], {
            "from": "OBS", "summary": summary, "text": text,
            "timestamp": datetime.now(timezone.utc).isoformat(), "read": False,
        }, delivery_id=delivery_id))
        self._detached_wake_tasks.add(task)
        task.add_done_callback(self._detached_wake_tasks.discard)

    def _snapshot_after_stop(self) -> None:
        """Write the snapshot now: after a /stop, and when a turn has just begun."""
        if self._crash_snapshot_task is None or self._crash_snapshot_task.done():
            return
        try:
            self.write_crash_snapshot()
        except Exception as exc:
            logger.warning("Snapshot after stop failed error=%s", type(exc).__name__)

    def _addresses_this_bot(self, message: dict) -> bool:
        name = message['text'].split()[0].partition('@')[2]
        return not name or name.lower() == (getattr(self._primary_bot, 'username', None) or '').lower()

    def _carry_out_saved_stop(self, update_id: int, raw: dict) -> None:
        """A /stop that was on disk but not carried out. No await: nothing has been resumed yet."""
        message = raw["message"]
        command = _updates.command_of(message)
        sender = (message.get("from") or {}).get("id")
        if sender is not None and self._is_authorized(sender) and self._addresses_this_bot(message):
            chat_id = message["chat"]["id"]
            route = TelegramRoute(chat_id, _updates._topic_of(message))
            scope = _schedule_scope.parse_scope_args(message["text"].split()[1:]).scope
            current = self._get_state(route)
            if command == "stop" and scope == "all":
                states = [s for r, s in list(self._states_by_route.items())
                          if s.busy or r in self._pending_resume_entries or s.pending_messages]
                self._updates_stopped(None, _updates.ANY_TOPIC, before=update_id)
            elif command == "stop" and scope == "chat":
                states = [self._get_state(r) for r in self._routes_in_chat(chat_id)]
                self._updates_stopped(chat_id, _updates.ANY_TOPIC, before=update_id)
            else:
                states = (self._tree_stop_snapshot(state=current, scope=command.split("_")[1])[0]
                          if command != "stop" and current is not None else [])
                self._updates_stopped(chat_id, route.thread_id, before=update_id)
            if current is not None and current not in states:
                states.append(current)
            states = [state for state in states if state is not None]
            already_stopped = core_runner.stop_saved(states, self._core_stop_receipt(update_id))
            for state in states:
                self._updates_stopped(state.route.chat_id, state.route.thread_id, before=update_id)
                if state.route in already_stopped:
                    continue
                self._mark_stop_requested(state)
                self._mark_child_task_terminal_request(state.route, "stopped")
                state.pending_messages = [
                    _dc_replace(item, stopped=True) if getattr(item, "is_human", False) else item
                    for item in state.pending_messages
                ]
            logger.warning("[update_table] carried out a saved /%s id=%s routes=%d", command, update_id, len(states))
        self._update_table.done_update(update_id, "stop_carried_out")

    def send_saved_updates_again(self, app: Application) -> None:
        """At OBS's start: saved /stop commands first, then everything not yet dealt with.

        Must run right after start_maintenance_resume, without an await in
        between, so that no resumed turn has begun.
        """
        table = self._update_table
        if table is None:
            return
        if not _updates.delivering():
            self._report_undelivered()
            return
        for row in table.open_rows():
            try:
                raw = json.loads(row["raw"])
                command = _updates.command_of(raw["message"])
                if command is None:
                    continue
                if row["state"] == "new" and command in _updates.STOP_COMMANDS:
                    self._carry_out_saved_stop(row["id"], raw)
                    continue
                table.done_update(row["id"], "command_not_run")
                sender = (raw["message"].get("from") or {}).get("id")
                if sender is not None and self._is_authorized(sender):
                    self._tell(app.bot, TelegramRoute(row["chat"], row["topic"]), row["message"],
                               f"OBS restarted before it could carry out /{command}. Send it again if you still want it.")
            except Exception:
                logger.exception("[update_table] saved command failed id=%s", row["id"])
        voice_root = self._normalizer.voice_root
        sent = 0
        groups = {}
        for row in table.replay(self._resume_brings):
            groups.setdefault((row['chat'], row['lead']), []).append(row)
        for (chat, number), rows in groups.items():
            row = rows[0]
            try:
                raw = json.loads(row["raw"])
                if _updates.command_of(raw["message"]) is not None:
                    continue
                if (chat, row["lead"]) in self._resume_brings or (
                    voice_root is not None and (voice_root / str(chat) / str(number) / "pending.json").exists()
                ):
                    # The restart snapshot's queue or resume_pending_voice brings it.
                    self._sent_again.update(part['id'] for part in rows)
                    continue
                # A message waiting at a /stop starts no turn, so its starts do not count.
                if row["state"] == "new":
                    if row["tries"] >= _updates.MAX_TRIES:
                        table.done_messages(chat, [number], 'gave_up')
                        logger.error("[update_table] gave up on id=%s", row["id"])
                        self._tell(app.bot, TelegramRoute(chat, row["topic"]), number,
                                   f"OBS sent this message again at {_updates.MAX_TRIES} starts and it never got "
                                   "through, so it has given up on it. Please send it again if it still matters.")
                        continue
                    if not table.count_try(row["id"]):
                        continue  # a crash it causes could not be counted
                # A recorded group is one input. Replay its actual saved parts
                # together; a timer must not accidentally acknowledge a missing part.
                parts = [Update.de_json(json.loads(part['raw']), app.bot) for part in rows]
                self._sent_again.update(part['id'] for part in rows)
                self._replayed_updates[id(parts[0])] = parts
                app.update_queue.put_nowait(parts[0])
                sent += len(parts)
            except Exception:
                logger.exception("[update_table] could not send update again id=%s", row["id"])
        if sent:
            logger.warning("[update_table] sending %d saved update(s) again", sent)

    def _report_undelivered(self) -> None:
        """Watch mode: name what would have been delivered again (no text), then drop it."""
        table = self._update_table
        voice_root = self._normalizer.voice_root
        found: list[str] = []
        for row in table.open_rows():
            chat, number = row["chat"], row["message"]
            if (chat, row["lead"]) in self._resume_brings or (
                voice_root is not None and (voice_root / str(chat) / str(number) / "pending.json").exists()
            ):
                continue  # OBS's own resume brings it
            found.append(f"chat={chat} came={row['came']} message_id={number} state={row['state']}")
            logger.warning("[update_table] watch: would have delivered %s", found[-1])
            table.done_update(row["id"], "watched")
        if not found:
            return
        shown = "; ".join(found[:30]) + (f"; and {len(found) - 30} more in the log" if len(found) > 30 else "")
        try:
            self._alert_agents(
                "Messages a crash or restart left undelivered",
                f"Watch mode: OBS would have delivered {len(found)} message(s) again, and did not. {shown}",
                f"update-table-watch:{int(time.time())}",
            )
        except Exception:
            logger.warning("[update_table] could not send the watch alert", exc_info=True)

    def _tell(self, bot: Any, route: TelegramRoute, message_id: int, text: str) -> None:
        async def tell() -> None:
            try:
                await self._send_system_message(
                    route=route, bot=bot, reply_to_message_id=message_id, disable_notification=False, text=text,
                )
            except Exception:
                logger.warning("[update_table] could not tell route=%s", route)

        task = asyncio.create_task(tell())
        self._detached_wake_tasks.add(task)
        task.add_done_callback(self._detached_wake_tasks.discard)

    async def handle_message(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        """Handle an incoming Telegram message (entry point from handler)."""
        if update.effective_user is None:
            return
        if update.effective_message is None:
            return

        user_id = update.effective_user.id
        if not self._is_authorized(user_id):
            logger.warning("Unauthorized Telegram user: %d", user_id)
            return

        message = update.effective_message
        route = self._route_for_message(message)
        last_seen = self._last_inbound_message_id_by_route.get(route, 0)
        if id(update) in self._replayed_updates:
            # "Seen up to" is saved before delivery, so it cannot speak for a resent update.
            last_seen = 0
        pending_ids = self._pending_inbound_message_ids_by_route.setdefault(route, set())
        if message.message_id <= last_seen or message.message_id in pending_ids:
            logger.info(
                "Skipping duplicate/stale inbound at receipt route=%s message_id=%s last_seen=%s",
                route, message.message_id, last_seen,
            )
            return
        # obs-145: from here the update stays ``new`` until a turn took its message.
        update_id = getattr(update, "update_id", None)
        self._claimed_updates.add(update_id)
        # Admission must precede every await: normalization and buffer flushes
        # finish out of order, but cannot revoke an already received input.
        pending_ids.add(message.message_id)
        if user_id in self._config.direct_human_user_ids and update.effective_user.is_bot is False:
            username = getattr(update.effective_user, "username", None)
            self._remember_verified_name(user_id, username)
            self._outbox.prioritize(route, fresh=True)
        await self._ensure_background_poller(context.bot)
        # Cache the group chat title for General topic naming
        chat = getattr(message, "chat", None)
        if chat is not None:
            chat_title = getattr(chat, "title", None)
            if isinstance(chat_title, str) and chat_title.strip():
                self._chat_titles[message.chat_id] = chat_title.strip()
        await self._maybe_finalize_joined_allowed_user(
            chat_id=message.chat_id,
            joined_user_id=user_id,
            joined_username=self._coerce_username(update.effective_user),
        )
        route = self._route_for_message(message)
        state = self._get_state(route)
        if state is not None:
            state.last_bot = context.bot
        saved = self._replayed_updates.get(id(update), [])
        if len(saved) > 1:
            if message.media_group_id is not None:
                await self._process_media_group(saved, context)
            else:
                text = message.text
                for previous, following in zip(saved, saved[1:]):
                    a, b = previous.effective_message, following.effective_message
                    if b.message_id != a.message_id + 1 or len(a.text) < _FRAGMENT_MIN_PART_LENGTH:
                        text += '\n\n'
                    text += b.text
                await self._process_admitted_message(text, update, context,
                                                     last_message_id=saved[-1].effective_message.message_id)
            return
        if message.media_group_id is not None:
            media_group_key = (
                message.chat_id,
                user_id,
                route.thread_id,
                str(message.media_group_id),
            )
            if media_group_key not in self._media_group_receipt_ids:
                try:
                    self._media_group_receipt_ids[media_group_key] = await self._send_received_marker(
                        route=route,
                        bot=context.bot,
                        reply_to_message_id=message.message_id,
                    )
                except Exception:
                    logger.debug("Failed to send media-group receipt marker", exc_info=True)
                    self._media_group_receipt_ids[media_group_key] = []
            await self._media_group_buffer.add(update, context)
            return
        if message.text is not None:
            await self._fragment_buffer.add(update, context)
            return
        receipt_message_ids: list[int] = []
        try:
            receipt_message_ids = await self._send_received_marker(
                route=route,
                bot=context.bot,
                reply_to_message_id=message.message_id,
            )
        except Exception:
            logger.debug("Failed to send attachment receipt marker", exc_info=True)

        async def report_transcription_progress(text: str) -> None:
            try:
                status_id = await self._send_system_message(
                    chat_id=route.chat_id,
                    text=text,
                    route=route,
                )
            except Exception:
                logger.debug("Failed to send transcription progress", exc_info=True)
                return
            if isinstance(status_id, int):
                receipt_message_ids.append(status_id)

        async def normalize():
            if message.voice is not None:
                return await self._normalize_voice(update, context, report_transcription_progress)
            return await self._normalizer.normalize_update(update)

        normalized = await self._normalize_admitted(update, context, normalize)
        if normalized is None or not normalized.agent_text.strip():
            self._updates_done(message.chat_id, [message.message_id], "empty")
            pending_ids.discard(message.message_id)
            if not pending_ids and not (state and state.busy):
                self._outbox.finish(route)
            logger.info("Skipping empty normalized Telegram message id=%s", message.message_id)
            return
        await self._process_message(
            normalized.agent_text,
            update,
            context,
            inbound_admitted=True,
            pre_sent_status_message_ids=receipt_message_ids,
            user_warnings=normalized.user_warnings,
        )

    async def _normalize_admitted(self, update, context, normalize):
        # Never settle a failed normalization as handled or strand the next
        # text behind it. The raw group remains recoverable through the retry.
        try:
            return await normalize()
        except Exception:
            logger.warning('Retrying media normalization id=%s', update.update_id, exc_info=True)
        await asyncio.sleep(1)
        try:
            return await normalize()
        except Exception:
            logger.exception('Media normalization failed id=%s', update.update_id)
            message = update.effective_message
            await self._send_system_message(
                route=self._route_for_message(message), bot=context.bot,
                text='Media error: I could not read this message. Please send it again.',
                disable_notification=False, reply_to_message_id=message.message_id,
                key=f'media-error:{message.chat_id}:{message.message_id}',
            )
            return None

    async def _normalize_voice(
        self, update: Update, context: Any, progress: Callable[[str], Awaitable[None]],
    ) -> NormalizedInbound:
        """Transcribe a voice message so that a long wait or a restart cannot hide it.

        The update is saved until its text is ready, so the next start resumes it.
        The agent is told at once about a long one, and again if any is still not
        ready after ten minutes.
        """
        message = update.effective_message
        root = self._normalizer.voice_root
        pending = None
        to_dict = getattr(update, "to_dict", None)
        if root is not None and to_dict is not None:
            folder = root / str(message.chat_id) / str(message.message_id)
            pending = folder / 'pending.json'
            # Durable polling already owns this update, including on restart.
            # Only the previous, watch-only path needs a voice-specific file.
            if self._update_table is None or not _updates.delivering():
                folder.mkdir(parents=True, exist_ok=True)
                staged = folder / 'pending.json.part'
                staged.write_text(json.dumps(to_dict()), encoding='utf-8')
                staged.replace(pending)

        def notify(text: str) -> None:
            # A system notice, not his words: queued like any background update,
            # so a busy agent sees it mid-turn and an idle one is woken.
            state = self._get_state(self._route_for_message(message))
            if state is None:
                return
            where = f" Audio is saved under {pending.parent}." if pending else ""
            state.hook_state.enqueue(QueuedMessage(
                text=f"<system-note>\n{text}{where} The text follows as a separate message.\n</system-note>"
            ))

        work = asyncio.create_task(self._normalizer.normalize_update(
            update, transcription_progress=progress,
        ))
        try:
            seconds = voice_seconds(message.voice)
            if seconds > LONG_VOICE_SECONDS:
                notify(f"A long voice message, {round(seconds / 60)} min, has arrived and is being transcribed.")
            done, _ = await asyncio.wait({work}, timeout=_VOICE_ALERT_SECONDS)
            if not done:
                notify(
                    f"A voice message ({round(seconds / 60)} min) is still not transcribed after "
                    f"{round(_VOICE_ALERT_SECONDS / 60)} minutes."
                )
            normalized = await work
        finally:
            work.cancel()
        # From here it is an ordinary input, held like any typed message.
        if pending is not None:
            pending.unlink(missing_ok=True)
        return normalized

    def resume_pending_voice(self, bot: Any) -> None:
        """Finish the voice messages a restart interrupted."""
        root = self._normalizer.voice_root
        if root is None:
            return
        for pending in sorted(root.glob("*/*/pending.json"), key=lambda p: int(p.parent.name)):
            task = asyncio.create_task(self._resume_voice(pending, bot))
            self._voice_resumes.add(task)
            task.add_done_callback(self._voice_resumes.discard)

    async def _resume_voice(self, pending: Path, bot: Any) -> None:
        try:
            update = Update.de_json(json.loads(pending.read_text(encoding="utf-8")), bot)
            context = SimpleNamespace(bot=bot)
            message = update.effective_message
            # Telegram may hand the same update over again; take it once.
            self._pending_inbound_message_ids_by_route.setdefault(
                self._route_for_message(message), set(),
            ).add(message.message_id)
            logger.info("[voice] resuming transcription interrupted by a restart: %s", pending.parent)

            async def quiet(_text: str) -> None:
                return

            normalized = await self._normalize_voice(update, context, quiet)
            await self._process_message(
                normalized.agent_text, update, context,
                inbound_admitted=True, user_warnings=normalized.user_warnings,
            )
        except Exception:
            logger.exception("[voice] could not resume %s; its audio stays there", pending.parent)

    def _routes_in_chat(self, chat_id: int) -> list[TelegramRoute]:
        return [route for route in self._states_by_route if route.chat_id == chat_id]

    def _command_targets(
        self,
        *,
        route: TelegramRoute,
        args: list[str],
    ) -> tuple[list[TelegramSessionState], bool]:
        normalized_arg = ""
        if len(args) == 1:
            normalized_arg = args[0].strip().lower()
            # Telegram control clients sometimes send "/cmd all@botname";
            # treat that as the same scope selector as "/cmd all".
            if "@" in normalized_arg:
                normalized_arg = normalized_arg.split("@", 1)[0].strip()
        apply_all = len(args) == 1 and normalized_arg == "all"
        if apply_all:
            routes = self._routes_in_chat(route.chat_id)
            if route not in routes:
                routes.append(route)
            states = [self._get_state(candidate) for candidate in routes]
            return [state for state in states if state is not None], True
        state = self._get_state(route)
        return ([state] if state is not None else []), False

    def _route_tree_identity(
        self, route: TelegramRoute
    ) -> tuple[str, str, tuple[str, ...]] | None:
        """(root team, agent name, normalized lineage) of the agent behind *route*, if known.

        Used by scoped /unschedule so schedules of idle or cold descendants are found from the
        schedule store itself, not only from routes that are active now (vault-maw0).
        """
        state = self._states_by_route.get(route)
        key = self._route_inbox_target_keys_by_route.get(route)
        lineage: tuple[str, ...] = ()
        if state is not None and state.agent_lineage:
            lineage = tuple(
                normalize_lineage_name(item)
                for item in state.agent_lineage
                if isinstance(item, str) and normalize_lineage_name(item)
            )
        if key is not None and lineage:
            return key[0], key[1], lineage
        if state is not None:
            try:
                context_tuple = self._current_tree_context(state)
            except Exception:
                logger.debug("tree identity lookup failed route=%s", route, exc_info=True)
                context_tuple = None
            if context_tuple is not None:
                team_name, agent_name, raw_lineage = context_tuple
                return team_name, agent_name, tuple(
                    normalize_lineage_name(item)
                    for item in raw_lineage
                    if isinstance(item, str) and normalize_lineage_name(item)
                )
        if key is not None:
            return key[0], key[1], ()
        return None

    def _scoped_schedule_records(
        self,
        *,
        route: TelegramRoute,
        scope: str,
    ) -> tuple[list[_TopicScheduleRecord], str | None, str | None]:
        """Schedules in *scope* relative to the topic at *route*.

        Returns (records, tree team name or None, error text or None). ``all`` covers every
        stored schedule; ``chat`` every topic of this Telegram chat; ``tree``/``branch`` use the
        same lineage identity as /stop_tree and /stop_branch, plus the identity of each
        schedule's own route so schedules of idle or never-loaded descendants are included.
        """
        records = list(self._topic_schedules_by_id.values())
        if scope == "all":
            return records, None, None
        if scope == "chat":
            return [record for record in records if record.route.chat_id == route.chat_id], None, None
        state = self._get_state(route, create=False)
        if state is None:
            return [], None, "no agent tree identity found for this topic"
        context_tuple = self._current_tree_context(state)
        if context_tuple is None:
            return [], None, "no agent tree identity found for this topic"
        team_name, agent_name, raw_lineage = context_tuple
        lineage = tuple(
            normalize_lineage_name(item)
            for item in raw_lineage
            if isinstance(item, str) and normalize_lineage_name(item)
        )
        member_routes: set[TelegramRoute] = set()
        try:
            snapshot_states, _stale, _ = self._tree_stop_snapshot(state=state, scope=scope)
            member_routes.update(candidate.route for candidate in snapshot_states)
        except Exception:
            logger.debug("tree snapshot failed for scoped unschedule route=%s", route, exc_info=True)
        member_routes.add(route)
        selected: list[_TopicScheduleRecord] = []
        for record in records:
            if record.route in member_routes:
                selected.append(record)
                continue
            identity = self._route_tree_identity(record.route)
            if identity is None or identity[0] != team_name:
                continue
            if scope == "tree":
                selected.append(record)
            elif identity[1] == agent_name or _schedule_scope.lineage_in_branch(identity[2], lineage):
                selected.append(record)
        return selected, team_name, None

    async def _handle_scoped_unschedule(
        self,
        *,
        route: TelegramRoute,
        bot: Any,
        scope: str,
        include_protected: bool,
    ) -> str:
        """Delete schedules in *scope*, sparing responsibility-protected ones unless asked."""
        records, tree_team, error = self._scoped_schedule_records(route=route, scope=scope)
        if error is not None:
            return f"/unschedule {scope} unavailable: {error}"
        ownership = _schedule_scope.ScheduleOwnership.load(getattr(self._config, "vault_path", None))
        deleted: dict[str, list[tuple[str, str]]] = {}
        protected: list[tuple[str, str, _schedule_scope.Protection]] = []
        for record in sorted(records, key=lambda r: r.schedule_id):
            identity = self._route_tree_identity(record.route)
            record_tree = identity[0] if identity is not None else ""
            protection = ownership.protection(
                schedule_id=record.schedule_id,
                description=record.description,
                tree=tree_team if scope in ("tree", "branch") else record_tree or None,
            )
            if protection.protected and scope == "all" and not protection.reason.startswith("ongoing"):
                # Under "all" every tree is being swept, so tree ownership alone is no reason
                # to keep a schedule; only ongoing responsibilities are spared.
                protection = _schedule_scope.Protection(False, protection.owner_bead, protection.reason)
            if protection.protected and not include_protected:
                protected.append((record.schedule_id, record.description or "", protection))
                continue
            self._delete_topic_schedule(record.schedule_id)
            deleted.setdefault(record_tree, []).append((record.schedule_id, record.description or ""))
        logger.info(
            "[unschedule] scope=%s route=%s deleted=%d protected_kept=%d include_protected=%s",
            scope,
            route,
            sum(len(items) for items in deleted.values()),
            len(protected),
            include_protected,
        )
        return _schedule_scope.format_unschedule_report(
            scope=scope,
            deleted=deleted,
            protected=protected,
            load_errors=ownership.load_errors,
        )

    def _build_session_lines(self, state: TelegramSessionState) -> list[str]:
        task = self._find_task_by_child_route(state.route)
        route_key = self._route_inbox_target_keys_by_route.get(state.route)
        view = SessionViewContext(
            transport="Telegram", topic_title=state.topic_title,
            lineage=tuple(state.agent_lineage or ()),
            pending_bootstrap=state.pending_obs_bootstrap,
            team_name=(task.team_name if task else None) or (route_key[0] if route_key else None),
            agent_name=(task.agent_name if task else None) or (route_key[1] if route_key else None),
            task_id=task.task_id if task else None,
            task_status=task.status if task else None,
            origin=task.launch_tool_name if task else None,
            is_fork=task.is_fork if task else None,
            parent_session_id=task.parent_session_id_at_launch if task else None,
            parent_source_uuid=task.parent_source_uuid if task else None,
            head_uuid=self._session_heads.get(state.session_id or ""),
            chat_id=state.route.chat_id, thread_id=state.route.thread_id,
            busy=state.busy, pending_messages=len(state.pending_messages),
            active_children=len(state.active_fork_task_ids),
            schedule_count=len(self._schedule_ids_by_route.get(state.route, ())),
            notify_on_completion=state.notify_on_completion,
            inbox_wake_pending=state.inbox_wake_pending,
            state_db_path=str(self._config.telegram_state_db_path),
            timeout_ms=task.timeout_ms if task else None,
            max_turns=task.max_turns if task else None,
        )
        return format_session_info_lines(build_session_info(state.session_manager, view=view))

    def _current_tree_context(
        self,
        state: TelegramSessionState,
    ) -> tuple[str, str, tuple[str, ...]] | None:
        bootstrap = None
        if state.pending_obs_bootstrap:
            try:
                bootstrap = parse_obs_bootstrap_xml(state.pending_obs_bootstrap)
            except Exception:
                bootstrap = None
        if bootstrap is None:
            bootstrap = find_latest_obs_bootstrap_for_session(
                session_id=state.session_id,
                cwd=self._config.vault_path,
            )
        route_key = self._route_inbox_target_keys_by_route.get(state.route)
        lineage = state.agent_lineage
        if (not lineage) and bootstrap is not None and bootstrap.lineage:
            lineage = bootstrap.lineage
        env = state.session_manager.sdk_env_overrides
        team_name = (
            (bootstrap.root_team_key if bootstrap is not None else None)
            or env.get("CLAUDE_CODE_TEAM_NAME", "").strip()
            or (route_key[0] if route_key is not None else "")
        )
        agent_name = (
            (bootstrap.agent_name if bootstrap is not None else None)
            or env.get("CLAUDE_CODE_AGENT_NAME", "").strip()
            or (route_key[1] if route_key is not None else "")
        )
        if (not lineage) and team_name and agent_name:
            metadata = self._load_team_projection_metadata(team_name)
            member_lineage = metadata.get(agent_name, {}).get("lineage")
            if isinstance(member_lineage, list):
                lineage = tuple(
                    str(item).strip()
                    for item in member_lineage
                    if isinstance(item, str) and str(item).strip()
                )
        if not lineage:
            lineage = self._ensure_state_lineage(state, session_id=state.session_id)
        if not lineage:
            return None
        if not team_name or not agent_name:
            default_team_name, default_agent_name = self._default_team_projection(lineage)
            team_name = team_name or default_team_name
            agent_name = agent_name or default_agent_name
        return team_name, agent_name, tuple(lineage)

    @staticmethod
    def _fallback_tree_display_name(agent_name: str) -> str:
        normalized = agent_name.strip()
        if not normalized:
            return "unknown"
        match = re.match(r"^[0-9a-f]{10}-(.+)$", normalized)
        if match:
            normalized = match.group(1)
        else:
            match = re.match(r"^\d{4}-\d{2}-\d{2}-\d{2}-\d{2}-(.+)$", normalized)
            if match:
                normalized = match.group(1)
        return normalized.replace("-", " ")

    @staticmethod
    def _tree_chat_token(chat_id: int) -> str | None:
        chat_str = str(chat_id)
        if chat_str.startswith("-100"):
            return chat_str[4:]
        if chat_str.startswith("-"):
            return chat_str[1:]
        return None

    def _build_topic_link(self, route: TelegramRoute) -> str | None:
        chat_token = self._tree_chat_token(route.chat_id)
        if chat_token is None or route.thread_id is None:
            return None
        return f"https://t.me/c/{chat_token}/{route.thread_id}"

    @staticmethod
    def _notes_link(link: str, *, in_topic: bool = True) -> str:
        """The form of a topic or message link for use outside Telegram.

        Daniel 2026-12-24 (dffa1f25:bd79a65c): t.me inside Telegram, where tg:// asks him to
        confirm; tg:// from outside (Obsidian), where t.me goes through the browser. Without
        &thread= Telegram Lite opens the group's mixed feed instead of the topic. A message in
        General has no topic, and its link looks like a topic's: pass in_topic=False.
        """
        match = re.fullmatch(r"https://t\.me/c/(\d+)/(\d+)(?:/(\d+))?", link)
        if match is None:
            return link
        chat, first, message = match.groups()
        thread = f"&thread={first}" if in_topic else ""
        return f"tg://privatepost?channel={chat}&post={message or first}{thread}"

    def _agent_link_lines(self, key: str, notes_key: str, link: str) -> list[str]:
        """Both forms, for text an agent reads and may pass on."""
        return [f"{key}: {link} (use this in Telegram messages)",
                f"{notes_key}: {self._notes_link(link)} (use this in notes and files)"]

    def _tree_display_name_for_member(self, member: dict[str, Any], team_name: str) -> str:
        agent_name = str(member.get("agent_name") or "").strip()
        display_name = str(member.get("display_name") or agent_name).strip()
        lineage_length = member.get("lineage_length")
        if agent_name == team_name or lineage_length == 1:
            return format_root_display_name(team_name, display_name)
        return display_name

    def _tree_link_for_member(self, member: dict[str, Any], team_name: str) -> str | None:
        agent_name = str(member.get("agent_name") or "").strip()
        if not agent_name:
            return None
        record = self._resolve_team_worker_record(team_name=team_name, agent_name=agent_name)
        if record is not None:
            topic_link = self._build_topic_link(record.child_route)
            if topic_link:
                return topic_link
            anchor_id = record.child_completion_message_id or record.launch_child_message_id
            if anchor_id is not None:
                return self._build_message_link(record.child_route, anchor_id)
        state = self._resolve_route_inbox_target(team_name=team_name, agent_name=agent_name)
        if state is not None:
            topic_link = self._build_topic_link(state.route)
            if topic_link:
                return topic_link
            last_inbound_message_id = self._last_inbound_message_id_by_route.get(state.route)
            if last_inbound_message_id is not None:
                return self._build_message_link(state.route, last_inbound_message_id)
        topic_chat_id = member.get("topic_chat_id")
        topic_thread_id = member.get("topic_thread_id")
        if not isinstance(topic_chat_id, int) or not isinstance(topic_thread_id, int):
            return None
        return self._build_topic_link(
            TelegramRoute(chat_id=topic_chat_id, thread_id=topic_thread_id),
        )

    def _load_tree_members(
        self,
        *,
        team_name: str,
        current_agent_name: str,
        current_lineage: tuple[str, ...],
        current_route: TelegramRoute,
    ) -> dict[str, dict[str, Any]]:
        metadata = self._load_team_projection_metadata(team_name)
        inbox_dir = Path.home() / ".claude" / "teams" / team_name / "inboxes"
        all_agents: set[str] = set(metadata)
        if inbox_dir.is_dir():
            for path in inbox_dir.iterdir():
                if path.suffix == ".json" and path.stem:
                    all_agents.add(path.stem)
        if current_agent_name:
            all_agents.add(current_agent_name)

        members: dict[str, dict[str, Any]] = {}
        for agent_name in sorted(all_agents):
            entry = dict(metadata.get(agent_name) or {})
            entry["agent_name"] = agent_name
            members[agent_name] = entry

        for idx, display_name in enumerate(current_lineage):
            lineage = current_lineage[: idx + 1]
            agent_name = agent_name_for_lineage(lineage, team_key=team_name)
            entry = members.setdefault(agent_name, {"agent_name": agent_name})
            entry.setdefault("display_name", display_name)
            entry.setdefault("lineage", list(lineage))
            entry.setdefault("lineage_length", len(lineage))
            entry.setdefault("root_team_key", team_name)
            if idx > 0:
                entry.setdefault(
                    "parent_agent_name",
                    agent_name_for_lineage(lineage[:-1], team_key=team_name),
                )
                entry.setdefault("parent_display_name", current_lineage[idx - 1])
            if agent_name == current_agent_name:
                entry["topic_chat_id"] = current_route.chat_id
                entry["topic_thread_id"] = current_route.thread_id

        for agent_name, entry in members.items():
            entry.setdefault("display_name", self._fallback_tree_display_name(agent_name))
            if not isinstance(entry.get("lineage_length"), int):
                lineage = entry.get("lineage")
                if isinstance(lineage, list):
                    entry["lineage_length"] = len(lineage)
        return members

    def _member_activity_sort_key(self, member: dict[str, Any], agent_name: str) -> tuple[float, str]:
        candidates = [
            member.get("last_active_at"),
            member.get("last_activity_at"),
            member.get("completed_at"),
            member.get("created_at"),
            member.get("updated_at"),
        ]
        for candidate in candidates:
            if isinstance(candidate, (int, float)):
                return (-float(candidate), str(agent_name))
            if isinstance(candidate, str) and candidate.strip():
                try:
                    parsed = datetime.fromisoformat(candidate.replace("Z", "+00:00"))
                except ValueError:
                    continue
                return (-parsed.timestamp(), str(agent_name))
        return (0.0, str(agent_name))

    def _render_tree_html(
        self,
        *,
        team_name: str,
        current_agent_name: str,
        current_lineage: tuple[str, ...],
        members: dict[str, dict[str, Any]],
        mode: str,
    ) -> str:
        if mode == "ancestors":
            allowed = {
                agent_name_for_lineage(current_lineage[: idx + 1], team_key=team_name)
                for idx in range(len(current_lineage))
            }
        elif mode == "descendants":
            allowed = {
                agent_name
                for agent_name, member in members.items()
                if isinstance(member.get("lineage"), list)
                and tuple(member["lineage"][: len(current_lineage)]) == current_lineage
            }
            allowed.add(current_agent_name)
        elif mode == "children":
            allowed = {
                agent_name
                for agent_name, member in members.items()
                if str(member.get("parent_agent_name") or "") == current_agent_name
            }
            allowed.add(current_agent_name)
        else:
            allowed = set(members)

        children_by_parent: dict[str, list[str]] = {}
        root_names: list[str] = []
        for agent_name, member in members.items():
            if agent_name not in allowed:
                continue
            parent_agent_name = str(member.get("parent_agent_name") or "").strip()
            if parent_agent_name and parent_agent_name in allowed and parent_agent_name != agent_name:
                children_by_parent.setdefault(parent_agent_name, []).append(agent_name)
            else:
                root_names.append(agent_name)

        def _sort_key(agent_name: str) -> tuple[float, str]:
            return self._member_activity_sort_key(members[agent_name], agent_name)

        for child_names in children_by_parent.values():
            child_names.sort(key=_sort_key)
        root_names = sorted(set(root_names), key=_sort_key)

        def _label_html(
            agent_name: str,
            *,
            allow_link: bool,
            bold: bool = False,
        ) -> str:
            member = members[agent_name]
            display_name = self._tree_display_name_for_member(member, team_name)
            label = html.escape(display_name)
            if allow_link:
                link = self._tree_link_for_member(member, team_name)
                if link:
                    label = f'<a href="{html.escape(link, quote=True)}">{label}</a>'
            if bold:
                label = f"<b>{label}</b>"
            if agent_name == current_agent_name:
                label = f"{label} (current)"
            return label

        if mode == "ancestors":
            lineage_names = [
                agent_name_for_lineage(current_lineage[: idx + 1], team_key=team_name)
                for idx in range(len(current_lineage))
            ]
            lines = [
                f"- {_label_html(agent_name, allow_link=agent_name != current_agent_name, bold=agent_name == current_agent_name)}"
                for agent_name in lineage_names
                if agent_name in allowed
            ]
            return "\n".join(lines)

        if mode == "descendants" and current_agent_name in allowed:
            header_agent_name = current_agent_name
        else:
            root_agent = agent_name_for_lineage(current_lineage[:1], team_key=team_name)
            if root_agent in allowed:
                header_agent_name = root_agent
            elif root_names:
                header_agent_name = root_names[0]
            else:
                return ""

        body_roots = list(children_by_parent.get(header_agent_name, []))
        if mode == "tree":
            for root_name in root_names:
                if root_name != header_agent_name and root_name not in body_roots:
                    body_roots.append(root_name)

        lines: list[str] = []

        def _walk(agent_name: str, depth: int) -> None:
            indent = "\u00A0" * (4 * depth)
            lines.append(
                f"{indent}- {_label_html(agent_name, allow_link=agent_name != current_agent_name)}"
            )
            for child_name in children_by_parent.get(agent_name, []):
                _walk(child_name, depth + 1)

        for root_name in body_roots:
            _walk(root_name, 0)

        header = _label_html(
            header_agent_name,
            allow_link=header_agent_name != current_agent_name,
            bold=True,
        )
        if not lines:
            return header
        return f"{header}\n\n" + "\n".join(lines)

    async def _handle_tree_view(
        self,
        *,
        update: Update,
        context: ContextTypes.DEFAULT_TYPE,
        mode: str,
    ) -> None:
        if update.effective_user is None or update.effective_message is None:
            return
        if not self._is_authorized(update.effective_user.id):
            return

        route = self._route_for_message(update.effective_message)
        state = self._get_state(route)
        if state is None:
            return
        state.last_bot = context.bot
        context_tuple = self._current_tree_context(state)
        if context_tuple is None:
            await self._send_system_message(
                route=route,
                bot=context.bot,
                text="tree unavailable: no OBS lineage/bootstrap found for this topic",
                disable_notification=True,
                reply_to_message_id=update.effective_message.message_id,
            )
            return
        team_name, current_agent_name, current_lineage = context_tuple
        members = self._load_tree_members(
            team_name=team_name,
            current_agent_name=current_agent_name,
            current_lineage=current_lineage,
            current_route=route,
        )
        html_text = self._render_tree_html(
            team_name=team_name,
            current_agent_name=current_agent_name,
            current_lineage=current_lineage,
            members=members,
            mode=mode,
        )
        if not html_text:
            await self._send_system_message(
                route=route,
                bot=context.bot,
                text="tree unavailable: no team members found",
                disable_notification=True,
                reply_to_message_id=update.effective_message.message_id,
            )
            return
        await self._send_html(
            route=route,
            bot=context.bot,
            html_text=html_text,
            disable_notification=True,
            reply_to_message_id=update.effective_message.message_id,
        )

    async def handle_tree(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        await self._handle_tree_view(update=update, context=context, mode="tree")

    async def handle_tree_descendants(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        await self._handle_tree_view(update=update, context=context, mode="descendants")

    async def handle_tree_children(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        await self._handle_tree_view(update=update, context=context, mode="children")

    async def handle_tree_ancestors(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        await self._handle_tree_view(update=update, context=context, mode="ancestors")

    async def handle_tree_alias_command(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        text = (update.effective_message.text or "").strip().lower() if update.effective_message is not None else ""
        mode = "tree"
        if text.startswith("/tree-ancestors"):
            mode = "ancestors"
        elif text.startswith("/tree-children"):
            mode = "children"
        elif text.startswith("/tree-") or text.startswith("/tree-descendants"):
            mode = "descendants"
        await self._handle_tree_view(update=update, context=context, mode=mode)

    async def handle_priority(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        """A command is never model input. Look up existing routes without creating one."""
        user, message = update.effective_user, update.effective_message
        if (user is None or message is None or user.is_bot is not False
                or not self._is_authorized(user.id) or user.id not in self._config.direct_human_user_ids):
            return
        origin = self._route_for_message(message)
        args = list(context.args or ())
        queue = args.pop(0).lower() if args and args[0].lower() in {"telegram", "cap", "local", "all"} else "all"
        target = args[0] if args else None
        matches = []
        for route, state in self._states_by_route.items():
            if route.chat_id != origin.chat_id:
                continue
            key = self._route_inbox_target_keys_by_route.get(route)
            if (route == origin if target is None else
                    str(route.thread_id or 0) == target if target.isdecimal() else
                    key is not None and key[1] == target):
                matches.append(state)
        if len(args) > 1 or len(matches) != 1:
            feedback = "No unique target in this chat. Use /priority [telegram|cap|local|all] [topic number or exact agent name]."
        else:
            state = matches[0]
            route = state.route
            details = []
            if queue in ("all", "telegram"):
                active = state.busy or route in self._pending_resume_entries
                n = self._outbox.prioritize(route, fresh=True, active=active)
                details.append(f"Telegram promoted {n} pending" + (" and current work" if active else "")
                               if n or active else "Telegram has no pending work")
            if queue in ("all", "cap"):
                waiting = [k for k, r in self._cli_waiter_routes.items() if r == route]
                for token in waiting:
                    self._cli_boost_seq += 1
                    self._cli_boosts[token] = self._cli_boost_seq
                details.append("Cap waiter promoted within limits" if waiting else "No waiting start")
            if queue in ("all", "local"):
                if not state.busy:
                    details.append("No current local work")
                elif state.session_manager.promote_local_turn():
                    details.append("Local priority requested for pending admission. Already submitted requests are unchanged")
                else:
                    details.append("Local priority unavailable for this route")
            feedback = f"Topic {route.thread_id or 0}. " + ". ".join(details) + "."
        await self._send_system_message(route=origin, bot=context.bot, text=feedback,
                                        disable_notification=True, reply_to_message_id=message.message_id)

    async def handle_help(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        """Handle /help - show concise command usage."""
        if update.effective_user is None or update.effective_message is None:
            return
        if not self._is_authorized(update.effective_user.id):
            return
        route = self._route_for_message(update.effective_message)
        await self._send_system_message(
            route=route,
            bot=context.bot,
            text=_TELEGRAM_HELP_TEXT,
            disable_notification=True,
            reply_to_message_id=update.effective_message.message_id,
        )

    async def handle_unknown_command(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        """Handle unrecognized slash commands with usage guidance."""
        if update.effective_user is None or update.effective_message is None:
            return
        if not self._is_authorized(update.effective_user.id):
            return
        text = str(getattr(update.effective_message, "text", "") or "").strip()
        command = text.split(maxsplit=1)[0] if text else "command"
        route = self._route_for_message(update.effective_message)
        await self._send_system_message(
            route=route,
            bot=context.bot,
            text=f"unknown command: {command}\nUse /help for usage.",
            disable_notification=True,
            reply_to_message_id=update.effective_message.message_id,
        )

    async def handle_clear(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        """Handle /clear - reset current topic or all topics in the current chat."""
        if update.effective_user is None or update.effective_message is None:
            return
        if not self._is_authorized(update.effective_user.id):
            return

        await self._ensure_background_poller(context.bot)
        route = self._route_for_message(update.effective_message)
        states, apply_all = self._command_targets(route=route, args=context.args)
        has_schedules = (
            any(bool(self._schedule_ids_by_route.get(state.route, set())) for state in states)
            if apply_all
            else bool(self._schedule_ids_by_route.get(route, set()))
        )
        for state in states:
            state.last_bot = context.bot
            state.hook_state.interrupt_flag = True
            state.hook_state.pause_queue_delivery = False
            self._mark_child_task_terminal_request(state.route, "failed")
            await self._cancel_route_fork_tasks(state.route, status="failed", child_only=True)

        for state in states:
            lock = self._get_route_lock(state.route)
            async with lock:
                await self._reset_route_state(state, discard_delivery=True)

        await self._send_system_message(
            route=route,
            bot=context.bot,
            text=(
                (
                    "all topic sessions cleared; schedules were kept; agent identities were kept. "
                    "Use /unschedule all to remove schedules across this chat."
                )
                if apply_all and has_schedules
                else (
                    "session cleared; schedule was kept; agent identity was kept. Use /unschedule to remove this topic schedule."
                    if has_schedules
                    else (
                        "all topic sessions cleared; agent identities were kept"
                        if apply_all
                        else "session cleared; agent identity was kept"
                    )
                )
            ),
            disable_notification=True,
        )

    async def handle_effort(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE,
    ) -> None:
        """Inspect/select per-topic effort, safely between turns."""
        from obs_agent.effort import EFFORT_USAGE

        if update.effective_user is None or update.effective_message is None:
            return
        if not self._is_authorized(update.effective_user.id):
            return
        await self._ensure_background_poller(context.bot)
        route = self._route_for_message(update.effective_message)
        state = self._get_state(route)
        if state is None:
            return
        state.last_bot = context.bot
        args = list(context.args or [])
        async with self._get_route_lock(route):
            if not args:
                response = (f"effort: {state.session_manager.effective_effort}; "
                            f"model: {state.session_manager.effective_model}\n"
                            f"usage: {EFFORT_USAGE}")
            elif len(args) != 1:
                response = f"usage: {EFFORT_USAGE}"
            elif state.busy or state.pending_messages or not state.hook_state.message_queue.empty():
                response = "effort unchanged: wait for the active/queued work to finish, or /stop first"
            else:
                try:
                    effort = await state.session_manager.set_effort(args[0])
                except ValueError as exc:
                    response = f"{exc}. usage: {EFFORT_USAGE}"
                else:
                    self._persist_state_for_route(route)
                    response = f"effort selected: {effort}; applies on the next turn (conversation kept)"
        await self._send_system_message(
            route=route, bot=context.bot, text=response, disable_notification=True,
        )

    async def handle_model(
        self,
        update: Update,
        context: ContextTypes.DEFAULT_TYPE,
    ) -> None:
        """Handle /model - select the model before a session's first message."""
        if update.effective_user is None or update.effective_message is None:
            return
        if not self._is_authorized(update.effective_user.id):
            return

        await self._ensure_background_poller(context.bot)
        route = self._route_for_message(update.effective_message)
        state = self._get_state(route)
        if state is None:
            return
        state.last_bot = context.bot

        args = [str(arg).strip() for arg in context.args if str(arg).strip()]
        if len(args) != 1:
            await self._send_system_message(
                route=route,
                bot=context.bot,
                text=(
                    "usage: /model <model|inherit>; examples: "
                    "/model gpt, /model gpt[200k], /model sonnet[1m]"
                ),
                disable_notification=True,
            )
            return

        requested = args[0]
        lock = self._get_route_lock(route)
        async with lock:
            session_started = (
                state.busy
                or state.session_id is not None
                or bool(state.pending_messages)
                or not state.hook_state.message_queue.empty()
            )
            if session_started:
                response = (
                    "model is locked for this active session; use /clear or /new, "
                    "then /model before sending the first message"
                )
            else:
                state.session_manager.model_override = (
                    None if requested.lower() == "inherit" else model_request(requested)
                )
                effective_model = normalize_model_for_claude_code(
                    state.session_manager.effective_model
                )
                state.hook_state.effective_model = effective_model
                self._persist_state_for_route(route)
                response = (f"model selected for next session: {effective_model}; "
                            f"effort: {state.session_manager.effective_effort}")

        await self._send_system_message(
            route=route,
            bot=context.bot,
            text=response,
            disable_notification=True,
        )

    async def handle_new(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        """Handle /new - reset current topic into a new trunk identity."""
        if update.effective_user is None or update.effective_message is None:
            return
        first_arg = str(context.args[0]).strip().lower() if context.args else ""
        if first_arg == "-group":
            await self.handle_new_group_alias(update, context)
            return
        if first_arg == "-bot":
            await self.handle_new_bot_alias(update, context)
            return
        raw_text = str(getattr(update.effective_message, "text", "") or "").strip()
        if re.match(_NEW_GROUP_ALIAS_PATTERN, raw_text):
            await self.handle_new_group_alias(update, context)
            return
        if re.match(_NEW_BOT_ALIAS_PATTERN, raw_text):
            await self.handle_new_bot_alias(update, context)
            return
        if not self._is_authorized(update.effective_user.id):
            return

        await self._ensure_background_poller(context.bot)
        route = self._route_for_message(update.effective_message)
        state = self._get_state(route)
        if state is None:
            return
        state.last_bot = context.bot
        requested = " ".join(context.args).strip() or None
        new_title, chosen_emoji, chosen_icon = await self._resolve_new_topic_visibility(
            state=state,
            bot=context.bot,
            raw_args=requested,
        )

        state.hook_state.interrupt_flag = True
        state.hook_state.pause_queue_delivery = False
        self._mark_task_terminal_request(state.route, "failed")
        await self._cancel_route_fork_tasks(state.route, status="failed")

        lock = self._get_route_lock(state.route)
        async with lock:
            self._remove_route_inbox_target(state.route)
            state.agent_lineage = None
            state.pending_obs_bootstrap = None
            await self._reset_route_state(state, discard_delivery=True)
            if self._default_new_chat_hooks is not None:
                state.session_manager.user_hooks = dict(self._default_new_chat_hooks)
            await self._apply_topic_visibility(
                route=route,
                bot=context.bot,
                title=new_title,
                icon_custom_emoji_id=chosen_icon,
            )
            self._prime_obs_bootstrap(
                state,
                lineage=(new_title,),
                origin="new_trunk",
                is_fork=False,
            )

        topic_label = new_title
        if chosen_emoji:
            topic_label = f"{chosen_emoji} {topic_label}"
        await self._send_system_message(
            route=route,
            bot=context.bot,
            text=f"new trunk session created: {topic_label}",
            disable_notification=True,
        )

    async def handle_new_group(
        self,
        update: Update,
        context: ContextTypes.DEFAULT_TYPE,
    ) -> None:
        """Handle /new_group - provision a fresh forum supergroup via the userbot."""
        raw_args = self._extract_command_args(
            update,
            context,
            command_names=("new_group",),
        )
        await self._run_userbot_command(
            update,
            context,
            action_name="new group",
            command_cb=lambda: self._provision_new_group(
                update=update,
                context=context,
                raw_args=raw_args,
            ),
        )

    async def handle_new_group_alias(
        self,
        update: Update,
        context: ContextTypes.DEFAULT_TYPE,
    ) -> None:
        """Handle /new-group raw-text alias."""
        raw_args = self._extract_command_args(
            update,
            context,
            command_names=("new-group", "new_group"),
        )
        await self._run_userbot_command(
            update,
            context,
            action_name="new group",
            command_cb=lambda: self._provision_new_group(
                update=update,
                context=context,
                raw_args=raw_args,
            ),
        )

    async def handle_new_bot(
        self,
        update: Update,
        context: ContextTypes.DEFAULT_TYPE,
    ) -> None:
        """Handle /new_bot - create a new sender bot via BotFather."""
        raw_args = self._extract_command_args(
            update,
            context,
            command_names=("new_bot",),
        )
        await self._run_userbot_command(
            update,
            context,
            action_name="new bot",
            command_cb=lambda: self._provision_new_bot(
                update=update,
                context=context,
                raw_args=raw_args,
            ),
        )

    async def handle_new_bot_alias(
        self,
        update: Update,
        context: ContextTypes.DEFAULT_TYPE,
    ) -> None:
        """Handle /new-bot raw-text alias."""
        raw_args = self._extract_command_args(
            update,
            context,
            command_names=("new-bot", "new_bot"),
        )
        await self._run_userbot_command(
            update,
            context,
            action_name="new bot",
            command_cb=lambda: self._provision_new_bot(
                update=update,
                context=context,
                raw_args=raw_args,
            ),
        )

    def _extract_command_args(
        self,
        update: Update,
        context: ContextTypes.DEFAULT_TYPE,
        *,
        command_names: tuple[str, ...],
    ) -> str | None:
        joined = " ".join(context.args).strip()
        if joined:
            return joined
        message = update.effective_message
        if message is None:
            return None
        text = str(getattr(message, "text", "") or "").strip()
        for command_name in command_names:
            pattern = rf"^/{re.escape(command_name)}(?:@[A-Za-z0-9_]+)?(?:\s+(.*))?\s*$"
            match = re.match(pattern, text)
            if match:
                extracted = (match.group(1) or "").strip()
                return extracted or None
        return None

    async def _run_userbot_command(
        self,
        update: Update,
        context: ContextTypes.DEFAULT_TYPE,
        *,
        action_name: str,
        command_cb,
    ) -> None:
        if update.effective_user is None or update.effective_message is None:
            return
        if not self._is_authorized(update.effective_user.id):
            return

        route = self._route_for_message(update.effective_message)
        started_text = self._userbot_command_started_text(action_name)
        await self._send_system_message(
            route=route,
            bot=context.bot,
            text=started_text,
            disable_notification=True,
            reply_to_message_id=update.effective_message.message_id,
        )
        try:
            result_text = await command_cb()
        except Exception as exc:
            logger.error("Telegram %s failed (%s)", action_name, type(exc).__name__)
            await self._report_command_error(update, context.bot, exc)
            return
        await self._send_system_message(
            route=route,
            bot=context.bot,
            text=result_text,
            disable_notification=True,
            reply_to_message_id=update.effective_message.message_id,
        )

    def _userbot_command_started_text(self, action_name: str) -> str:
        normalized = action_name.strip().lower()
        if normalized == "new bot":
            wait_target = "BotFather"
        elif normalized == "new group":
            wait_target = "Telegram"
        else:
            wait_target = "Telegram"
        return f"{action_name} started: waiting on {wait_target}; this can take a bit"

    def _build_userbot_provisioner(self) -> TelegramUserbotProvisioner:
        return TelegramUserbotProvisioner(self._config)

    def _coerce_username(self, user: Any) -> str | None:
        username = getattr(user, "username", None)
        if not isinstance(username, str):
            return None
        normalized = username.lstrip("@").strip()
        return normalized or None

    def _parse_new_group_request(self, raw_args: str | None) -> tuple[str | None, str]:
        if not raw_args or not raw_args.strip():
            raise RuntimeError("group title required: /new-group <group title>")
        try:
            parts = shlex.split(raw_args)
        except ValueError as exc:
            raise RuntimeError(f"invalid /new-group arguments: {exc}") from exc

        target_override: str | None = None
        idx = 0
        while idx < len(parts) and parts[idx].startswith("--"):
            option = parts[idx]
            if option == "--user":
                if idx + 1 >= len(parts):
                    raise RuntimeError("--user requires @handle or numeric id")
                target_override = parts[idx + 1].strip()
                idx += 2
                continue
            if option.startswith("--user="):
                target_override = option.partition("=")[2].strip()
                idx += 1
                continue
            raise RuntimeError(f"unsupported /new-group option: {option}")

        title = " ".join(parts[idx:]).strip()
        if not title:
            raise RuntimeError("group title required: /new-group <group title>")
        return target_override, title

    async def _provision_new_group(
        self,
        *,
        update: Update,
        context: ContextTypes.DEFAULT_TYPE,
        raw_args: str | None,
    ) -> str:
        if update.effective_user is None:
            raise RuntimeError("missing effective user")
        target_override, title = self._parse_new_group_request(raw_args)
        provisioner = self._build_userbot_provisioner()
        result = await provisioner.create_group(
            title=title,
            default_user_id=update.effective_user.id,
            default_username=self._coerce_username(update.effective_user),
            target_override=target_override,
        )
        target_label = (
            f"@{result.target_username}" if result.target_username
            else str(result.target_user_id) if result.target_user_id is not None
            else "unknown"
        )
        bot_label = ", ".join(f"@{username}" for username in result.added_bot_usernames) or "none"
        leave_label = "userbot left after setup" if result.creator_left else "userbot stayed as owner"
        layout_label = "list" if not result.forum_tabs_enabled else "tabs"
        folder_label = "not configured"
        if result.folder_title:
            folder_label = f"{result.folder_title}:{'added' if result.added_to_folder else 'unchanged'}"
        addlist_label = "not configured"
        if result.addlist_url:
            addlist_label = f"{result.addlist_url}:{'added' if result.added_to_addlist else 'unchanged'}"
        return (
            f"created group: {result.title} "
            f"(chat_id={result.chat_id}; target={target_label}; bots={bot_label}; forum_layout={layout_label}; "
            f"folder={folder_label}; addlist={addlist_label}; {leave_label})"
        )

    async def _provision_new_bot(
        self,
        *,
        update: Update,
        context: ContextTypes.DEFAULT_TYPE,
        raw_args: str | None,
    ) -> str:
        _ = update, context
        display_name = (raw_args or "").strip() or "Claudia"
        provisioner = self._build_userbot_provisioner()
        created = await provisioner.create_bot(display_name=display_name)
        await self._register_secondary_sender_bot(created.token)
        groups_text = "enabled" if created.groups_enabled else "not confirmed"
        privacy_text = "disabled" if created.privacy_disabled else "not confirmed"
        return (
            f"created bot: {created.username} "
            f"(display_name={created.display_name}; env_key={created.env_key}; groups={groups_text}; privacy={privacy_text})"
        )

    async def _register_secondary_sender_bot(self, token: str) -> None:
        primary = self._config.telegram_primary_bot_token
        if token == primary:
            return
        if token in self._config.telegram_bot_tokens:
            return
        await self._ensure_sender_pool()
        self._config.telegram_bot_tokens.append(token)
        new_sender = Bot(token=token)
        try:
            await new_sender.delete_my_commands()
        except Exception:
            logger.warning("Failed clearing commands on newly created secondary bot", exc_info=True)
        self._sender_bots.append(new_sender)

    async def handle_schedule(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        if update.effective_user is None or update.effective_message is None:
            return
        if not self._is_authorized(update.effective_user.id):
            return
        route = self._route_for_message(update.effective_message)
        await self._send_system_message(
            route=route,
            bot=context.bot,
            text="/schedule is not available from Telegram; ask an agent in a topic to schedule it (agents use CronCreate).",
            disable_notification=True,
            reply_to_message_id=update.effective_message.message_id,
        )

    async def handle_unschedule(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        """Handle /unschedule [branch|tree|all|chat] [--include-protected] (vault-maw0)."""
        if update.effective_user is None or update.effective_message is None:
            return
        if not self._is_authorized(update.effective_user.id):
            return

        route = self._route_for_message(update.effective_message)
        parsed = _schedule_scope.parse_scope_args(context.args)
        if parsed.scope == "chat":
            states, _ = self._command_targets(route=route, args=["all"])
            deleted = 0
            for state in states:
                schedule_ids = sorted(self._schedule_ids_by_route.get(state.route, set()))
                for schedule_id in schedule_ids:
                    self._delete_topic_schedule(schedule_id)
                    deleted += 1
            await self._send_system_message(
                route=route,
                bot=context.bot,
                text=(
                    f"unscheduled {deleted} schedule(s) across this chat"
                    if deleted > 0
                    else "no schedules attached to this chat"
                ),
                disable_notification=True,
            )
            return
        if parsed.scope in ("all", "tree", "branch"):
            text = await self._handle_scoped_unschedule(
                route=route,
                bot=context.bot,
                scope=parsed.scope,
                include_protected=parsed.include_protected,
            )
            for chunk in split_message(text):
                await self._send_system_message(
                    route=route,
                    bot=context.bot,
                    text=chunk,
                    disable_notification=True,
                )
            return

        schedule_ids = sorted(self._schedule_ids_by_route.get(route, set()))
        if not schedule_ids:
            await self._send_system_message(
                route=route,
                bot=context.bot,
                text="no schedules attached to this topic",
                disable_notification=True,
            )
            return

        if parsed.rest:
            target_id = parsed.rest[0].strip()
            record = self._topic_schedules_by_id.get(target_id)
            if record is None or record.route != route:
                await self._send_system_message(
                    route=route,
                    bot=context.bot,
                    text=f"no schedule found in this topic: {target_id}",
                    disable_notification=True,
                )
                return
            self._delete_topic_schedule(target_id)
            await self._send_system_message(
                route=route,
                bot=context.bot,
                text=f"unscheduled 1 schedule for this topic: {target_id}",
                disable_notification=True,
            )
        else:
            # Delete only the next upcoming schedule (soonest next_run_at)
            records = [
                self._topic_schedules_by_id[sid]
                for sid in schedule_ids
                if sid in self._topic_schedules_by_id
            ]
            # Sort by next_run_at; schedules without next_run_at go last
            records.sort(key=lambda r: r.next_run_at if r.next_run_at is not None else float("inf"))
            if records:
                next_record = records[0]
                self._delete_topic_schedule(next_record.schedule_id)
                await self._send_system_message(
                    route=route,
                    bot=context.bot,
                    text=f"unscheduled next upcoming schedule: {next_record.schedule_id}",
                    disable_notification=True,
                )
            else:
                await self._send_system_message(
                    route=route,
                    bot=context.bot,
                    text="no schedules attached to this topic",
                    disable_notification=True,
                )

    async def log_command_update(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        """Log every slash command before its handler runs (observer only)."""
        message = update.effective_message
        if message is None:
            return
        try:
            route = self._route_for_message(message)
        except Exception:
            route = None
        state = self._get_state(route, create=False) if route is not None else None
        logger.info(
            "[command] route=%s user_id=%s message_id=%s session_id=%s text=%r",
            route,
            update.effective_user.id if update.effective_user else None,
            message.message_id,
            state.session_id if state is not None else None,
            self._r38_log_text(route, message.text, 300),
        )

    def _queue_command_reply(self, message, text: str) -> None:
        route = self._route_for_message(message)
        with self._state_store.transaction():
            for chunk in split_message(text):
                self._outbox.put(route, chunk, None, False, message.message_id, system=True)
        self._ensure_typing(route.chat_id)

    async def handle_session(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        """Handle /session without starting a client or creating a persisted route."""
        if update.effective_user is None or update.effective_message is None:
            return
        if not self._is_authorized(update.effective_user.id):
            return
        if context.args:
            self._queue_command_reply(update.effective_message, "Usage: /session")
            return

        route = self._route_for_message(update.effective_message)
        state = self._get_state(route, create=False)
        if state is None:
            state = self._build_session_state(route)
            if self._default_new_chat_hooks is not None:
                state.session_manager.user_hooks = dict(self._default_new_chat_hooks)
        text = "\n".join(self._build_session_lines(state))
        self._queue_command_reply(update.effective_message, text)

    async def handle_report(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        """Handle /report [comment] - persist a debug case file for later analysis."""
        if update.effective_user is None or update.effective_message is None:
            return
        if not self._is_authorized(update.effective_user.id):
            return

        route = self._route_for_message(update.effective_message)
        comment = " ".join(context.args).strip()
        try:
            report_path = self._write_case_report(
                route=route,
                trigger_message_id=update.effective_message.message_id,
                trigger_user_id=update.effective_user.id,
                comment=comment,
            )
        except Exception as exc:
            logger.error("Failed writing /report case file (%s)", type(exc).__name__)
            await self._report_command_error(update, context.bot, exc)
            return

        await self._send_system_message(
            route=route,
            bot=context.bot,
            text=f"report saved: {report_path}",
            disable_notification=True,
            reply_to_message_id=update.effective_message.message_id,
        )

    async def _handle_scoped_stop(
        self,
        update: Update,
        context: ContextTypes.DEFAULT_TYPE,
        *,
        scope: str,
    ) -> None:
        if update.effective_user is None or update.effective_message is None:
            return
        if not self._is_authorized(update.effective_user.id):
            return

        route = self._route_for_message(update.effective_message)
        state = self._get_state(route)
        if state is None:
            return
        self._updates_stopped(route.chat_id, route.thread_id, before=update.update_id)
        for target in self._tree_stop_snapshot(state=state, scope=scope)[0]:
            self._updates_stopped(target.route.chat_id, target.route.thread_id, before=update.update_id)
        await self._ensure_background_poller(context.bot)
        states, stale, current_lineage = self._tree_stop_snapshot(
            state=state,
            scope=scope,
        )
        if current_lineage is None:
            await self._send_system_message(
                route=route,
                bot=context.bot,
                text=f"{scope} stop unavailable: no agent tree identity found",
                disable_notification=True,
            )
            return
        second_states, second_stale, _ = self._tree_stop_snapshot(
            state=state,
            scope=scope,
        )
        seen_routes = {candidate.route for candidate in states}
        states.extend(candidate for candidate in second_states if candidate.route not in seen_routes)
        stale += second_stale
        counts = await self._interrupt_scoped_states(states=states, bot=context.bot, update_id=update.update_id)
        self._snapshot_after_stop()
        attempted = sum(counts.values())
        logger.info(
            "Scoped interrupt via /stop_%s from user %d attempted=%d interrupted=%d inactive=%d stale=%d failed=%d",
            scope,
            update.effective_user.id,
            attempted,
            counts["interrupted"],
            counts["already_inactive"],
            stale,
            counts["failed"],
        )
        await self._send_system_message(
            route=route,
            bot=context.bot,
            text=(
                f"/stop_{scope}: interrupted {counts['interrupted']}; "
                f"already inactive {counts['already_inactive']}; "
                f"stale {stale}; failed {counts['failed']}"
            ),
            disable_notification=True,
        )

    async def handle_stop_branch(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        """Handle /stop_branch - interrupt this agent and recursive descendants."""
        await self._handle_scoped_stop(update, context, scope="branch")

    async def handle_stop_tree(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        """Handle /stop_tree - interrupt the complete root team tree."""
        await self._handle_scoped_stop(update, context, scope="tree")

    async def handle_stop(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        """Handle /stop - this topic; /stop all every tree; /stop chat every topic of this chat."""
        if update.effective_user is None or update.effective_message is None:
            return
        if not self._is_authorized(update.effective_user.id):
            return

        route = self._route_for_message(update.effective_message)
        parsed = _schedule_scope.parse_scope_args(context.args)
        # obs-145: before any await, so nothing sent after the stop is caught by it.
        if parsed.scope == "all":
            self._updates_stopped(None, _updates.ANY_TOPIC, before=update.update_id)
        else:
            self._updates_stopped(
                route.chat_id, _updates.ANY_TOPIC if parsed.scope == "chat" else route.thread_id,
                before=update.update_id,
            )
        await self._ensure_background_poller(context.bot)
        if parsed.scope == "all":
            # Every running agent in every tree (vault-maw0). Only routes with a live turn or a
            # connected client are touched: idle disconnected agents have nothing to stop, and
            # touching thousands of idle routes would only queue stale interrupt notices.
            states = [
                candidate
                for candidate in list(self._states_by_route.values())
                if candidate.busy
                or candidate.hook_state.execution_active
                or (candidate.session_manager._client is not None and candidate.session_manager._connected)
                # obs-113: a route still waiting for its restart resume is about to run.
                or candidate.route in self._pending_resume_entries
            ]
            if route not in {candidate.route for candidate in states}:
                current = self._get_state(route, create=False)
                if current is not None:
                    states.insert(0, current)
            counts = await self._interrupt_scoped_states(states=states, bot=context.bot, update_id=update.update_id)
            cancelled_tasks = await self._cancel_running_fork_tasks(status="stopped")
            self._snapshot_after_stop()
            logger.info(
                "Global interrupt via /stop all from user %d interrupted=%d inactive=%d failed=%d tasks=%d",
                update.effective_user.id,
                counts["interrupted"],
                counts["already_inactive"],
                counts["failed"],
                cancelled_tasks,
            )
            await self._send_system_message(
                route=route,
                bot=context.bot,
                text=(
                    f"/stop all (every tree): interrupted {counts['interrupted']}; "
                    f"already inactive {counts['already_inactive']}; failed {counts['failed']}; "
                    f"running agent tasks cancelled {cancelled_tasks}. "
                    "Schedules are untouched — /unschedule all removes them."
                ),
                disable_notification=True,
            )
            return
        states, apply_all = self._command_targets(
            route=route, args=["all"] if parsed.scope == "chat" else []
        )
        legacy_routes = {state.route for state in await self._stop_on_core(states, update_id=update.update_id)}
        interrupt_sent = 0
        for state in states:
            state.last_bot = context.bot
            if await self._request_route_interrupt(state, on_core=state.route not in legacy_routes):
                interrupt_sent += 1
            if apply_all:
                await self._cancel_route_fork_tasks(state.route, status="stopped")
            else:
                self._mark_child_task_terminal_request(state.route, "stopped")
        self._snapshot_after_stop()
        logger.info(
            "Interrupt via /stop from user %d all=%s sdk_interrupts=%d/%d",
            update.effective_user.id,
            apply_all,
            interrupt_sent,
            len(states),
        )
        await self._send_system_message(
            route=route,
            bot=context.bot,
            text="interrupt sent to all topics" if apply_all else "interrupt sent",
            disable_notification=True,
        )

    def _status_to_text(self, event: StatusEvent) -> str:
        if event.type == "queue_delivered":
            return ""
        return event.summary

    def _render_notification_status_html(self, event: StatusEvent) -> str:
        heading = event.summary.strip() or "notification"
        parts = [self._format_system_html(heading)]
        for line in event.messages or []:
            normalized = line.strip()
            if normalized:
                parts.append(self._format_status_html(normalized))
        return "\n".join(parts).strip()

    def _is_interrupt_marker_text(self, text: str) -> bool:
        normalized = text.strip()
        return (
            normalized.startswith("[Request interrupted by user")
            and normalized.endswith("]")
        )

    # Below this many characters per tool call, details say too little: use counts.
    _TOOL_DETAIL_MIN_CHARS = 60

    def _fit_tool_details(self, turn_items):
        """Shorten tool-call details so the whole turn fits one message, or None.

        Every call gets the same cap (calls shorter than it keep their full
        text, so the room they leave goes to the longer ones). The largest cap
        that still fits one message wins. None when even the minimum share does
        not fit, or there are no tool calls; the caller then shows counts.
        """
        tools = [i for i, item in enumerate(turn_items)
                 if isinstance(item, StatusEvent) and item.type == "tool_use"]
        if not tools:
            return None

        def capped(cap):
            out = list(turn_items)
            for i in tools:
                summary = turn_items[i].summary
                if len(summary) > cap:
                    out[i] = _dc_replace(turn_items[i], summary=summary[:cap - 1].rstrip() + "…")
            return out

        def fits(cap):
            return len(pack_html(self._render_turn_html(capped(cap)))) == 1

        low, high = self._TOOL_DETAIL_MIN_CHARS, max(len(turn_items[i].summary) for i in tools)
        if high <= low or not fits(low):
            return None
        while low < high:
            mid = (low + high + 1) // 2
            if fits(mid):
                low = mid
            else:
                high = mid - 1
        return capped(low)

    def _tool_turn_kind(self, turn_items) -> str | None:
        """How one model response joins a run's group of tool calls.

        "tools": only tool calls or thinking lines, joins the group (the CLI
        reports thinking as a turn of its own, which would otherwise split
        almost every group). "opens": interim text then tool calls, starts a
        new group. None: anything else, sent on its own.
        """
        seen_tool = seen_text = False
        for item in turn_items:
            if isinstance(item, StatusEvent) and item.type in ("tool_use", "thinking"):
                seen_tool = True
            elif not self._render_turn_html([item]):
                continue
            elif isinstance(item, TextEvent) and not seen_tool and not self._is_interrupt_marker_text(item.text):
                seen_text = True
            else:
                return None
        if not seen_tool:
            return None
        return "opens" if seen_text else "tools"

    def _fits_one_message(self, turn_items) -> bool:
        """Whether _flush_turn can show these items in one message with tool details."""
        return len(pack_html(self._render_turn_html(turn_items))) == 1 or self._fit_tool_details(turn_items) is not None

    def _render_turn_html(
        self, turn_items: list[TextEvent | StatusEvent], *, origin_markers: tuple[str, str] | None = None,
    ) -> str:
        parts: list[str] = []
        for item in turn_items:
            if isinstance(item, TextEvent):
                if self._is_interrupt_marker_text(item.text):
                    parts.append(self._format_system_html(item.text.strip()))
                    continue
                rendered = md_to_telegram_html(item.text)
                if rendered:
                    if origin_markers:
                        rendered = origin_markers[0] + rendered + origin_markers[1]
                    parts.append(rendered)
            elif isinstance(item, StatusEvent):
                if item.type == "notification":
                    rendered = self._render_notification_status_html(item)
                    if rendered:
                        parts.append(rendered)
                    continue
                status_text = self._status_to_text(item)
                if status_text.strip():
                    parts.append(self._format_status_html(status_text))
        return "\n".join(parts).strip()

    async def _send_html(
        self,
        *,
        route: TelegramRoute,
        bot,
        html_text: str,
        disable_notification: bool,
        reply_to_message_id: int | None = None,
        priority: int = _PRIORITY_ASSISTANT,
        max_attempts: int | None = None,
        notify_tag=None,
        tag_sent=None,
        force_first_notification: bool = False,
        origin_markers: tuple[str, str] | None = None,
        system: bool = False,
        binding: tuple[str, str, str] | None = None,
        key: str | None = None,
        members: tuple[str, ...] = (),
    ) -> list:
        text = html_text.strip() if html_text.strip() else "(no response)"
        chunks = pack_html(text, origin_markers)
        prepared = []
        skipped_chunk = object()
        force_pending = force_first_notification
        in_assistant = False
        answer_started = False
        # obs-143: only a final answer's own text may mention Daniel or Pati.
        # Statuses, tool calls, prompts, notices and interim text are sent with
        # their handles defused. What Telegram shows changes, not the history.
        people = set(self._config.direct_human_user_ids)
        names = {self._known_usernames[u] for u in people if self._known_usernames.get(u)}
        digests = {self._verified_names[u] for u in people if self._verified_names.get(u)}

        def defuse(part):
            return _redact_mentions(part, names=names, digests=digests, user_ids=people, is_html=True)

        async def send_chunk(text, parse_mode, reply):
            nonlocal force_pending, in_assistant, answer_started
            eligible = text
            next_origin = in_assistant
            if origin_markers:
                start, end = origin_markers
                had_marker = start in text or end in text
                segments = re.split(f"([{re.escape(start + end)}])", text)
                eligible_parts = []
                clean_parts = []
                for segment in segments:
                    if segment == start:
                        next_origin = True
                    elif segment == end:
                        next_origin = False
                    else:
                        clean_parts.append(segment if next_origin and notify_tag else defuse(segment))
                        eligible_parts.append(segment if next_origin else " ")
                text = "".join(clean_parts)
                eligible = "\n".join(eligible_parts)
                if not text.strip() or (
                    had_marker and parse_mode == ParseMode.HTML
                    and not re.sub(r"<[^>]+>", "", text).strip()
                ):
                    in_assistant = next_origin
                    return skipped_chunk
            elif not notify_tag:
                text = defuse(text)
            starts_answer = not answer_started and bool(eligible.strip())
            tagged = bool(notify_tag and await notify_tag(eligible, is_html=parse_mode == ParseMode.HTML))
            force_this_chunk = force_pending and bool(eligible.strip())
            notify = tagged or force_this_chunk
            prepared.append((text, parse_mode, disable_notification and not notify, reply))
            if notify and tag_sent:
                tag_sent(starts_answer)
            if starts_answer:
                answer_started = True
            in_assistant = next_origin
            if force_this_chunk:
                force_pending = False

        for chunk in chunks:
            await send_chunk(chunk, ParseMode.HTML, reply_to_message_id if not prepared else None)
        # Do not yield between parts, or commit a partial turn if storage fills.
        with self._state_store.transaction(on_disk=key is not None):
            tickets = [self._outbox.put(route, *part, system=system, binding=binding,
                                        key=f"{key}:{n}" if key else None) for n, part in enumerate(prepared)]
            if tickets and key and members:
                self._outbox.record_members(route, members, tickets[0])
        if tickets:
            self._ensure_typing(route.chat_id)
        return tickets

    async def _flush_turn(
        self,
        *,
        state: TelegramSessionState,
        bot,
        turn_items: list[TextEvent | StatusEvent],
        jsonl_uuid: str | None = None,
        members: tuple[str, ...] = (),
        error_key: str | None = None,
        deferred_bindings: list[tuple[int, str, str]] | None = None,
        notify_tag=None,
        tag_sent=None,
        force_first_notification: bool = False,
    ) -> None:
        if not turn_items:
            return
        html_text = self._render_turn_html(turn_items)
        if not html_text:
            return
        # Never combine distinct TurnEndEvent fork points. Keep the tool inputs
        # when they fit, but spend the space on the assistant's words first.
        # Daniel 2026-12-22 18:08Z: show what each tool call did, sharing one
        # message's characters across all calls; fall back to "Bash × 2"
        # counts only when there are too many calls for a useful share.
        if len(pack_html(html_text)) > 1:
            fitted = self._fit_tool_details(turn_items)
            if fitted is not None:
                turn_items = fitted
                html_text = self._render_turn_html(turn_items)
        if len(pack_html(html_text)) > 1:
            counts = {}
            compact = []
            for item in turn_items:
                if isinstance(item, StatusEvent) and item.type == 'tool_use':
                    # Generic tools use a JSON prefix; their inputs can be
                    # truncated, so the complete summary need not parse as JSON.
                    tool = re.match(r'^\{"tool":\s*"([^"\\]+)"', item.summary)
                    name = tool[1] if tool else item.summary.partition(':')[0].strip()
                    counts[name] = counts.get(name, 0) + 1
                else:
                    compact.append(item)
            if counts:
                compact.append(StatusEvent(type='tool_use', summary=', '.join(
                    name if count == 1 else f'{name} × {count}' for name, count in counts.items())))
                turn_items = compact
                html_text = self._render_turn_html(turn_items)
        binding = (state.session_id, jsonl_uuid, 'assistant') if state.session_id and jsonl_uuid else None
        # A row of an agent on the core has one place in the outbox, also when it's read again (obs-137.8).
        key = f"{state.route.chat_id}:{state.route.thread_id}:{jsonl_uuid}" if (
            jsonl_uuid and getattr(state.active_runner, "core", False)) else error_key
        logger.info(
            "[flush_turn] enqueue %d chars (%d items) route=%s",
            len(html_text), len(turn_items), state.route,
        )
        if "<tool_call>" in html_text or "&lt;tool_call&gt;" in html_text:
            logger.warning(
                "[flush_turn] textual tool call in assistant text (unparsed model tool call) "
                "route=%s session_id=%s model=%s",
                state.route, state.session_id, state.session_manager.effective_model,
            )
        present_chars = set(html_text)
        marker_chars = (
            chr(code)
            for start, end in ((0xE000, 0xF900), (0xF0000, 0xFFFFE), (0x100000, 0x10FFFE))
            for code in range(start, end)
            if chr(code) not in present_chars
        )
        markers = next(marker_chars, None), next(marker_chars, None)
        if None in markers:
            markers = None
        marked_html = self._render_turn_html(turn_items, origin_markers=markers)

        async def chunk_mentions(text, *, is_html):
            names, user_ids = _visible_mentions(text, is_html=is_html)
            return await notify_tag(names, user_ids) if notify_tag else False

        if markers is None:
            # With no unused marker, keep event origin by sending each item
            # separately rather than conflating status and assistant text.
            sent_messages = []
            force_pending = force_first_notification
            for item in turn_items:
                item_html = self._render_turn_html([item])
                if not item_html:
                    continue
                assistant_item = isinstance(item, TextEvent) and not self._is_interrupt_marker_text(item.text)
                sent_messages.extend(await self._send_html(
                    route=state.route, bot=bot, html_text=item_html,
                    disable_notification=True, priority=_PRIORITY_ASSISTANT,
                    notify_tag=chunk_mentions if assistant_item and notify_tag else None,
                    tag_sent=(lambda _starts: tag_sent(False)) if assistant_item and tag_sent else None,
                    force_first_notification=force_pending and assistant_item, binding=binding,
                    key=f"{key}.{turn_items.index(item)}" if key else None,
                ))
                if assistant_item:
                    force_pending = False
        else:
            sent_messages = await self._send_html(
                route=state.route,
                bot=bot,
                html_text=marked_html,
                disable_notification=True,
                priority=_PRIORITY_ASSISTANT,
                notify_tag=chunk_mentions if notify_tag else None,
                tag_sent=tag_sent,
                force_first_notification=force_first_notification,
                origin_markers=markers, binding=binding, key=key, members=members,
            )
            if binding:
                return
        session_id = state.session_id
        if not jsonl_uuid:
            logger.info(
                "[flush_turn] not mapping turn jsonl_uuid=%s session_id=%s turn_items=%d",
                jsonl_uuid,
                session_id,
                len(turn_items),
            )
            return
        for sent in sent_messages:
            message_id = self._sent_message_id(sent)
            if message_id is None:
                continue
            if session_id:
                self._record_message_binding(
                    route=state.route,
                    message_id=message_id,
                    jsonl_uuid=jsonl_uuid,
                    session_id=session_id,
                    role="assistant",
                )
            elif deferred_bindings is not None:
                deferred_bindings.append((message_id, jsonl_uuid, "assistant"))

    def _spark_night_role(self, state: TelegramSessionState) -> str | None:
        from obs_agent.spark_night import CHECK_INS_ROOT_ROUTE, PI_RUNNER_ROUTE

        if state.route == TelegramRoute(*CHECK_INS_ROOT_ROUTE):
            return "check-ins-root"
        return "pi" if state.route == TelegramRoute(*PI_RUNNER_ROUTE) or state.spark_night_pi else None

    async def _run_and_send(
        self,
        *,
        state: TelegramSessionState,
        user_text: str,
        bot,
        trigger_message: QueuedMessage | None = None,
        extra_pending: list[QueuedMessage] | None = None,
        trigger_status_message_ids: list[int] | None = None,
        triggered_schedule_id: str | None = None,
        source_id: str | None = None,
        suppress_completion_summary: bool = False,
        quiet_error: bool = False,
        direct_human: bool = False,
        resume_answer: bool = False,
    ) -> _RunOutcome:
        # obs-121: whose fork run this turn is; cleared so tasks spawned inside
        # this turn (e.g. a detached inbox wake) are not mistaken for it.
        fork_turn_task_id = _FORK_TURN_TASK_ID.get()
        _FORK_TURN_TASK_ID.set(None)
        takeover = self._pending_resume_entries.get(state.route) or self._superseded_resume_entries.get(state.route)
        saved_queue = self._resume_queue(takeover) if takeover else []
        pending_messages = saved_queue + list(state.pending_messages)
        if extra_pending:
            pending_messages.extend(extra_pending)

        if fork_turn_task_id and not _maint.is_resume_note(user_text):
            record = self._fork_tasks_by_id[fork_turn_task_id]
            # The child's visible notice changes on restart, its parent
            # generation does not. Reuse that generation across every resume.
            source_id = core_door.message_id('launch', fork_turn_task_id, record.launch_parent_message_id)
        async def retained(exc):
            # No runner owns the trigger yet. Put it back before the next
            # queued arrival, for the regular per-route retry with backoff.
            if not trigger_message or (trigger_message.telegram_message_id or 0) <= 0:
                raise exc
            if not any(item is trigger_message for item in pending_messages):
                pending_messages.append(trigger_message)
            state.pending_messages = pending_messages
            self._refresh_crash_snapshot('preflight_wait')
            if not quiet_error:
                await self._send_system_message(route=state.route, bot=bot, text=f'waiting: {exc}',
                                                disable_notification=True)
            return _RunOutcome(assistant_text='', failed=True, error=str(exc))

        starts = []
        if self._update_table and _updates.delivering():
            if trigger_message and (trigger_message.telegram_message_id or 0) > 0:
                import sqlite3
                from obs_agent.cli_runtime import inherit_continuation
                try:
                    current = self._update_table.current_session(state.route.chat_id, state.route.thread_id)
                    if current:
                        agent, leaf = current
                        if agent != leaf:
                            await asyncio.to_thread(inherit_continuation, agent, leaf, self._config.telegram_state_db_path)
                        if leaf != state.session_id:
                            await self._activate_route_session(state, leaf)
                except (core_door.DoorClosed, sqlite3.Error, OSError) as exc:
                    return await retained(exc)
            starts = [core_runner.as_message(item, state.route.chat_id).id for item in pending_messages
                      if item.callback_id or item.inbox_key]
            if source_id:
                starts.append(source_id)
            for mid in starts:
                self._update_table.reserve(state.route.chat_id, state.route.thread_id, mid)

        proceed, reply_to_message_id = await self._resolve_session_for_trigger(
            state=state,
            trigger_message=trigger_message,
            bot=bot,
        )
        if not proceed:
            if trigger_message is not None:
                self._updates_done(state.route.chat_id, [trigger_message.telegram_message_id], "refused")
            self._outbox.finish(state.route)
            state.pending_messages = [q for q in pending_messages if q is not trigger_message]
            return _RunOutcome(assistant_text="")
        logger.info(
            "[run_and_send] preflight route=%s session_id=%s trigger_message_id=%s schedule_id=%s pending=%d msg=%.80s",
            state.route,
            state.session_id,
            trigger_message.telegram_message_id if trigger_message else None,
            triggered_schedule_id,
            len(pending_messages),
            user_text,
        )
        try:
            await self._recover_route_session_if_needed(
                state=state,
                source="run_start",
            )
        except core_door.DoorClosed as exc:
            return await retained(exc)
        except Exception as exc:
            # Dead-topic fix (2026-10-12): never drop the turn silently. Tell the
            # topic once per (session, error); queued work stays owned by the route,
            # including messages a caller drained into extra_pending (obs-52 V1:
            # an idle inbox wake lost them when this preflight raised).
            state.pending_messages = pending_messages
            if trigger_message is not None:  # obs-145: the sender is told; not sent again at a later start
                self._updates_done(state.route.chat_id, [trigger_message.telegram_message_id], "turn_failed")
            error = f"{type(exc).__name__}: {exc}"
            key = (state.session_id, error)
            if self._recovery_failure_notified.get(state.route) != key:
                self._recovery_failure_notified[state.route] = key
                try:
                    await self._send_system_message(
                        route=state.route,
                        bot=bot,
                        text=(
                            exc.notice() if isinstance(exc, ContentRefusalLoopError) else
                            f"Session recovery failed for {state.session_id}, so this turn could not run "
                            f"({error}). Send /clear to start a fresh session in this topic."
                        ),
                        disable_notification=False,
                        reply_to_message_id=trigger_message.telegram_message_id if trigger_message else None,
                    )
                except Exception:
                    logger.exception("[jsonl_recovery_failed] could not notify route=%s", state.route)
            raise
        self._recovery_failure_notified.pop(state.route, None)

        # Keep queued work owned by the route until session preflight succeeds.
        # A cancelled/failed detached delivery can then retry without losing it.
        if takeover:
            self._restore_rechecks(takeover, saved_queue)
        try:
            core = await asyncio.to_thread(core_runner.core_of, state.session_manager)
        except core_door.DoorClosed as exc:
            return await retained(exc)
        if not core:
            for mid in starts:
                self._update_table.release(mid)
        if core and state.hook_state.post_stop_messages:
            pending_messages.extend(state.hook_state.post_stop_messages)
            state.hook_state.post_stop_messages = []
        state.pending_messages = []
        runner = core_runner.CoreRunner(
            state.session_manager, state.hook_state, core=core, chat=state.route.chat_id, topic=state.route.thread_id,
            pending_messages=pending_messages, trigger=trigger_message, timer=triggered_schedule_id, source_id=source_id,
            owner=self._update_table.owner if self._update_table and _updates.delivering() else None,
        ) if core else ConversationRunner(
            state.session_manager,
            state.hook_state,
            self._config,
            pending_messages=pending_messages,
            record_submission=self._record_callback_submission,
            reconcile_submission=self._reconcile_callback_writes,
            inbox_owners=self._own_inboxes(state),
            direct_human=direct_human,
            spark_night_role=self._spark_night_role(state),
        )
        state.active_runner = runner
        # obs-145: once the backend has a message, the table is done with it.
        def _on_accepted(items) -> None:
            if core:
                # Publish a new session only after its claim and inputs commit.
                self._bind_state_session(state)
                return
            ids = {item.telegram_message_id for item in items}
            if trigger_message is not None:
                ids.add(trigger_message.telegram_message_id)
            ids.discard(None)
            if ids:
                asyncio.get_running_loop().call_soon(self._updates_begun, state, ids)

        runner.on_accepted = _on_accepted

        def _store_remaining_pending() -> None:
            nonlocal interrupt_discarded_count
            remaining = runner.remaining_pending
            if state.hook_state.interrupt_requested:
                # vault-b22t: a stop ends the turn, never the queued input.
                first_store = interrupt_discarded_count is None
                interrupt_discarded_count = len(remaining)
                self._hold_kept_notices(state, remaining)
                if remaining and first_store:
                    logger.info(
                        "[run_and_send] Keeping %d queued message(s) after /stop route=%s",
                        len(remaining),
                        state.route,
                    )
            state.pending_messages = remaining

        turn_items: list[TextEvent | StatusEvent] = []
        deferred_bindings: list[tuple[int, str, str]] = []
        completion_sent = False
        event_count = 0
        turn_count = 0
        latest_turn_uuid: str | None = None
        interrupt_discarded_count: int | None = None
        submitted_callbacks: set[str] = set()
        captured_text_parts: list[str] = []
        answer_blocks: list[tuple[int, str]] = []
        other_text_parts: list[str] = []  # error placeholders and role-less text, never user-role
        turn_settled = False
        completion_notifies = direct_human
        human_input_delivered = direct_human or resume_answer
        if direct_human or any(item.direct_human for item in pending_messages):
            self._outbox.prioritize(state.route)
        failed = False
        error_text: str | None = None
        caught_exc: BaseException | None = None
        state.busy = True
        state.hook_state.execution_active = True
        superseded = self._pending_resume_entries.pop(state.route, None) or self._superseded_resume_entries.get(
            state.route
        )
        if superseded is not None:
            human_input_delivered |= superseded.answer_pending or any(q.direct_human for q in superseded.queued)
            if superseded.interactive_delivery or any(item.direct_human for item in superseded.queued):
                self._outbox.prioritize(state.route)
            # Kept (and carried by snapshots) until this turn's rows are in the
            # transcript; see _clear_superseded_resume.
            # The runner now owns these typed entries. Snapshot only
            # the cut-off prompt separately, avoiding a second queue copy.
            self._superseded_resume_entries[state.route] = _dc_replace(
                superseded, queued=[], parent_rechecks=[],
            )
            # obs-113: the route has a turn again, so its waiting resume is
            # done. What the resume would have carried (the restart note, the
            # cut-off turn's original request, messages queued before the
            # restart) is handed to this turn instead.
            logger.warning("[maintenance_restart] pending resume cleared: a turn started route=%s", state.route)
            # Part of this turn's own input, so it is in the transcript (and in
            # any later snapshot) exactly like the turn's trigger.
            if not core:
                user_text = self._superseded_resume_text(superseded) + "\n\n" + user_text
        state.last_bot = bot
        state.hook_state.interrupt_flag = False
        state.hook_state.interrupt_requested = False
        state.held_notices.clear()  # this turn takes the kept queue
        state.child_held_notices.clear()  # obs-127: and the held child notices
        state.turn_after_sequence = self._outbox.last_sequence()
        state.turn_floor_message_id = (
            trigger_message.telegram_message_id
            if trigger_message is not None and isinstance(trigger_message.telegram_message_id, int)
            else None
        )
        # A latched task stop (obs-2) survives turn starts: a turn that starts
        # without explicit new input stays marked stopped and cannot reconnect.
        state.hook_state.stop_requested_at = state.hook_state.stop_latched_at
        if state.hook_state.stop_requested_at is None:
            self._clear_revived_task_stop(state.route)
        state.hook_state.pause_queue_delivery = False
        run_user_text = user_text
        # A stop ends the prior turn, not the task described by the next message.
        state.hook_state.interrupt_notice_pending = False
        runner_events = None
        trigger_status_ids = list(trigger_status_message_ids or [])
        trigger_user_mapped = False
        pending_bootstrap_active: str | None = None

        def _completion_interrupt_count() -> int | None:
            if interrupt_discarded_count is not None:
                return interrupt_discarded_count
            if state.hook_state.interrupt_requested:
                return 0
            return None

        alerted_tags: set[str] = set()
        pending_tags: set[str] = set()
        last_answer_alerted = False

        async def _notify_tag(names: set[str], user_ids: set[int]) -> bool:
            pending_tags.clear()
            pending_tags.update(f"id:{user_id}" for user_id in user_ids.intersection(self._config.direct_human_user_ids))
            digests = {hashlib.sha256(name.casefold().encode()).hexdigest() for name in names}
            for user_id in self._config.direct_human_user_ids:
                username = self._known_usernames.get(user_id)
                # After a restart only the stored digest may be known yet.
                if (username and username.casefold() in names) or self._verified_names.get(user_id) in digests:
                    pending_tags.add(f"id:{user_id}")
            pending_tags.difference_update(alerted_tags)
            return bool(pending_tags)

        def _tag_sent(starts_answer: bool) -> None:
            nonlocal last_answer_alerted
            alerted_tags.update(pending_tags)
            if starts_answer and human_input_delivered:
                last_answer_alerted = True

        # One SDK assistant message can be commentary preceding a tool.
        # Keep the last text and its own UUID until another block establishes
        # that it was intermediate, or the submitted response actually ends.
        candidate = None

        # Daniel 2026-12-22 21:45Z: consecutive tool calls share one message,
        # "only when they're in same actual turn, differnt turns stay differnt".
        # Model responses that only call tools (the first may open with interim
        # text) are held and sent together; anything else this run sends, the
        # run's end, a launch notice for a child of this route, or the hold
        # time sends them first. A group is held at most
        # _TOOL_GROUP_HOLD_SECONDS from its first item, so a long steady run
        # of calls still shows progress (one message about every 20 s). The
        # message replies to the last call only.
        tool_group: list[TextEvent | StatusEvent] = []
        tool_group_ids: list[str] = []
        tool_group_timer: asyncio.Task | None = None
        # A timed send and the run's next send go out in order.
        tool_group_lock = asyncio.Lock()

        async def flush_tool_group() -> None:
            nonlocal tool_group, tool_group_ids, tool_group_timer
            timer, tool_group_timer = tool_group_timer, None
            if timer is not None and timer is not asyncio.current_task():
                timer.cancel()  # still sleeping: a timer that woke has already cleared itself
            async with tool_group_lock:
                if tool_group:
                    # Release only the committed prefix. A failed timer leaves
                    # everything for the next flush, including the final one.
                    items, ids = list(tool_group), tuple(tool_group_ids)
                    await self._flush_turn(
                        state=state, bot=bot, turn_items=items, members=ids,
                        jsonl_uuid=ids[-1] if ids else None, deferred_bindings=deferred_bindings,
                    )
                    del tool_group[:len(items)]
                    del tool_group_ids[:len(ids)]

        self._tool_group_flushers[state.route] = flush_tool_group

        async def _tool_group_timeout() -> None:
            try:
                await asyncio.sleep(_TOOL_GROUP_HOLD_SECONDS)
                await flush_tool_group()
            except asyncio.CancelledError:
                pass
            except Exception:
                logger.warning("[tool_group] timed send failed route=%s", state.route, exc_info=True)

        async def hold_or_flush(items: list[TextEvent | StatusEvent], mapped: str | None) -> None:
            nonlocal tool_group, tool_group_ids, tool_group_timer
            if not self._render_turn_html(items):
                # A tool result comes back as a turn end of its own with
                # nothing to show; it must not close the group (review F1).
                return
            kind = self._tool_turn_kind(items)
            if kind is None:
                await flush_tool_group()
                async with tool_group_lock:
                    await self._flush_turn(
                        state=state, bot=bot, turn_items=items,
                        jsonl_uuid=mapped, deferred_bindings=deferred_bindings,
                    )
                return
            if core and mapped and self._outbox.includes(state.route, mapped):
                return
            if kind == "opens" or (tool_group and not self._fits_one_message(tool_group + items)):
                await flush_tool_group()
            tool_group = tool_group + list(items)
            if mapped:
                tool_group_ids.append(mapped)
            if tool_group_timer is None:
                tool_group_timer = asyncio.create_task(_tool_group_timeout())

        async def flush_candidate(final: bool, ask: bool = False) -> None:
            nonlocal candidate, last_answer_alerted, tool_group, tool_group_ids
            await flush_tool_group()
            if candidate is None:
                return
            items, mapped = candidate
            candidate = None
            said = "".join(item.text for item in items if isinstance(item, TextEvent))
            held = not final and held_texts.refused(said, state.session_id)
            if ask and not held:
                try:
                    held = not await self._may_send_before_tool(state, said)
                except asyncio.CancelledError:
                    # The run ends here; its last flush sends the text and the tool line after it.
                    tool_group, tool_group_ids = [*items, *turn_items], [mapped] if mapped else []
                    raise
            if held:
                logger.info("[run_and_send] a text the try-first check refused stays unsent route=%s", state.route)
                items = [item for item in items if not isinstance(item, TextEvent)]
                if not self._render_turn_html(items):
                    return
            if final:
                alerted_tags.clear()
                pending_tags.clear()
                last_answer_alerted = False
            await self._flush_turn(
                state=state, bot=bot, turn_items=items, jsonl_uuid=mapped,
                deferred_bindings=deferred_bindings,
                notify_tag=_notify_tag if final else None,
                tag_sent=_tag_sent if final else None,
                force_first_notification=final and human_input_delivered,
            )

        async def _completion_should_notify() -> bool:
            # Queue and restart records do not identify which human sent the input.
            # A tag to someone else must never silence the human answer.
            return human_input_delivered and not last_answer_alerted

        def _completion_text() -> str:
            summary = self._build_completion_summary(
                state,
                triggered_schedule_id=triggered_schedule_id,
                interrupt_discarded_count=_completion_interrupt_count(),
            )
            return summary

        logger.info(
            "[run_and_send] START route=%s msg=%s",
            state.route, self._r38_log_text(state.route, user_text, 80),
        )
        _event_tap.emit_route("turn_start", self, state.route, state=state, trigger_message=trigger_message, schedule_id=triggered_schedule_id, text=user_text)

        tracker = None
        if getattr(state.session_manager, 'core_compare', False):
            from obs_agent import core_metrics
            tracker = await asyncio.to_thread(core_metrics.begin, state, bool(core))
        state.answer_pending = human_input_delivered
        state.inflight_user_text = user_text
        state.inflight_first_turn = not state.session_id
        if not core and state.inflight_first_turn and trigger_message is not None:
            self._updates_first_turn(state, trigger_message.telegram_message_id)
        try:
            if state.pending_obs_bootstrap is None and not self._session_heads.get(state.session_id or ""):
                had_lineage = state.agent_lineage is not None
                lineage = self._ensure_state_lineage(state)
                projection = self._state_inbox_projection(state)
                self._prime_obs_bootstrap(
                    state,
                    lineage=lineage,
                    origin="session_reset" if had_lineage else "trunk_start",
                    is_fork=False,
                    team_name=projection[0] if projection is not None else None,
                    agent_name=projection[1] if projection is not None else None,
                    session_id=state.session_id,
                )
            # The first connect happens here, before the runner marks the turn: a direct
            # human message must not wait on the live-CLI cap (P0 2026-12-03).
            state.session_manager.turn_direct_human = bool(direct_human)
            await self._wait_member_projection(self._route_inbox_target_keys_by_route.get(state.route))
            if core:
                await runner.prepare()
            else:
                await state.session_manager.get_client()
                self._bind_state_session(state)
            latest_session_bootstrap = None
            if state.pending_obs_bootstrap:
                latest_session_bootstrap = find_latest_obs_bootstrap_for_session(
                    session_id=state.session_id,
                    cwd=self._config.vault_path,
                )
            if state.pending_obs_bootstrap and (
                latest_session_bootstrap is None
                or latest_session_bootstrap.raw_xml != state.pending_obs_bootstrap
            ):
                # Fresh child/fork topics may inherit a parent session head before
                # their own bootstrap is written. Keep prepending the pending
                # bootstrap until the child session JSONL actually contains it.
                pending_bootstrap_active = state.pending_obs_bootstrap
                run_user_text = f"{pending_bootstrap_active}\n\n{run_user_text}"
            last_good_turn_uuid = self._session_heads.get(state.session_id or "")
            # Prepend server timestamp + context stats to user messages
            _now_str = datetime.now().astimezone().strftime("%Y-%m-%d %H:%M:%S %Z")
            _ctx_snapshot = build_context_snapshot(
                session_id=state.session_id,
                data=state.hook_state.last_result_data,
                context_window_estimate_tokens=self._context_window_tokens_for_state(
                    state,
                    self._config.context_window_estimate_tokens,
                ),
                cwd=self._config.vault_path,
            )
            _ctx_remaining = _ctx_snapshot.get("estimated_context_remaining_tokens", 0)
            _ctx_pct = _ctx_snapshot.get("estimated_context_remaining_pct", 0.0)
            _ctx_window = _ctx_snapshot.get("estimated_context_window_tokens", 0)
            if state.hook_state.last_result_data is not None:
                # Print the session's real context window next to the percentage so
                # agents never read the CLI capacity-selector suffix (e.g. [1m]) as
                # the served window.
                _ctx_line = (
                    f"\nContext: ~{_ctx_remaining:,} of {_ctx_window:,} "
                    f"tokens remaining ({_ctx_pct:.0f}%)"
                )
            else:
                _ctx_line = "\nContext: first turn"
            if (
                state.inflight_first_turn
                and trigger_message is not None
                and trigger_message.sender_user_id is not None
                and trigger_message.sender_user_id == self._config.telegram_principal_user_id
            ):
                # Before his words, so they stay the last thing in the message.
                remember = _remember_list_block(self._config.vault_path)
                if remember:
                    run_user_text = f"{remember}\n\n{run_user_text}"
            run_user_text = f"<system-note>\nTime: {_now_str}{_ctx_line}\n</system-note>\n\n{run_user_text}"

            if core and (not user_text or user_text == _AUTO_DELIVERY_PROMPT or _maint.is_resume_note(user_text)):
                # No message of its own: the agent goes on, or answers what waits (obs-137.8).
                runner.again = _maint.is_resume_note(user_text)
                runner.note = run_user_text.removesuffix(user_text).strip() if user_text else run_user_text.strip()
                run_user_text = ""

            # A restarted turn can still be in the same stalled episode. Keep
            # its marker until transcript progress rather than posting another.
            marker = self._stall_marker(state.route)
            same_stall = (marker is not None and not marker["clearing"]
                          and marker["session_id"] == state.session_id
                          and marker["mtime"] == self._session_jsonl_mtime(state.session_id))
            if marker is not None and not same_stall:
                await self._clear_route_stall(state.route, defer_edit=True)
            state.working_status_message_id = None
            working_message = None
            if not same_stall:
                try:
                    working_message = await self._send_system_message(
                        route=state.route,
                        bot=bot,
                        text="working",
                        disable_notification=True,
                        reply_to_message_id=None,
                        max_attempts=1,
                    )
                except Exception:
                    logger.debug("Failed to send working marker", exc_info=True)
            working_message_id = (marker["message_id"] if same_stall else
                                  self._sent_message_id(working_message) if working_message is not None else None)
            state.working_status_message_id = working_message_id if isinstance(working_message_id, int) else None
            if isinstance(working_message_id, int):
                trigger_status_ids.append(working_message_id)
            runner_events = runner.run(run_user_text)
            async for event in runner_events:
                if tracker:
                    if isinstance(event, StatusEvent) and event.type == 'status' and event.summary.startswith('waiting:'):
                        tracker.wait()
                    else:
                        tracker.progress()
                event_count += 1
                if isinstance(event, ResponseEndEvent):
                    await flush_candidate(final=True)
                    state.answer_pending = False
                    state.session_manager.clear_local_promotion()
                    human_input_delivered = False
                    continue
                if isinstance(event, DoneEvent):
                    await flush_candidate(final=True)
                if isinstance(event, StatusEvent) and event.notice_key:
                    await self._send_system_message(route=state.route, bot=bot, text=event.summary,
                                                    disable_notification=False, key=event.notice_key)
                    continue
                if isinstance(event, StatusEvent) and event.type == "queue_delivered":
                    submitted_callbacks.update(event.callback_ids)
                    if event.direct_human:
                        self._outbox.prioritize(state.route)
                        alerted_tags.clear()
                        pending_tags.clear()
                        last_answer_alerted = False
                    human_input_delivered = human_input_delivered or event.direct_human
                    state.answer_pending = human_input_delivered
                    # vault-b22t.5: the batch left the queue; a crash snapshot
                    # still listing it would hand it over a second time.
                    self._refresh_crash_snapshot("queue_delivered")
                self._flush_deferred_bindings(
                    route=state.route,
                    deferred_bindings=deferred_bindings,
                    session_id=state.session_id,
                )
                self._bind_state_session(state)
                self._refresh_session_head(
                    state=state,
                    latest_turn_uuid=latest_turn_uuid,
                    source="event_loop",
                )
                if isinstance(event, TextEvent | StatusEvent):
                    if (
                        isinstance(event, StatusEvent)
                        and event.type == "queue_delivered"
                        and (event.teammates or event.summary.strip().lower() == "queued message delivered")
                    ):
                        # A delivery at the very start of the turn right after the
                        # turn's own "working" marker would show "working" twice
                        # with nothing new (2026-12-12 report). Name the teammate
                        # message that woke or interrupted the agent instead; a
                        # person's own queued message only needs a marker when it
                        # lands mid-turn.
                        at_turn_start = event_count == 1 and isinstance(working_message_id, int)
                        if event.teammates or not at_turn_start:
                            await flush_tool_group()
                            try:
                                if event.teammates:
                                    queued_marker_messages = await self._send_teammate_notices(
                                        state.route, bot, event.teammates,
                                    )
                                    queued_marker = queued_marker_messages[0] if queued_marker_messages else None
                                else:
                                    queued_marker = await self._send_system_message(
                                        route=state.route,
                                        bot=bot,
                                        text="working",
                                        disable_notification=True,
                                        max_attempts=1,
                                    )
                                queued_marker_id = (
                                    self._sent_message_id(queued_marker) if queued_marker is not None else None
                                )
                                if isinstance(queued_marker_id, int):
                                    trigger_status_ids.append(queued_marker_id)
                            except Exception:
                                logger.debug("Failed to send queued-delivery marker", exc_info=True)
                    if isinstance(event, TextEvent) and event.text:
                        captured_text_parts.append(event.text)
                        if event.role == "assistant":
                            answer_blocks.append((event.msg_seq, event.text))
                        elif event.role != "user" and event.text.strip():
                            other_text_parts.append(event.text)
                    turn_items.append(event)
                    continue

                if isinstance(event, TurnEndEvent):
                    if event.is_error or (candidate is not None and self._render_turn_html(turn_items)):
                        # A text and the tool call after it are one reply, sent as two messages.
                        await flush_candidate(final=False, ask=not event.is_error and any(
                            isinstance(item, StatusEvent) and item.type in ("tool_use", "thinking") for item in turn_items
                        ))
                    if event.is_error:
                        failed = True
                        visible_error_text = (event.error_text or "").strip()
                        if visible_error_text:
                            error_text = visible_error_text
                        elif not any(isinstance(item, TextEvent) and item.text.strip() for item in turn_items):
                            visible_error_text = "error: turn failed"
                            error_text = visible_error_text
                        if state.session_id and last_good_turn_uuid:
                            self._set_session_head(
                                session_id=state.session_id,
                                jsonl_uuid=last_good_turn_uuid,
                            )
                            latest_turn_uuid = last_good_turn_uuid
                        alerted_tags.clear()
                        pending_tags.clear()
                        if visible_error_text:
                            # Keep an ordinary error in its own notifying message. An
                            # expected scheduled reservation is deferred by the scheduler.
                            from obs_agent.spark import is_spark_model
                            from obs_agent.spark_night import is_reservation_error
                            reserved_schedule = (
                                triggered_schedule_id is not None
                                and not human_input_delivered
                                and is_spark_model(resolve_model(self._state_model_name(state)))
                                and self._spark_night_role(state) is None
                                and is_reservation_error(visible_error_text)
                            )
                            already_captured = bool(turn_items and isinstance(turn_items[-1], TextEvent) and turn_items[-1].text.strip() == visible_error_text)
                            if already_captured:
                                turn_items.pop()
                            await self._flush_turn(
                                state=state, bot=bot, turn_items=turn_items,
                                deferred_bindings=deferred_bindings,
                                notify_tag=_notify_tag, tag_sent=_tag_sent,
                            )
                            if not reserved_schedule:
                                await self._flush_turn(
                                    state=state, bot=bot, turn_items=[TextEvent(text=visible_error_text)],
                                    error_key=event.error_key, deferred_bindings=deferred_bindings,
                                    notify_tag=_notify_tag, tag_sent=_tag_sent,
                                    force_first_notification=True,
                                )
                                if not already_captured:
                                    captured_text_parts.append(visible_error_text)
                        else:
                            await self._flush_turn(
                                state=state, bot=bot, turn_items=turn_items,
                                deferred_bindings=deferred_bindings,
                                notify_tag=_notify_tag, tag_sent=_tag_sent,
                                force_first_notification=True,
                            )
                        turn_items.clear()
                        trigger_status_ids.clear()
                        continue
                    number = None
                    if event.jsonl_uuid and event.message_role == "user":
                        self._clear_superseded_resume(state.route)
                        if core:
                            # Every input, including a queued one, has its own user row.
                            number = runner.telegram_ids.pop(event.jsonl_uuid, None)
                            if number is not None and (not trigger_message or number != trigger_message.telegram_message_id):
                                self._record_or_defer_message_bindings(
                                    state=state, message_ids=[number], jsonl_uuid=event.jsonl_uuid,
                                    role='user', deferred_bindings=deferred_bindings,
                                )
                    if (
                        event.jsonl_uuid
                        and event.message_role == "user"
                        and (not core or (trigger_message and number == trigger_message.telegram_message_id))
                        and not trigger_user_mapped
                        and trigger_message is not None
                        and isinstance(trigger_message.telegram_message_id, int)
                    ):
                        self._record_or_defer_message_bindings(
                            state=state,
                            message_ids=[trigger_message.telegram_message_id],
                            jsonl_uuid=event.jsonl_uuid,
                            role="user",
                            deferred_bindings=deferred_bindings,
                        )
                        if trigger_status_ids:
                            self._record_or_defer_message_bindings(
                                state=state,
                                message_ids=list(trigger_status_ids),
                                jsonl_uuid=event.jsonl_uuid,
                                role="system",
                                deferred_bindings=deferred_bindings,
                            )
                        if state.session_id:
                            self._refresh_session_head(
                                state=state,
                                latest_turn_uuid=event.jsonl_uuid,
                                source="user_turn",
                            )
                        latest_turn_uuid = event.jsonl_uuid
                        trigger_user_mapped = True
                        trigger_status_ids.clear()

                    turn_count += 1
                    logger.info(
                        "[run_and_send] TurnEnd #%d items=%d route=%s",
                        turn_count, len(turn_items), state.route,
                    )
                    self._note_resume_first_response(state.route, event)
                    mapped_uuid = (
                        event.jsonl_uuid
                        if event.jsonl_uuid and turn_items and not event.is_error
                        else None
                    )
                    if mapped_uuid and trigger_status_ids:
                        self._record_or_defer_message_bindings(
                            state=state,
                            message_ids=trigger_status_ids,
                            jsonl_uuid=mapped_uuid,
                            role="assistant",
                            deferred_bindings=deferred_bindings,
                        )
                        trigger_status_ids.clear()
                    if mapped_uuid:
                        latest_turn_uuid = mapped_uuid
                        last_good_turn_uuid = mapped_uuid
                        self._refresh_session_head(
                            state=state,
                            latest_turn_uuid=latest_turn_uuid,
                            source="assistant_turn",
                        )
                    has_assistant_text = event.message_role == "assistant" and any(
                        isinstance(item, TextEvent) and item.text.strip() for item in turn_items
                    )
                    if has_assistant_text and not any(
                        isinstance(item, StatusEvent) and item.type == "tool_use" for item in turn_items
                    ):
                        candidate = (list(turn_items), mapped_uuid)
                    else:
                        await hold_or_flush(list(turn_items), mapped_uuid)
                    turn_items.clear()
                    continue

                if isinstance(event, DoneEvent):
                    logger.info(
                        "[run_and_send] DoneEvent events=%d turns=%d route=%s",
                        event_count, turn_count, state.route,
                    )
                    # Safety flush in case a producer emitted text without TurnEndEvent.
                    if turn_items:
                        has_assistant_text = any(isinstance(item, TextEvent) and item.text.strip() for item in turn_items)
                        if has_assistant_text:
                            last_answer_alerted = False
                            alerted_tags.clear()
                            pending_tags.clear()
                        await self._flush_turn(
                            state=state,
                            bot=bot,
                            turn_items=turn_items,
                            deferred_bindings=deferred_bindings,
                            notify_tag=_notify_tag,
                            tag_sent=_tag_sent,
                            force_first_notification=human_input_delivered and has_assistant_text,
                        )
                        turn_items.clear()

                    self._flush_deferred_bindings(
                        route=state.route,
                        deferred_bindings=deferred_bindings,
                        session_id=state.session_id,
                    )
                    self._bind_state_session(state)
                    self._refresh_session_head(
                        state=state,
                        latest_turn_uuid=latest_turn_uuid,
                        source="done_event",
                    )
                    _store_remaining_pending()
                    completion_notifies = await _completion_should_notify()
                    if not suppress_completion_summary and self._should_emit_completion_summary(state):
                        if triggered_schedule_id is None:
                            self._reanchor_interval_schedules_for_route(
                                route=state.route,
                                base_ts=time.time(),
                            )
                        summary_text = _completion_text()
                        summary_message = await self._send_system_message(
                            route=state.route,
                            bot=bot,
                            text=summary_text,
                            disable_notification=not completion_notifies,
                            reply_to_message_id=reply_to_message_id,
                            priority=_PRIORITY_ASSISTANT,
                        )
                        summary_message_id = self._sent_message_id(summary_message)
                        latest_uuid = latest_turn_uuid or self._session_heads.get(
                            state.session_id or ""
                        )
                        if (
                            summary_message_id is not None
                            and latest_uuid
                        ):
                            self._record_or_defer_message_bindings(
                                state=state,
                                message_ids=[summary_message_id],
                                jsonl_uuid=latest_uuid,
                                role="assistant",
                                deferred_bindings=deferred_bindings,
                            )
                        else:
                            logger.info(
                                "[summary_map] skipped message_id=%s latest_uuid=%s session_id=%s",
                                summary_message_id,
                                latest_uuid,
                                state.session_id,
                            )
                        completion_sent = True
                    break

            await flush_candidate(final=True)
            # A producer may exhaust without DoneEvent; preserve any remaining
            # text and status rather than emitting only a completion footer.
            if turn_items:
                has_assistant_text = any(isinstance(item, TextEvent) and item.text.strip() for item in turn_items)
                if has_assistant_text:
                    last_answer_alerted = False
                    alerted_tags.clear()
                    pending_tags.clear()
                await self._flush_turn(
                    state=state, bot=bot, turn_items=turn_items,
                    deferred_bindings=deferred_bindings,
                    notify_tag=_notify_tag, tag_sent=_tag_sent,
                    force_first_notification=human_input_delivered and has_assistant_text,
                )
                turn_items.clear()

            _store_remaining_pending()
            self._flush_deferred_bindings(
                route=state.route,
                deferred_bindings=deferred_bindings,
                session_id=state.session_id,
            )
            self._bind_state_session(state)
            self._refresh_session_head(
                state=state,
                latest_turn_uuid=latest_turn_uuid,
                source="post_run",
            )

            if (
                not completion_sent
                and not suppress_completion_summary
                and self._should_emit_completion_summary(state)
            ):
                if triggered_schedule_id is None:
                    self._reanchor_interval_schedules_for_route(
                        route=state.route,
                        base_ts=time.time(),
                    )
                completion_notifies = await _completion_should_notify()
                summary_message = await self._send_system_message(
                    route=state.route,
                    bot=bot,
                    text=_completion_text(),
                    disable_notification=not completion_notifies,
                    reply_to_message_id=reply_to_message_id,
                    priority=_PRIORITY_ASSISTANT,
                )
                summary_message_id = self._sent_message_id(summary_message)
                latest_uuid = latest_turn_uuid or self._session_heads.get(
                    state.session_id or ""
                )
                if (
                    summary_message_id is not None
                    and latest_uuid
                ):
                    self._record_or_defer_message_bindings(
                        state=state,
                        message_ids=[summary_message_id],
                        jsonl_uuid=latest_uuid,
                        role="assistant",
                        deferred_bindings=deferred_bindings,
                    )
                else:
                    logger.info(
                        "[summary_map] skipped message_id=%s latest_uuid=%s session_id=%s",
                        summary_message_id,
                        latest_uuid,
                        state.session_id,
                    )
                completion_sent = True

            turn_settled = True
        except core_door.Superseded as exc:
            # A replay won while this process was starting. Follow its actual
            # session, not the provisional id that never got a door row.
            await self._activate_route_session(state, exc.args[0])
            completion_sent = True
        except core_door.Withdrawn:
            # The batch was never committed. The normal queue drain will
            # select today's runner, including if OBS restarts before then.
            logger.info('[core] withdrawn before transfer route=%s', state.route)
            completion_sent = True
        except SessionConnectStopped:
            # vault-twd7d.3: stopped while waiting for a CLI slot or while its CLI started;
            # the start was killed and its slot released. Nothing to report as an error.
            logger.info("[run_and_send] stopped before the CLI connected route=%s", state.route)
        except Exception as exc:
            logger.exception("Error in ConversationRunner")
            if trigger_message is not None:  # obs-145: he gets the error; not sent again
                self._updates_done(state.route.chat_id, [trigger_message.telegram_message_id], "turn_failed")
            await flush_candidate(final=False)

            error_detail = f"{type(exc).__name__}: {exc}"
            if len(error_detail) > 200:
                error_detail = error_detail[:200] + "..."
            failed = True
            error_text = error_detail
            caught_exc = exc

            from obs_agent.spark import is_spark_model
            from obs_agent.spark_night import is_reservation_error
            reserved_schedule = (
                triggered_schedule_id is not None
                and not human_input_delivered
                and is_spark_model(resolve_model(self._state_model_name(state)))
                and self._spark_night_role(state) is None
                and is_reservation_error(error_detail)
            )
            if quiet_error or reserved_schedule:
                logger.warning("[run_and_send] expected or repeat error suppressed route=%s", state.route)
            else:
                try:
                    await self._send_system_message(
                        route=state.route,
                        bot=bot,
                        text=f"error: {error_detail}",
                        disable_notification=False,
                        reply_to_message_id=reply_to_message_id,
                    )
                except Exception:
                    logger.exception("Failed to send error reply")

            try:
                await state.session_manager.soft_reset()
                logger.info("Soft reset after error (session_id preserved)")
            except Exception:
                logger.warning("Soft reset failed", exc_info=True)
            turn_settled = True

        finally:
            # Held tool calls never cross into the next turn; normally already sent.
            if tool_group or tool_group_timer is not None:
                try:
                    await flush_tool_group()
                except Exception:
                    logger.warning("[tool_group] final send failed route=%s", state.route, exc_info=True)
            if self._tool_group_flushers.get(state.route) is flush_tool_group:
                del self._tool_group_flushers[state.route]
            # Finish runner queue ownership before another route turn can start,
            # even if transport failed while the generator was yielding an event.
            if runner_events is not None:
                await runner_events.aclose()
            if submitted_callbacks:
                self._reconcile_callback_writes(submitted_callbacks, state.session_id)
                # Backends with their own conversation store have no native
                # JSONL. Keep their prior acknowledgement after a real response.
                if turn_settled and not failed:
                    db = self._state_store._require_conn()
                    db.executemany("DELETE FROM telegram_callbacks WHERE id=? AND NOT EXISTS "
                                   "(SELECT 1 FROM telegram_callback_writes w WHERE w.id=telegram_callbacks.id)",
                                   [(key,) for key in submitted_callbacks])
            _store_remaining_pending()
            if tracker:
                status = 'stopped' if state.hook_state.interrupt_requested else (
                    'error' if failed or not turn_settled else 'completed')
                await asyncio.to_thread(tracker.finish, state, status)
            if state.active_runner is runner:
                state.active_runner = None
            if state.hook_state.post_stop_messages:
                state.pending_messages = list(state.pending_messages) + state.hook_state.post_stop_messages
                state.hook_state.post_stop_messages = []
            # An interrupted query remains resumable. Only a settled result
            # can replace the live child entry in the next crash snapshot.
            if turn_settled and fork_turn_task_id and (record := self._fork_tasks_by_id.get(fork_turn_task_id)) is not None:
                if not record.terminal_request and not state.hook_state.interrupt_requested:
                    self._state_store._require_conn().execute(
                        "INSERT OR REPLACE INTO telegram_finishing VALUES(?,?,?,?,?,?,NULL,?)",
                        (fork_turn_task_id, time.time(), "\n".join(x for x in captured_text_parts if x).strip(),
                         error_text, int(failed), int(record.emit_parent_callback),
                         json.dumps(self._saved_rechecks(state.route, consumed_only=True))),
                    )
            state.busy = False
            if state.pending_messages:
                # vault-b22t.5: input kept at the turn's end is in the crash
                # snapshot at once, not up to 15 s later.
                self._refresh_crash_snapshot("kept_at_turn_end")
            state.answer_pending = False
            state.inflight_user_text = None
            state.inflight_first_turn = False
            state.hook_state.execution_active = False
            state.hook_state.interrupt_requested = False
            await self._clear_route_stall(state.route, defer_edit=True)
            self._schedule_idle_route_kill(state)
            # Always send the final completion summary so Telegram collectors
            # have a stable end-of-turn marker even on error paths.
            if (
                not completion_sent
                and not suppress_completion_summary
                and self._should_emit_completion_summary(state)
            ):
                try:
                    if triggered_schedule_id is None:
                        self._reanchor_interval_schedules_for_route(
                            route=state.route,
                            base_ts=time.time(),
                        )
                    completion_notifies = await _completion_should_notify()
                    summary_message = await self._send_system_message(
                        route=state.route,
                        bot=bot,
                        text=_completion_text(),
                        disable_notification=not completion_notifies,
                        reply_to_message_id=reply_to_message_id,
                        priority=_PRIORITY_ASSISTANT,
                    )
                    summary_message_id = self._sent_message_id(summary_message)
                    latest_uuid = latest_turn_uuid or self._session_heads.get(
                        state.session_id or ""
                    )
                    if (
                        summary_message_id is not None
                        and latest_uuid
                    ):
                        self._record_or_defer_message_bindings(
                            state=state,
                            message_ids=[summary_message_id],
                            jsonl_uuid=latest_uuid,
                            role="assistant",
                            deferred_bindings=deferred_bindings,
                        )
                    else:
                        logger.info(
                            "[summary_map] skipped message_id=%s latest_uuid=%s session_id=%s",
                            summary_message_id,
                            latest_uuid,
                            state.session_id,
                        )
                except Exception:
                    logger.debug("Failed to send completion summary in finally", exc_info=True)
            # A completed turn must not be resumed by the last periodic
            # snapshot if the process dies while its outbox is draining.
            if state.route in self._snapshotted_routes and not self._maintenance_restart_requested:
                try:
                    self.write_crash_snapshot()
                except Exception as exc:
                    logger.warning("Turn completion snapshot failed error=%s", type(exc).__name__)
                    self._refresh_crash_snapshot("completion_retry")
            state.session_manager.clear_local_promotion()
            if not any(item.direct_human for item in state.pending_messages):
                self._outbox.finish(state.route)
            _event_tap.emit_route("turn_end", self, state.route, state=state, trigger_message=trigger_message, schedule_id=triggered_schedule_id, failed=failed, turns=turn_count, subtype=lambda: _event_tap.result_subtype(runner, failed=failed, interrupted=interrupt_discarded_count is not None), cli_runtime=lambda: _event_tap.cli_runtime(state), cli_path=lambda: _event_tap.cli_path(state), cost_usd=lambda: (state.hook_state.last_result_data or {}).get("total_cost_usd"))

        if latest_turn_uuid:
            self._clear_superseded_resume(state.route)
        if (
            not core and not trigger_user_mapped
            and trigger_message is not None
            and isinstance(trigger_message.telegram_message_id, int)
            and latest_turn_uuid
        ):
            mapped_key = (state.route.chat_id, trigger_message.telegram_message_id)
            if mapped_key not in self._message_map:
                self._record_or_defer_message_bindings(
                    state=state,
                    message_ids=[trigger_message.telegram_message_id],
                    jsonl_uuid=latest_turn_uuid,
                    role="user",
                    deferred_bindings=deferred_bindings,
                )
            trigger_user_mapped = True
        if trigger_status_ids and latest_turn_uuid:
            self._record_or_defer_message_bindings(
                state=state,
                message_ids=list(trigger_status_ids),
                jsonl_uuid=latest_turn_uuid,
                role="system",
                deferred_bindings=deferred_bindings,
            )
            trigger_status_ids.clear()
        self._flush_deferred_bindings(
            route=state.route,
            deferred_bindings=deferred_bindings,
            session_id=state.session_id,
        )

        # Check for queued inbox wake — fires after the turn completes
        # (mirrors children's wake_requested flag on _ForkTaskRecord).
        if state.inbox_wake_pending:
            state.inbox_wake_pending = False
            try:
                team_name_for_wake = None
                agent_name_for_wake = None
                for (tn, an), r in self._route_inbox_targets.items():
                    if r == state.route:
                        team_name_for_wake, agent_name_for_wake = tn, an
                        break
                if team_name_for_wake and agent_name_for_wake:
                    # Detached: awaiting here re-enters _run_and_send from inside
                    # _run_and_send's own tail, nesting another full turn into
                    # whatever is waiting on this one (on the inbox path, the
                    # original sender's tool call).
                    self._spawn_detached_route_inbox_wake(
                        state=state,
                        team_name=team_name_for_wake,
                        agent_name=agent_name_for_wake,
                        sender=state.inbox_wake_sender,
                        summary=state.inbox_wake_summary,
                        content=state.inbox_wake_content,
                    )
            except Exception:
                logger.debug("Failed queued inbox wake after turn", exc_info=True)
            state.inbox_wake_sender = None
            state.inbox_wake_summary = None
            state.inbox_wake_content = None

        assistant_text = "\n".join(part for part in captured_text_parts if part).strip()
        # The last assistant message's own text blocks: what a parent's task notice carries.
        # User-role blocks (skill texts, compaction summaries) and error placeholders are not answers.
        answer_text = ""
        if any(text.strip() for _, text in answer_blocks):
            # The last assistant message that has text; its whitespace-only blocks stay in place.
            last_seq = next(seq for seq, text in reversed(answer_blocks) if text.strip())
            answer_text = "\n".join(text for seq, text in answer_blocks if seq == last_seq).strip("\n")
        else:
            answer_text = "\n".join(other_text_parts)
        limit_now = time.time()
        hold_until = self._note_route_credit_limit(
            route=state.route,
            failed=failed,
            error_text=error_text,
            assistant_text=assistant_text,
            now=limit_now,
        )
        called_back: set[TelegramRoute] = set()
        try:
            called_back = self._fire_owed_route_callbacks(
                state,
                assistant_text=answer_text,
                failed=failed,
                error_text=error_text,
                fork_turn_task_id=fork_turn_task_id,
            )
        except Exception:
            logger.exception("Failed to settle owed parent callbacks route=%s", state.route)
        try:
            self._fire_interim_launcher_callback(
                state,
                assistant_text=answer_text,
                failed=failed,
                error_text=error_text,
                fork_turn_task_id=fork_turn_task_id,
                schedule_turn=triggered_schedule_id is not None,
                already_called=called_back,
            )
        except Exception:
            logger.exception("Failed to settle launcher callback route=%s", state.route)
        try:
            self._settle_limit_resume(
                state.route,
                schedule_turn=triggered_schedule_id is not None,
                hold_until=hold_until,
                limit_text=_credit_limit.turn_limit_text(
                    failed=failed, error_text=error_text, assistant_text=assistant_text
                ),
                now=limit_now,
            )
        except Exception:
            logger.exception("Failed to settle limit resume route=%s", state.route)
        self._observe_fleet_turn(
            state=state,
            bot=bot,
            failed=failed,
            error_text=error_text,
            exc=caught_exc,
            real_turn=turn_count > 0,
            skip=(
                self._maintenance_restart_requested
                or state.hook_state.stop_latched_at is not None
                or interrupt_discarded_count is not None
            ),
        )
        return _RunOutcome(
            assistant_text=assistant_text,
            answer_text=answer_text,
            failed=failed,
            error=error_text,
            completion_notifies=await _completion_should_notify() if suppress_completion_summary else completion_notifies,
            human_input_delivered=human_input_delivered,
        )

    # ------------------------------------------------------------------
    # obs-89: fleet-down signal
    # ------------------------------------------------------------------
    def _observe_fleet_turn(
        self,
        *,
        state: TelegramSessionState,
        bot,
        failed: bool,
        error_text: str | None,
        exc: BaseException | None,
        real_turn: bool,
        skip: bool,
    ) -> None:
        """Feed one finished route turn to the fleet-down detector. Never raises, never blocks the turn."""
        try:
            if skip:
                return
            if failed:
                transition = self._fleet_health.record_failure(
                    state.route, _fleet_health.classify_error(error_text, exc)
                )
            elif real_turn:
                transition = self._fleet_health.record_success(state.route)
            else:
                return
            self._handle_fleet_transition(transition, fallback_bot=bot)
        except Exception:
            logger.warning("[fleet_health] observing a turn failed", exc_info=True)

    def _handle_fleet_transition(self, transition, fallback_bot=None) -> None:
        """Runs on the event loop only: the detector is never touched from another thread."""
        if transition is not None:
            if transition.kind == "recovered":
                # Suppression is per topic and ends with the outage: the next error shows again.
                self._auto_delivery_backoff.clear()
            if self._fleet_health.needs_flush() and not self._fleet_flush_running:
                # first: the file records what is about to be said before the line goes out
                self._fleet_flush_running = True
                flush_task = asyncio.create_task(self._flush_fleet_health())
                self._fleet_notice_tasks.add(flush_task)
                flush_task.add_done_callback(self._fleet_notice_tasks.discard)
            if transition.announce:
                text = (
                    _fleet_health.down_message(transition.since)
                    if transition.kind == "down"
                    else _fleet_health.recovered_message(transition.since)
                )
                task = asyncio.create_task(self._post_fleet_notice(text, fallback_bot))
                self._fleet_notice_tasks.add(task)
                task.add_done_callback(self._fleet_notice_tasks.discard)
        if self._fleet_health.needs_flush() and not self._fleet_flush_running:
            self._fleet_flush_running = True
            flush_task = asyncio.create_task(self._flush_fleet_health())
            self._fleet_notice_tasks.add(flush_task)
            flush_task.add_done_callback(self._fleet_notice_tasks.discard)

    async def _flush_fleet_health(self) -> None:
        """Build the file content on the loop, write it in a thread, record the outcome on the loop."""
        try:
            data = self._fleet_health.prepare_flush()
            if data is None:
                return
            error: BaseException | None = None
            try:
                await asyncio.to_thread(_fleet_health.atomic_write_json, self._fleet_health.path, data)
            except Exception as exc:
                error = exc
            self._fleet_health.note_write(error)
        finally:
            self._fleet_flush_running = False

    async def _post_fleet_notice(self, text: str, fallback_bot=None) -> None:
        """One plain line to Daniel's private chat with the bot, the place the host watchdog also
        writes to (owner decision, obs-89): a group topic can itself be what is failing.
        Sent through the primary bot; the failing turn's own bot is used only while no primary bot is
        set yet (a turn before the first inbound update after a start)."""
        raw = os.environ.get("OBS_FLEET_DOWN_CHAT_ID")
        chat_id = int(raw) if raw and raw.strip().lstrip("-").isdigit() else self._config.telegram_principal_user_id
        if raw is not None and not raw.strip():
            chat_id = None  # an explicit empty value turns the notice off (test lanes)
        bot = self._primary_bot or fallback_bot
        if chat_id is None or bot is None:
            logger.warning("[fleet_health] no destination for the notice: %s", text)
            return
        try:
            await self._send_system_message(
                route=TelegramRoute(chat_id=int(chat_id), thread_id=None),
                bot=bot,
                text=text,
                disable_notification=False,
                max_attempts=5,
            )
            logger.warning("[fleet_health] notice queued: %s", text)
        except Exception:
            logger.warning("[fleet_health] notice could not be sent: %s", text, exc_info=True)

    @staticmethod
    def _telegram_sender_label(user: Any) -> str:
        full_name = getattr(user, "full_name", None)
        if isinstance(full_name, str) and full_name.strip():
            return full_name.strip()
        parts = [
            value.strip()
            for value in (getattr(user, "first_name", None), getattr(user, "last_name", None))
            if isinstance(value, str) and value.strip()
        ]
        return " ".join(parts) or "Unknown Telegram User"

    def _annotate_telegram_user_text(self, user_text: str, user: Any) -> str:
        user_id = getattr(user, "id", None)
        return (
            f'<telegram_sender full_name="{html.escape(self._telegram_sender_label(user), quote=True)}" '
            f'user_id="{int(user_id)}"/>\n{user_text}'
        )

    async def _process_admitted_message(
        self, user_text: str, update: Update, context: ContextTypes.DEFAULT_TYPE,
        *, last_message_id: int,
    ) -> None:
        await self._process_message(
            user_text, update, context,
            inbound_admitted=True, last_message_id=last_message_id,
        )

    async def _process_message(
        self,
        user_text: str,
        update: Update,
        context: ContextTypes.DEFAULT_TYPE,
        *,
        pre_sent_status_message_ids: list[int] | None = None,
        user_warnings: list[str] | None = None,
        inbound_admitted: bool = False,
        last_message_id: int | None = None,
    ) -> None:
        """Process a complete (possibly reassembled) user message."""
        if update.effective_message is None or update.effective_user is None:
            return
        route = self._route_for_message(update.effective_message)
        message_id = update.effective_message.message_id
        if inbound_admitted and self._update_table is not None and _updates.delivering():
            # Slow normalization holds this topic only. No turn lock is held;
            # the poller and stops can still make progress while we wait.
            while (claim := self._update_table.route(route.chat_id, message_id)) is False:
                await asyncio.sleep(0.1)
            if claim is None:
                return
        last_seen = self._last_inbound_message_id_by_route.get(route)
        if not inbound_admitted and isinstance(last_seen, int) and message_id <= last_seen:
            logger.info(
                "Skipping duplicate/out-of-order inbound route=%s message_id=%s last_seen=%s",
                route,
                message_id,
                last_seen,
            )
            self._updates_done(route.chat_id, [message_id], "duplicate")
            return
        self._last_inbound_message_id_by_route[route] = max(
            last_seen or 0, message_id, last_message_id or 0,
        )
        pending_ids = self._pending_inbound_message_ids_by_route.get(route)
        if pending_ids is not None:
            pending_ids.difference_update({
                mid for mid in pending_ids
                if mid <= self._last_inbound_message_id_by_route[route]
            })
        state = self._get_state(route)
        if state is None:
            self._updates_done(route.chat_id, [message_id], "no_route")
            return
        self._persist_state_for_route(route)
        state.last_bot = context.bot
        state.warning_sent = False
        before_stop, note = self._update_history(state, message_id)
        if not before_stop:
            self._clear_stop_latch(state, "user_message")

        logger.info("Processing message from route %s: %s", route, self._r38_log_text(route, user_text, 100))

        lock = self._get_route_lock(route)
        logger.info(
            "[process_message] route=%s lock.locked=%s busy=%s",
            route, lock.locked(), state.busy,
        )
        reply_to_message_id = None
        reply_to_message = update.effective_message.reply_to_message
        candidate_reply_id = getattr(reply_to_message, "message_id", None)
        if isinstance(candidate_reply_id, int):
            # Forum-topic sends often arrive as an implicit reply to the topic root.
            # That is routing metadata, not an explicit user fork target.
            if not (route.thread_id is not None and candidate_reply_id == route.thread_id):
                reply_to_message_id = candidate_reply_id
        annotated_user_text = self._annotate_telegram_user_text(
            user_text, update.effective_user
        )
        if note:
            annotated_user_text = f"{note}\n{annotated_user_text}"
        incoming = QueuedMessage(
            text=annotated_user_text,
            telegram_message_id=update.effective_message.message_id,
            reply_to_message_id=reply_to_message_id,
            sender_user_id=(None if getattr(update.effective_user, "is_bot", None) is not False
                            else update.effective_user.id),
            direct_human=(update.effective_user.id in tuple(
                getattr(self._config, "direct_human_user_ids", (227177188, 1350518665)))
                          and getattr(update.effective_user, "is_bot", None) is False),
        )
        if before_stop:
            # obs-145: a stop or hold is not lifted by a message from before it.
            incoming = _dc_replace(incoming, stopped=True)
            if state.busy and getattr(state.active_runner, 'core', False):
                # Its cut is already in the door. Do not hide a slow voice
                # behind a later, fresh message while the old turn is ending.
                state.hook_state.enqueue(incoming)
            elif state.busy:
                state.hook_state.post_stop_messages.append(incoming)
            else:
                state.pending_messages = [*state.pending_messages, incoming]
                self._outbox.finish(route)
            self._refresh_crash_snapshot("kept_after_stop")
            try:
                await self._send_received_marker(
                    route=route, bot=context.bot, reply_to_message_id=incoming.telegram_message_id,
                )
            except Exception:
                logger.debug("Failed to send receipt marker for a held message", exc_info=True)
            return
        if incoming.direct_human:
            self._outbox.prioritize(route, fresh=not inbound_admitted)
        if lock.locked() or state.busy:
            target = incoming.reply_to_message_id
            if target is not None:
                # A previous answer can arrive after this turn started. Its
                # Telegram ID is newer, but its local sequence is older.
                seq = self._outbox.receipt_sequence(route, target)
                floor = self._outbox.resolve(route, state.turn_floor_message_id)
                current = (seq > state.turn_after_sequence if seq is not None and state.turn_after_sequence is not None
                           else floor is not None and target >= floor
                           and not getattr(getattr(reply_to_message, "from_user", None), "is_bot", False))
                if current or target == floor:
                    incoming = _dc_replace(incoming, reply_to_message_id=None)
            state.hook_state.enqueue(incoming)
            if incoming.direct_human:
                # A turn of this route still waiting on the live-CLI cap starts now.
                state.session_manager.turn_direct_human = True
            logger.info("[process_message] queued while busy route=%s", route)
            try:
                await self._send_received_marker(
                    route=route,
                    bot=context.bot,
                    reply_to_message_id=incoming.telegram_message_id,
                )
            except Exception:
                logger.debug("Failed to send receipt marker for queued message", exc_info=True)
            return

        waiting = self._pending_resume_entries.get(route)
        if (waiting and any(q.reply_to_message_id is not None for q in waiting.queued)
                and not self._pending_resume_stopped(route, waiting)):
            # Start with the oldest group, even when it is plain input
            # before a later saved reply. The new message belongs behind all
            # older groups, never in the prompt that chooses their branch.
            # Replace by identity so the paced resumer cannot take it too.
            claimed = _dc_replace(
                waiting, queued=[*waiting.queued, self._queued_entry(incoming)],
                interactive_delivery=waiting.interactive_delivery or incoming.direct_human,
            )
            self._pending_resume_entries[route] = claimed
            self._refresh_crash_snapshot("expedited_reply")
            requested, kind = self._pending_resume_meta or (time.time(), "maintenance")

            def still_wanted() -> bool:
                return (self._pending_resume_entries.get(route) is claimed
                        and not self._pending_resume_stopped(route, claimed))

            try:
                run = await self._resume_maintenance_entry(
                    claimed, requested_at=requested, kind=kind, still_wanted=still_wanted,
                )
            finally:
                if still_wanted():
                    # Preflight did not hand off. Keep the saved work and
                    # the fresh input available to the next explicit turn.
                    self._refresh_crash_snapshot("expedited_reply_unclaimed")
            if run is not None and not pre_sent_status_message_ids:
                try:
                    await self._send_received_marker(
                        route=route, bot=context.bot, reply_to_message_id=incoming.telegram_message_id,
                    )
                except Exception:
                    logger.debug("Failed to send receipt marker for expedited reply", exc_info=True)
            return

        # Pre-claim busy before status marker delivery to avoid a race where
        # a second inbound message slips between marker send and lock acquire.
        state.busy = True
        trigger_status_message_ids: list[int] = list(pre_sent_status_message_ids or [])
        if not trigger_status_message_ids:
            try:
                trigger_status_message_ids.extend(
                    await self._send_received_marker(
                        route=route,
                        bot=context.bot,
                        reply_to_message_id=incoming.telegram_message_id,
                    )
                )
            except Exception:
                logger.debug("Failed to send receipt marker", exc_info=True)
        for warning in user_warnings or []:
            try:
                warning_message = await self._send_system_message(
                    route=route,
                    bot=context.bot,
                    text=warning,
                    disable_notification=True,
                    reply_to_message_id=incoming.telegram_message_id,
                )
                warning_message_id = self._sent_message_id(warning_message)
                if warning_message_id is not None:
                    trigger_status_message_ids.append(warning_message_id)
            except Exception:
                logger.debug("Failed to send normalization warning", exc_info=True)
        try:
            async with lock:
                logger.info("[process_message] lock acquired route=%s", route)
                if state.hook_state.pause_queue_delivery:
                    state.pending_messages.extend(_drain_queue(state.hook_state.message_queue))
                    state.hook_state.pause_queue_delivery = False
                await self._run_and_send(
                    state=state,
                    user_text=annotated_user_text,
                    bot=context.bot,
                    trigger_message=incoming,
                    trigger_status_message_ids=trigger_status_message_ids,
                    direct_human=incoming.direct_human,
                )
                logger.info("[process_message] _run_and_send returned route=%s", route)
        finally:
            if state.busy and not lock.locked():
                # _run_and_send normally clears this; this is fallback for
                # pre-lock failures.
                state.busy = False

    async def _process_media_group(
        self,
        updates: list[Update],
        context: ContextTypes.DEFAULT_TYPE,
    ) -> None:
        if not updates:
            return
        updates = sorted(updates, key=lambda u: u.effective_message.message_id)
        for i, part in enumerate(updates[1:], 1):
            if not self._same_side_of_stop(updates[i-1], part):
                await self._process_media_group(updates[:i], context)
                await self._process_media_group(updates[i:], context)
                return
        first_message = updates[0].effective_message
        first_user = updates[0].effective_user
        receipt_message_ids: list[int] = []
        if first_message is not None and first_user is not None and first_message.media_group_id is not None:
            media_group_key = (
                first_message.chat_id,
                first_user.id,
                getattr(first_message, "message_thread_id", None),
                str(first_message.media_group_id),
            )
            receipt_message_ids = self._media_group_receipt_ids.pop(media_group_key, [])
        if first_message is not None and not self._updates_joined(
            updates[0], [item.effective_message.message_id for item in updates]
        ):
            return
        normalized = await self._normalize_admitted(
            updates[0], context, lambda: self._normalizer.normalize_media_group(updates))
        if normalized is None or not normalized.agent_text.strip():
            if first_message is not None:
                self._updates_done(first_message.chat_id, [first_message.message_id], "empty")
            logger.info("Skipping empty normalized Telegram media group")
            return
        await self._process_message(
            normalized.agent_text,
            updates[0],
            context,
            inbound_admitted=True,
            last_message_id=max(item.effective_message.message_id for item in updates),
            pre_sent_status_message_ids=receipt_message_ids,
            user_warnings=normalized.user_warnings,
        )

    async def _schedule_poller_loop(self) -> None:
        """Poll topic schedules independently of inbox and queue delivery."""
        while True:
            try:
                await asyncio.sleep(self._background_poll_seconds)
                await self._process_stop_schedule_events()
                await self._run_due_interval_schedules()
                if (self._pending_schedule_owners or self._pending_schedule_owner_retirements
                    or self._schedule_owner_sweep_pending) and (
                    self._schedule_owner_repair_task is None or self._schedule_owner_repair_task.done()
                ):
                    self._schedule_owner_repair_task = asyncio.create_task(self._repair_pending_schedule_owners())
            except asyncio.CancelledError:
                break
            except Exception:
                logger.exception("Schedule poller iteration failed")

    def _saved_rechecks(self, route: TelegramRoute, *, consumed_only=False) -> list[list]:
        kept = set()
        if consumed_only and self._owed_route_callbacks.get(route):
            state = self._get_state(route, create=False)
            if state is not None:
                kept = {id(item) for item, _ in self._route_kept_items(state)}
        saved = [[task, parent.chat_id, parent.thread_id, letter.inbox_key[2] if letter.inbox_key else ""]
                for letter, task, parent in self._owed_route_callbacks.get(route, ()) if id(letter) not in kept]

        if not consumed_only:
            for notice, _ in self._pending_parent_wake_items(route):
                record = self._fork_tasks_by_id[self._fork_task_by_child_route[route]]
                parent = record.wake_source_route
                saved.append([record.task_id, parent.chat_id, parent.thread_id, notice.inbox_key[2]])
        return saved

    def _restore_rechecks(self, entry: _maint.ResumeEntry, queued: list[QueuedMessage]) -> None:
        route = TelegramRoute(entry.chat_id, entry.thread_id)
        for task, chat, thread, fingerprint in entry.parent_rechecks:
            parent = TelegramRoute(chat, thread)
            record = self._fork_tasks_by_id.get(task)
            if not record or record.child_route != route or parent == route:
                continue
            # A consumed request still owes its answer. An unconsumed one
            # must remain attached to its exact queue item until submission.
            notice = next((q for q in queued if q.inbox_key and q.inbox_key[2] == fingerprint),
                          QueuedMessage(text=""))
            self._owed_route_callbacks.setdefault(route, []).append((notice, task, parent))

    def _owe_parent_callback(
        self,
        state: TelegramSessionState,
        notice: QueuedMessage,
        record: _ForkTaskRecord,
        parent_route: TelegramRoute,
    ) -> None:
        if parent_route == record.child_route:
            return
        self._owed_route_callbacks.setdefault(state.route, []).append((notice, record.task_id, parent_route))
        logger.info(
            "[team_wake] parent message queued for a busy child; the turn that takes it calls back task_id=%s parent=%s",
            record.task_id,
            parent_route,
        )

    def _fire_owed_route_callbacks(
        self,
        state: TelegramSessionState,
        *,
        assistant_text: str,
        failed: bool,
        error_text: str | None,
        fork_turn_task_id: str | None = None,
    ) -> set[TelegramRoute]:
        """obs-121: call back each parent whose queued message this turn took.

        Returns the parents called back (obs-121.5 does not send them a second one).
        """
        called: set[TelegramRoute] = set()
        owed = self._owed_route_callbacks.get(state.route)
        if not owed:
            return called
        still_queued = [raw for raw, _held in self._route_kept_items(state)]
        remaining: list[tuple[QueuedMessage, str, TelegramRoute]] = []
        due: dict[TelegramRoute, str] = {}
        for notice, task_id, parent_route in owed:
            if any(raw is notice for raw in still_queued):
                remaining.append((notice, task_id, parent_route))
                continue
            due.setdefault(parent_route, task_id)
        if remaining:
            self._owed_route_callbacks[state.route] = remaining
        else:
            self._owed_route_callbacks.pop(state.route, None)
        for parent_route, task_id in due.items():
            record = self._fork_tasks_by_id.get(task_id)
            parent_state = self._get_state(parent_route, create=False)
            if record is None or parent_state is None:
                continue
            if (
                fork_turn_task_id == record.task_id
                and record.child_route == state.route
                and record.emit_parent_callback
                and (failed or record.notify_parent_on_completion)
                and record.parent_route == parent_route
            ):
                # This turn is that run, and its finish callback goes to this
                # parent anyway: one callback, not two.
                continue
            if parent_state.hook_state.stop_requested_at is not None:
                continue
            if parent_state.last_bot is None:
                parent_state.last_bot = self._bot_for_state(parent_state)
            view = _dc_replace(
                record,
                parent_route=parent_route,
                status="failed" if failed else "completed",
                result_text=assistant_text or None,
                error=error_text if failed else None,
                tool_use_id=None,
                child_completion_message_id=None,
                usage_total_tokens=None,
                usage_tool_uses=None,
                usage_duration_ms=None,
            )
            try:
                payload = self._build_fork_task_callback_payload(view)
                with self._state_store.transaction():
                    notice = self._pending_callback(parent_state, view, payload, False)
                    if (self._interim_launchers.get(state.route) == (task_id, parent_route)
                            and not self._has_unfinished_children(state.route)):
                        self._clear_launcher_wait(state.route)
                    if fork_turn_task_id:
                        self._state_store._require_conn().execute(
                            "UPDATE telegram_finishing SET rechecks=? WHERE task=?",
                            (json.dumps(self._saved_rechecks(state.route, consumed_only=True)), fork_turn_task_id),
                        )
                parent_state.hook_state.enqueue(notice)
                called.add(parent_route)
                logger.info(
                    "[team_wake] called back parent after the turn that took its message task_id=%s parent=%s",
                    task_id,
                    parent_route,
                )
            except Exception:
                logger.exception("Failed owed parent callback task_id=%s parent=%s", task_id, parent_route)
        return called

    def _has_unfinished_children(self, route: TelegramRoute) -> bool:
        """obs-121.5: a task this route launched is still working."""
        for task_id, launcher in self._task_launch_parent.items():
            if launcher != route:
                continue
            child = self._fork_tasks_by_id.get(task_id)
            if child is None or child.terminal_request:
                continue
            # A staggered helper still owns its work while its restored handle
            # looks interrupted and the CLI has yet to be rearmed.
            pending = self._pending_resume_entries.get(child.child_route)
            if pending is not None and pending.task_id == task_id:
                return True
            if (child.status or "completed") not in {"completed", "failed", "stopped"}:
                return True
        return False

    def _subtree_has_unfinished(self, route: TelegramRoute, seen: set[TelegramRoute] | None = None) -> bool:
        """obs-127: a task launched by ``route``, or by any task under it, is still working."""
        seen = set() if seen is None else seen
        if route in seen:
            return False
        seen.add(route)
        for task_id, launcher in list(self._task_launch_parent.items()):
            if launcher != route:
                continue
            child = self._fork_tasks_by_id.get(task_id)
            if child is None or child.terminal_request:
                continue
            if (child.status or "completed") not in {"completed", "failed", "stopped"}:
                return True
            if child.child_route != route and self._subtree_has_unfinished(child.child_route, seen):
                return True
        return False

    def _child_still_working(self, task_id: str, *, own_turn_ended: bool = False) -> bool:
        """obs-127: the child of ``task_id``, or a helper under it, still has work to do.

        True while the child waits on helpers it launched (obs-121.5 interim
        wait or any unfinished task below it), has a turn running, or has
        input queued that will start one. ``own_turn_ended`` skips the busy
        check for the run whose notice is being sent right now.
        """
        record = self._fork_tasks_by_id.get(task_id)
        if record is None or record.terminal_request:
            return False
        child = record.child_route
        if child in self._interim_launchers:
            return True
        child_state = self._get_state(child, create=False)
        if child_state is not None:
            if child_state.busy and not own_turn_ended:
                return True
            if self._has_wake_worthy_queue(child_state):
                return True
        return self._subtree_has_unfinished(child)

    def _pending_callback(self, parent_state, record, payload: str, hold: bool) -> QueuedMessage:
        key = str(uuid.uuid4())
        self._state_store._require_conn().execute(
            "INSERT INTO telegram_callbacks VALUES(?,?,?,?,?,?,?)",
            (key, parent_state.route.chat_id, parent_state.route.thread_id, payload,
             record.task_id, int(hold), time.time()),
        )
        notice = QueuedMessage(text=payload, callback_id=key)
        self._reserve_notice(parent_state.route, notice)
        return notice

    def _reserve_notice(self, route, notice):
        if self._update_table and _updates.delivering():
            self._update_table.reserve(route.chat_id, route.thread_id, core_runner.as_message(notice, route.chat_id).id)

    def _enqueue_parent_notice(
        self, parent_state: TelegramSessionState, record: _ForkTaskRecord, payload: str
    ) -> None:
        """Queue a child's run-end notice for its parent; obs-127 holds an interim idle one.

        With ``hold_parent_notice`` an idle notice sent while the child still
        waits on its own helpers does not start a parent turn: the parent gets
        it with its next turn, or the background poller releases it once the
        child's work has ended. Failures, stops, re-check answers and final
        results are never held.
        """
        # The normal finish also owns the final obligation when it goes
        # to the launcher. Settle it in the same transaction as the result.
        if (self._interim_launchers.get(record.child_route) == (record.task_id, parent_state.route)
                and not self._has_unfinished_children(record.child_route)):
            self._clear_launcher_wait(record.child_route)
        hold = (
            record.hold_parent_notice
            and record.status == "completed"
            and not record.answering_recheck
            and record.parent_route != record.child_route
            and self._child_still_working(record.task_id, own_turn_ended=True)
        )
        notice = self._pending_callback(parent_state, record, payload, hold)
        if not hold:
            parent_state.hook_state.enqueue(notice)
            return
        parent_state.child_held_notices.append((notice, record.task_id, time.time()))
        parent_state.hook_state.enqueue(notice)
        logger.info(
            "[team_wake] held idle notice while the child waits on its helpers task_id=%s parent=%s",
            record.task_id,
            parent_state.route,
        )

    def _release_child_held_notices(self, state: TelegramSessionState) -> None:
        """obs-127: let a held idle notice wake its parent once its child's work has ended."""
        if not state.child_held_notices:
            return
        now = time.time()
        kept = []
        for notice, task_id, held_at in state.child_held_notices:
            if now - held_at < _CHILD_NOTICE_HOLD_MAX_SECONDS and self._child_still_working(task_id):
                kept.append((notice, task_id, held_at))
                continue
            if notice.callback_id:
                self._state_store._require_conn().execute(
                    "UPDATE telegram_callbacks SET held=0 WHERE id=?", (notice.callback_id,),
                )
            logger.info(
                "[team_wake] released held idle notice task_id=%s parent=%s held_for=%.0fs",
                task_id,
                state.route,
                now - held_at,
            )
        state.child_held_notices = kept

    def _cancel_launcher_waits(self, route: TelegramRoute) -> None:
        self._clear_launcher_wait(route)
        for child, (_, launcher) in list(self._interim_launchers.items()):
            if launcher == route:
                self._clear_launcher_wait(child)

    def _clear_launcher_wait(self, child: TelegramRoute) -> None:
        entry = self._interim_launchers.get(child)
        if entry is not None:
            self._state_store._require_conn().execute(
                "DELETE FROM telegram_launcher_waits WHERE task=?", (entry[0],),
            )
            del self._interim_launchers[child]

    def _note_interim_launcher(self, record: _ForkTaskRecord) -> None:
        """obs-121.5: after a task's run ends, settle whether its launcher still waits.

        A run that ends while helpers it launched are still working only told its
        launcher that it is waiting; the later turn that finishes the work (woken
        by those helpers) owes the launcher the result. Helper wakes re-point
        ``record.parent_route`` (at the child itself, or at a lineage parent that
        re-checked), so the launcher comes from ``_task_launch_parent``.
        """
        child = record.child_route
        if record.terminal_request or record.status == "stopped":
            # A stopped child owes its launcher no later result.
            self._clear_launcher_wait(child)
            return
        launcher = self._task_launch_parent.get(record.task_id)
        if launcher is None or launcher == child:
            self._clear_launcher_wait(child)
            return
        normal_recipient = (
            record.parent_route
            if (record.parent_route != child and record.emit_parent_callback
                and (record.status != "completed" or record.notify_parent_on_completion))
            else None
        )
        if self._has_unfinished_children(child):
            if record.status == "completed" and (normal_recipient == launcher or child in self._interim_launchers):
                self._state_store._require_conn().execute(
                    "INSERT OR REPLACE INTO telegram_launcher_waits VALUES(?,?,?)",
                    (record.task_id, launcher.chat_id, launcher.thread_id),
                )
                self._interim_launchers[child] = (record.task_id, launcher)
                logger.info(
                    "[team_wake] run ended with helpers still working; the turn that finishes calls back the launcher task_id=%s launcher=%s",
                    record.task_id,
                    launcher,
                )
            return
        entry = self._interim_launchers.get(child)
        if entry is not None and normal_recipient != launcher:
            # This run (a helper's wake) finished the work: the launcher hears it.
            self._send_launcher_callback(
                record.task_id,
                launcher,
                assistant_text=record.result_text or "",
                failed=record.status == "failed",
                error_text=record.error,
            )

    def _fire_interim_launcher_callback(
        self,
        state: TelegramSessionState,
        *,
        assistant_text: str,
        failed: bool,
        error_text: str | None,
        fork_turn_task_id: str | None,
        schedule_turn: bool,
        already_called: set[TelegramRoute],
    ) -> None:
        """obs-121.5: the ordinary turn that ends a child's helper wait sends its launcher the result."""
        entry = self._interim_launchers.get(state.route)
        if entry is None or schedule_turn:
            return
        task_id, launcher = entry
        if fork_turn_task_id == task_id:
            return  # the task's own run (launch or wake): its finish decides (_note_interim_launcher)
        if self._has_unfinished_children(state.route):
            return  # still waiting on its helpers
        if launcher in already_called:
            self._clear_launcher_wait(state.route)
            return
        self._send_launcher_callback(
            task_id, launcher, assistant_text=assistant_text, failed=failed, error_text=error_text
        )

    def _send_launcher_callback(
        self,
        task_id: str,
        launcher: TelegramRoute,
        *,
        assistant_text: str,
        failed: bool,
        error_text: str | None,
    ) -> None:
        record = self._fork_tasks_by_id.get(task_id)
        launcher_state = self._get_state(launcher, create=False)
        if record is None or launcher_state is None:
            return
        if launcher_state.last_bot is None:
            launcher_state.last_bot = self._bot_for_state(launcher_state)
        view = _dc_replace(
            record,
            parent_route=launcher,
            status="failed" if failed else "completed",
            result_text=assistant_text or None,
            error=error_text if failed else None,
            tool_use_id=None,
            child_completion_message_id=None,
            usage_total_tokens=None,
            usage_tool_uses=None,
            usage_duration_ms=None,
        )
        if not self._owed_callback_deliverable(view):
            self._clear_launcher_wait(record.child_route)
            return
        try:
            with self._state_store.transaction():
                notice = self._pending_callback(launcher_state, view, self._build_fork_task_callback_payload(view), False)
                self._clear_launcher_wait(record.child_route)
            launcher_state.hook_state.enqueue(notice)
            logger.info(
                "[team_wake] called back launcher after the child finished its helper wait task_id=%s launcher=%s",
                task_id,
                launcher,
            )
        except Exception:
            logger.exception("Failed launcher callback task_id=%s launcher=%s", task_id, launcher)

    def _load_limit_resumes(self) -> None:
        """vault-gqcu: pending resumes survive a restart (they are idle routes, not in the marker)."""
        try:
            raw = json.loads(self._limit_resume_path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return
        except Exception:
            logger.warning("[credit_limit_resume] unreadable %s; ignored", self._limit_resume_path, exc_info=True)
            return
        for item in raw if isinstance(raw, list) else []:
            try:
                route = TelegramRoute(chat_id=int(item["chat_id"]), thread_id=item.get("thread_id"))
                if item.get("gave_up"):
                    self._route_limit_gave_up[route] = str(item["gave_up"])
                    continue
                self._route_limit_resume_at[route] = float(item["due_at"])
                self._route_limit_resume_reset[route] = float(item["reset_at"])
                self._route_limit_resume_attempts[route] = int(item.get("attempts", 0))
            except Exception:
                continue

    def _save_limit_resumes(self) -> None:
        items = [
            {
                "chat_id": route.chat_id,
                "thread_id": route.thread_id,
                "due_at": due,
                "reset_at": self._route_limit_resume_reset.get(route, due),
                "attempts": self._route_limit_resume_attempts.get(route, 0),
            }
            for route, due in self._route_limit_resume_at.items()
        ]
        items.extend(
            {"chat_id": route.chat_id, "thread_id": route.thread_id, "gave_up": text}
            for route, text in self._route_limit_gave_up.items()
        )
        try:
            tmp = self._limit_resume_path.with_suffix(".tmp")
            tmp.write_text(json.dumps(items), encoding="utf-8")
            tmp.replace(self._limit_resume_path)
        except Exception:
            logger.warning("[credit_limit_resume] could not save %s", self._limit_resume_path, exc_info=True)

    @staticmethod
    def _is_limit_resume_prompt(item) -> bool:
        return getattr(item, "text", None) == _LIMIT_RESUME_PROMPT

    def _remove_limit_resume_prompts(self, state: TelegramSessionState) -> None:
        """vault-gqcu: a stop also withdraws a resume prompt queued but not yet delivered."""
        queued = _drain_queue(state.hook_state.message_queue)
        for item in queued:
            if not self._is_limit_resume_prompt(item):
                state.hook_state.enqueue(item)
        state.pending_messages = [m for m in state.pending_messages if not self._is_limit_resume_prompt(m)]

    def _limit_resume_prompt_waiting(self, state: TelegramSessionState) -> bool:
        if any(self._is_limit_resume_prompt(m) for m in state.pending_messages):
            return True
        return any(self._is_limit_resume_prompt(m) for m in list(state.hook_state.message_queue._queue))

    def _give_up_limit_resume(
        self, route: TelegramRoute, state: TelegramSessionState | None, attempts: int, *, reason: str
    ) -> None:
        """vault-gqcu: after the bounded retries, tell the topic so a person or parent can continue it.

        The notice is kept on disk until Telegram has taken it, so a failed send
        or a restart in between does not strand the work silently.
        """
        logger.warning(
            "[credit_limit_resume] route=%s gave up after %d resumes reason=%s",
            route,
            attempts,
            reason,
        )
        text = (
            _LIMIT_RESUME_GAVE_UP_SAME_LIMIT if reason == "same_limit" else _LIMIT_RESUME_GAVE_UP_NO_TURN
        ).format(attempts=attempts)
        # Replace the resume with the notice in memory, then write both in one file replacement.
        self._route_limit_resume_inflight.pop(route, None)
        self._route_limit_resume_attempts.pop(route, None)
        self._route_limit_resume_at.pop(route, None)
        self._route_limit_resume_reset.pop(route, None)
        self._route_limit_gave_up[route] = text
        self._save_limit_resumes()
        self._send_limit_gave_up_notices()

    def _send_limit_gave_up_notices(self) -> None:
        for route, text in list(self._route_limit_gave_up.items()):
            if route in self._route_limit_gave_up_sending:
                continue
            state = self._get_state(route, create=False)
            bot = self._bot_for_state(state) if state is not None else None
            if bot is None:
                continue  # kept; tried again on a later poll
            self._route_limit_gave_up_sending.add(route)
            task = asyncio.create_task(self._deliver_limit_gave_up_notice(route, bot, text))
            self._detached_wake_tasks.add(task)
            task.add_done_callback(self._on_detached_wake_done)

    async def _deliver_limit_gave_up_notice(self, route: TelegramRoute, bot, text: str) -> None:
        try:
            sent = await self._send_plain_with_retry(
                route=route, bot=bot, text=text, disable_notification=False
            )
            if sent is None:
                raise RuntimeError("notice not delivered")
        except Exception:
            logger.warning("[credit_limit_resume] give-up notice not delivered route=%s; kept", route, exc_info=True)
            return
        finally:
            self._route_limit_gave_up_sending.discard(route)
        if self._route_limit_gave_up.get(route) == text:
            del self._route_limit_gave_up[route]
            self._save_limit_resumes()

    def _drop_limit_resume(self, route: TelegramRoute) -> None:
        self._route_limit_resume_inflight.pop(route, None)
        self._route_limit_resume_attempts.pop(route, None)
        if self._route_limit_resume_at.pop(route, None) is not None:
            self._route_limit_resume_reset.pop(route, None)
            self._save_limit_resumes()

    def _settle_limit_resume(
        self,
        route: TelegramRoute,
        *,
        schedule_turn: bool,
        hold_until: float | None,
        limit_text: str | None,
        now: float,
    ) -> None:
        """vault-gqcu: record, keep or cancel the post-reset resume after one finished turn."""
        if schedule_turn:
            # Schedules keep their own re-arm (vault-ns5) and are not the
            # ordinary work a pending resume continues: leave it as it is.
            return
        parsed = _credit_limit.parse_credit_limit(limit_text, now) if limit_text is not None else None
        if parsed is None or parsed.reset_at is None or hold_until is None:
            # An ordinary turn ran without a (dated) limit: the work moved on.
            self._drop_limit_resume(route)
            return
        self._route_limit_resume_inflight.pop(route, None)
        attempts = self._route_limit_resume_attempts.get(route, 0)
        previous = self._route_limit_resume_reset.get(route)
        due = hold_until
        if attempts and previous is not None and abs(parsed.reset_at - previous) < 300:
            # The provider repeats a reset we already resumed for: back off, bounded.
            if attempts >= _LIMIT_RESUME_MAX_ATTEMPTS:
                self._give_up_limit_resume(
                    route, self._get_state(route, create=False), attempts, reason="same_limit"
                )
                return
            due = max(hold_until, now + _LIMIT_RESUME_BACKOFF_SECONDS * (3 ** (attempts - 1)))
        else:
            attempts = 0
        self._route_limit_resume_at[route] = due
        self._route_limit_resume_reset[route] = parsed.reset_at
        self._route_limit_resume_attempts[route] = attempts
        self._save_limit_resumes()
        logger.info(
            "[credit_limit_resume] route=%s will be resumed at %s attempt=%d",
            route,
            self._schedule_iso_timestamp(due),
            attempts + 1,
        )

    def _resume_limit_ended_routes_once(self, now: float | None = None) -> None:
        """vault-gqcu: after a usage-limit reset, resume a route whose turn ended on the limit."""
        if self._route_limit_gave_up:
            self._send_limit_gave_up_notices()
        if not self._route_limit_resume_at:
            return
        ts = now if now is not None else time.time()
        for route, due_at in list(self._route_limit_resume_at.items()):
            if ts < due_at:
                continue
            state = self._get_state(route, create=False)
            if state is None:
                continue  # not restored yet (or gone); keep it
            if state.hook_state.stop_latched_at is not None or state.hook_state.stop_requested_at is not None:
                # A stopped agent waits for new input (obs-2).
                self._drop_limit_resume(route)
                continue
            if state.busy or self._get_route_lock(route).locked():
                continue
            reserved_at = self._route_limit_resume_inflight.get(route)
            if reserved_at is not None:
                if (
                    ts - reserved_at < _LIMIT_RESUME_STALE_SECONDS
                    or self._limit_resume_prompt_waiting(state)
                    or self._has_wake_worthy_queue(state)
                ):
                    continue
                # The resumed turn never settled (refused preflight, failure):
                # release the reservation and try again, within the same bound.
                self._route_limit_resume_inflight.pop(route, None)
                attempts = self._route_limit_resume_attempts.get(route, 0)
                if attempts >= _LIMIT_RESUME_MAX_ATTEMPTS:
                    self._give_up_limit_resume(route, state, attempts, reason="no_turn")
                    continue
            hold = self._route_credit_limit_until.get(route)
            if hold is not None and ts < hold:
                self._route_limit_resume_at[route] = hold
                self._save_limit_resumes()
                continue
            # Kept on disk until the next ordinary turn on this route settles it.
            self._route_limit_resume_inflight[route] = ts
            if self._has_wake_worthy_queue(state):
                # Input that will start a turn is already waiting; its delivery is the resume.
                continue
            self._route_limit_resume_attempts[route] = self._route_limit_resume_attempts.get(route, 0) + 1
            self._save_limit_resumes()
            state.hook_state.enqueue(QueuedMessage(text=_LIMIT_RESUME_PROMPT))
            logger.info("[credit_limit_resume] resuming route=%s after the usage-limit reset", route)

    def _replay_parent_owed_wakes_once(self) -> None:
        """obs-121: start pending wakes that owe a lineage parent once the child is free.

        A parent's re-check that reached an idle child whose route or chat was
        momentarily busy is kept on the record (``wake_requested`` with
        ``wake_source_route``) rather than queued, so its answer still calls the
        parent back. Nothing else replays such a wake while the child is idle.
        """
        for record in list(self._fork_tasks_by_id.values()):
            if not record.wake_requested or record.wake_source_route is None:
                continue
            if record.terminal_request is not None:
                continue
            running = self._fork_task_tasks.get(record.task_id)
            if running is not None and not running.done():
                continue
            child_state = self._get_state(record.child_route, create=False)
            if child_state is None:
                continue
            if (
                child_state.busy
                or child_state.hook_state.pause_queue_delivery
                or self._get_route_lock(child_state.route).locked()
            ):
                continue
            pending = self._parent_owed_wake_tasks
            existing = pending.get(record.task_id)
            if existing is not None and not existing.done():
                continue
            task = asyncio.create_task(self._replay_pending_team_worker_wake(record))
            pending[record.task_id] = task
            self._detached_wake_tasks.add(task)
            task.add_done_callback(self._on_detached_wake_done)
            task.add_done_callback(
                lambda done, task_id=record.task_id: (
                    self._parent_owed_wake_tasks.pop(task_id, None)
                    if self._parent_owed_wake_tasks.get(task_id) is done
                    else None
                )
            )

    async def _poll_background_queues_once(self) -> None:
        """Dispatch queued delivery without awaiting any recipient's full turn."""
        if self._maintenance_restart_requested:
            # vault-b22t.5: the restart marker already carries this input; a
            # delivery started now would hand it over again after the restart.
            return
        if not self._startup_resume_done and self._startup_hold_until:
            if time.monotonic() < self._startup_hold_until:
                return
            self._startup_resume_done = True
            logger.warning(
                "[maintenance_restart] startup delivery hold expired before the resume step; delivering anyway"
            )
        # A buffered native append may finish just after turn_end.
        self._reconcile_callback_writes()
        if self._inbox_wake_poll_task is None or self._inbox_wake_poll_task.done():
            # Inbox discovery may await a worker's Telegram wake marker. It must
            # not prevent completed-child queues on other routes being serviced.
            task = asyncio.create_task(self._poll_team_worker_inbox_wakes())
            self._inbox_wake_poll_task = task
            self._detached_wake_tasks.add(task)
            task.add_done_callback(self._on_detached_wake_done)
        self._replay_parent_owed_wakes_once()
        self._resume_limit_ended_routes_once()
        due = await self._due_on_core()
        for state in list(self._states_by_route.values()):
            self._release_child_held_notices(state)
            delivery = self._background_delivery_tasks.get(state.route)
            if delivery is not None and not delivery.done():
                continue
            bot = self._bot_for_state(state)
            if bot is None:
                continue
            if state.busy or state.hook_state.pause_queue_delivery:
                continue
            if state.hook_state.stop_latched_at is not None:
                # A stopped task's queue waits for explicit new input (obs-2).
                continue
            # Route locks serialize work. Telegram delivery, including other
            # topics' lifecycle requests in this group, must never gate a wake.
            # Leave queue ownership with the route until delivery starts.
            pending_depth = state.hook_state.message_queue.qsize() + len(
                state.pending_messages
            )
            wanted = due.get(state.session_id or "")
            if (pending_depth == 0 and not wanted) or state.route in self._pending_resume_entries:
                continue
            if self._get_route_lock(state.route).locked():
                continue
            if wanted == "run" and not pending_depth:
                # A time of its own has come, or work after its answer: nothing to show for it.
                self._start_core(state)
                continue
            if not wanted and not self._has_wake_worthy_queue(state):
                continue
            claim = self._inbox_claims.get(self._route_inbox_target_keys_by_route.get(state.route))
            if claim is not None and claim.locked():
                continue
            backoff = self._auto_delivery_backoff.get(state.route)
            if backoff is not None and time.monotonic() < backoff[1]:
                continue
            task = asyncio.create_task(self._deliver_background_queue(state, on_core=wanted == "turn"))
            self._background_delivery_tasks[state.route] = task
            self._detached_wake_tasks.add(task)
            task.add_done_callback(
                lambda done, route=state.route: self._on_background_delivery_done(route, done)
            )

    def _core_begins(self, entries: list[_maint.ResumeEntry], seconds: float | None) -> list[_maint.ResumeEntry]:
        """obs-137.8: once at OBS's start. Old turns on the core are stopped, and the others go on whatever
        the snapshot says. So a child that OBS had just launched isn't one that was cut off."""
        door = core_runner.door()
        try:
            if door.damaged() or not door.exists():
                return []
            core_runner.begins(seconds, {e.session_id for e in entries})
            self._core_started = True
            due = door.due()
        except core_door.DoorClosed as exc:
            logger.warning("[core] nothing is resumed yet: %s", exc)
            return []
        there = {(e.chat_id, e.thread_id) for e in entries}
        return [
            _maint.ResumeEntry(r.child_route.chat_id, r.child_route.thread_id, r.child_session_id, task_id=r.task_id,
                               team_name=r.team_name, agent_name=r.agent_name)
            for r in self._fork_tasks_by_id.values()
            if r.callback_owed and r.error == _RESTART_INTERRUPTED_ERROR and due.get(r.child_session_id or "") == "turn"
            and (r.child_route.chat_id, r.child_route.thread_id) not in there
        ]

    async def _due_on_core(self) -> dict[str, str]:
        """What agents on the new core need from OBS, by session (obs-137.8). One look for all of them."""
        door = core_runner.door()
        try:
            if door.damaged():
                raise core_door.DoorClosed("the door's database is damaged; nothing goes on until somebody mends it")
            if not await asyncio.to_thread(door.exists):
                return {}
            if not self._core_started:
                # After a crash. A turn that OBS starts again itself, however old, isn't touched.
                keep = {s.session_id for s in self._states_by_route.values()
                        if s.session_id and (s.busy or s.route in self._pending_resume_entries)}
                await asyncio.to_thread(core_runner.begins, _maint.max_age_from_env(), keep)
                self._core_started = True
            elif time.monotonic() - door.checked >= 3600:
                await asyncio.to_thread(core_runner.check)
            return await asyncio.to_thread(door.due)
        except core_door.DoorClosed as exc:
            logger.warning("[core] nothing is shown or started now: %s", exc)
            self._door_is_damaged(door)
            return {}

    def _door_is_damaged(self, door: core_door.Door) -> None:
        """Agents hear of it once. Until one of them has mended it, everything on the core stands still."""
        try:
            why = (door.home / "door.damaged").read_text().strip()
        except OSError:
            return  # not damaged, only out of reach for a moment
        if why == self._door_damage:
            return
        self._door_damage = why
        logger.error("[core] ALERT: the door's database is damaged: %s", why)
        self._alert_agents(
            "The door's database is damaged; work in this folder stands still",
            f"The database that brings messages to agents ({door.home}/door.db) is damaged: {why}. "
            "Other folders can run. Telegram updates wait at Telegram until somebody mends this one by hand: "
            f"`obs-core mend '{door.home}'` (the binary is the one OBS runs, releases/core-…/obs-cli). It puts the "
            "damaged one aside, fills a new one from the conversation files, and prints what was open or waiting. "
            "Nothing of that goes on by itself: please see to it that whoever still needs an answer gets one, and "
            "find out how it was damaged.",
            f"core-door:{why}")

    def _start_core(self, state: TelegramSessionState) -> None:
        if state.hook_state.stop_latched_at is not None or core_runner.alive(state.session_manager):
            return
        task = asyncio.create_task(core_runner.start(state.session_manager))
        self._background_delivery_tasks[state.route] = task
        self._detached_wake_tasks.add(task)
        task.add_done_callback(lambda done, route=state.route: self._on_background_delivery_done(route, done))

    @staticmethod
    def _runs_cli_tool_hooks(state: TelegramSessionState) -> bool:
        """Only a Claude CLI session runs OBS's PostToolUse hook (not Antigravity/Gemini)."""
        try:
            from obs_agent.agy_client import is_agy_model

            model = state.session_manager.effective_model
            return not (isinstance(model, str) and is_agy_model(model))
        except Exception:
            return True

    @staticmethod
    def _hold_kept_notices(state: TelegramSessionState, kept: list) -> None:
        held = state.held_notices
        held.extend(item for item in kept if not getattr(item, "is_human", False)
                    and not any(item is h for h in held))

    @staticmethod
    def _is_wake_worthy(state: TelegramSessionState, items: list) -> bool:
        """A person's message, or anything not held back (at a stop, or obs-127's held child notices), starts a turn."""
        held = [*state.held_notices, *(notice for notice, _task_id, _at in state.child_held_notices)]
        items = [item for item in items if getattr(item, "stopped", False) is not True]
        if not held:
            return bool(items)
        return any(getattr(item, "is_human", False) or not any(item is h for h in held)
                   for item in items)

    @classmethod
    def _has_wake_worthy_queue(cls, state: TelegramSessionState) -> bool:
        queued = list(getattr(state.hook_state.message_queue, "_queue", ()))
        return cls._is_wake_worthy(state, [*state.pending_messages, *queued])

    def _on_background_delivery_done(self, route: TelegramRoute, task: asyncio.Task) -> None:
        if self._background_delivery_tasks.get(route) is task:
            self._background_delivery_tasks.pop(route, None)
        self._on_detached_wake_done(task)

    async def _deliver_background_queue(self, state: TelegramSessionState, *, on_core: bool = False) -> None:
        lock = self._get_route_lock(state.route)
        if lock.locked():
            return
        async with lock:
            bot = self._bot_for_state(state)
            if (
                bot is None
                or state.busy
                or state.hook_state.pause_queue_delivery
                or state.hook_state.stop_latched_at is not None
            ):
                return
            queued = _drain_queue(state.hook_state.message_queue)
            if not queued and not state.pending_messages and not on_core:
                return
            if not on_core and not self._is_wake_worthy(state, [*state.pending_messages, *queued]):
                state.pending_messages.extend(queued)
                return
            logger.info(
                "Auto-delivering queued updates route=%s queued=%d pending=%d",
                state.route, len(queued), len(state.pending_messages),
            )
            state.pending_messages.extend(queued)
            first, _ = first_routing_group(state.pending_messages)
            trigger_message = first[-1] if first else None
            # Reserve this route before asynchronous session/transport startup.
            state.busy = True
            prior_failures = self._auto_delivery_backoff.get(state.route, (0, 0.0))[0]
            outcome = None
            raised = True
            try:
                outcome = await self._run_and_send(
                    state=state,
                    user_text=_AUTO_DELIVERY_PROMPT,
                    bot=bot,
                    trigger_message=trigger_message,
                    # One visible error per failure streak, not one per retry.
                    quiet_error=prior_failures > 0,
                )
                raised = False
            finally:
                state.busy = False
                self._record_auto_delivery_outcome(
                    state.route,
                    failed=raised or (isinstance(outcome, _RunOutcome) and outcome.failed),
                )

    def _record_auto_delivery_outcome(self, route: TelegramRoute, *, failed: bool) -> None:
        """Exponential backoff for auto-delivery that keeps failing (vault-qjit)."""
        if not failed:
            self._auto_delivery_backoff.pop(route, None)
            return
        failures = self._auto_delivery_backoff.get(route, (0, 0.0))[0] + 1
        delay = min(
            _AUTO_DELIVERY_BACKOFF_BASE_SECONDS * (2 ** (failures - 1)),
            _AUTO_DELIVERY_BACKOFF_MAX_SECONDS,
        )
        self._auto_delivery_backoff[route] = (failures, time.monotonic() + delay)
        logger.warning(
            "[auto_delivery] run failed route=%s consecutive=%d next_retry_in=%.0fs",
            route, failures, delay,
        )

    async def _background_poller_loop(self) -> None:
        """Poll for queued background messages and auto-deliver when idle."""
        while True:
            try:
                await asyncio.sleep(self._background_poll_seconds)
                try:
                    # obs-89: heartbeat of the state file, and old failures ageing out of the window.
                    self._handle_fleet_transition(self._fleet_health.tick())
                except Exception:
                    logger.warning("[fleet_health] tick failed", exc_info=True)
                self._schedule_name_refresh()
                await self._poll_background_queues_once()
            except asyncio.CancelledError:
                break
            except Exception:
                logger.exception("Background poller iteration failed")

    def _build_message_link(self, route: TelegramRoute, message_id: int) -> str | None:
        if message_id < 0:
            message_id = self._outbox.resolve(route, message_id)
            if message_id is None:
                return self._build_topic_link(route)
        chat_token = self._tree_chat_token(route.chat_id)
        if chat_token is None:
            return None
        if route.thread_id is None:
            return f"https://t.me/c/{chat_token}/{message_id}"
        return f"https://t.me/c/{chat_token}/{route.thread_id}/{message_id}"

    def _resolve_runtime_log_file(self) -> str | None:
        for key in ("OBS_RUNTIME_LOG_FILE", "OBS_TELEGRAM_LOG_FILE"):
            value = (os.environ.get(key) or "").strip()
            if value:
                return value
        return None

    def _write_case_report(
        self,
        *,
        route: TelegramRoute,
        trigger_message_id: int,
        trigger_user_id: int,
        comment: str,
    ) -> Path:
        now_utc = datetime.now(timezone.utc)
        timestamp_slug = now_utc.strftime("%Y%m%d-%H%M%S")
        thread_part = (
            f"topic{route.thread_id}"
            if route.thread_id is not None
            else "general"
        )
        filename = (
            f"case-{timestamp_slug}-chat{route.chat_id}-{thread_part}-{uuid.uuid4().hex[:8]}.md"
        )
        report_dir = self._config.claude_path / "reports" / "cases"
        report_dir.mkdir(parents=True, exist_ok=True)
        report_path = report_dir / filename

        state = self._get_state(route, create=False)
        session_id = state.session_id if state is not None else None
        session_head = self._session_heads.get(session_id or "")
        session_jsonl = (
            find_session_jsonl(session_id=session_id, cwd=self._config.vault_path)
            if session_id
            else None
        )

        bound = self._message_map.get((route.chat_id, trigger_message_id))
        bound_uuid = bound.jsonl_uuid if bound is not None else None
        bound_session = bound.session_id if bound is not None else None
        trigger_link = self._build_message_link(route, trigger_message_id)
        if trigger_link:  # the report is a file
            trigger_link = self._notes_link(trigger_link, in_topic=route.thread_id is not None)
        log_file = self._resolve_runtime_log_file()
        normalized_comment = comment.strip() or "(no comment provided)"

        lines = [
            "# Telegram Case Report",
            "",
            f"- Created (UTC): {now_utc.isoformat(timespec='seconds')}",
            f"- Trigger comment: {normalized_comment}",
            f"- Chat ID: {route.chat_id}",
            f"- Topic thread ID: {route.thread_id if route.thread_id is not None else '(General)'}",
            f"- Topic title: {self._current_topic_title(route)}",
            f"- Trigger message ID: {trigger_message_id}",
            f"- Trigger message link: {trigger_link or '(unavailable for this chat id)'}",
            f"- Trigger user ID: {trigger_user_id}",
            f"- Active route session ID: {session_id or '(none)'}",
            f"- Active route head UUID: {session_head or '(none)'}",
            f"- Trigger binding UUID: {bound_uuid or '(none)'}",
            f"- Trigger binding session ID: {bound_session or '(none)'}",
            f"- Session JSONL: {session_jsonl or '(none)'}",
            f"- State DB: {self._config.telegram_state_db_path}",
            f"- Runtime PID: {os.getpid()}",
            f"- Runtime log file: {log_file or '(OBS_RUNTIME_LOG_FILE not set)'}",
            "",
            "## Notes",
            "- This file was created by `/report` for later debugging.",
            "- Correlate with logs using timestamp + chat/topic/message identifiers above.",
            "",
        ]
        report_path.write_text("\n".join(lines), encoding="utf-8")
        return report_path

    def _find_bound_message_id(
        self,
        *,
        session_id: str,
        jsonl_uuid: str,
        preferred_route: TelegramRoute | None = None,
    ) -> tuple[TelegramRoute, int] | None:
        matches = [
            (binding.route, message_id, binding.role)
            for (chat_id, message_id), binding in self._message_map.items()
            if chat_id == (preferred_route.chat_id if preferred_route else chat_id)
            and binding.session_id == session_id
            and binding.jsonl_uuid == jsonl_uuid
            and (preferred_route is None or binding.route == preferred_route)
        ]
        if not matches:
            matches = [
                (binding.route, message_id, binding.role)
                for (_chat_id, message_id), binding in self._message_map.items()
                if binding.session_id == session_id and binding.jsonl_uuid == jsonl_uuid
            ]
        if not matches:
            return None
        preferred = [
            item
            for item in matches
            if item[2] != "system" and not self._is_system_message_id(
                chat_id=item[0].chat_id,
                message_id=item[1],
            )
        ]
        chosen = preferred if preferred else matches
        route, message_id, _role = max(chosen, key=lambda item: item[1])
        return route, message_id

    def _next_topic_title(self, state: TelegramSessionState, explicit: str | None) -> str:
        _alias, title = self._next_topic_alias_and_title(state, explicit)
        return title

    @staticmethod
    def _looks_like_topic_emoji_token(token: str | None) -> bool:
        normalized = (token or "").strip()
        if not normalized:
            return False
        return not any(char.isalnum() for char in normalized)

    def _random_topic_title(self) -> str:
        left, right = random.sample(_RANDOM_TOPIC_WORDS, 2)
        return f"{left.title()} {right.title()}"

    async def _available_forum_topic_icons(self, bot) -> list[tuple[str, str]]:
        try:
            stickers = await bot.get_forum_topic_icon_stickers()
        except Exception:
            logger.debug("Failed loading forum topic icon stickers", exc_info=True)
            return []
        icons: list[tuple[str, str]] = []
        seen: set[str] = set()
        for sticker in stickers:
            emoji = str(getattr(sticker, "emoji", "") or "").strip()
            custom_emoji_id = str(getattr(sticker, "custom_emoji_id", "") or "").strip()
            if not emoji or not custom_emoji_id or custom_emoji_id in seen:
                continue
            seen.add(custom_emoji_id)
            icons.append((emoji, custom_emoji_id))
        return icons

    async def _resolve_new_topic_visibility(
        self,
        *,
        state: TelegramSessionState,
        bot,
        raw_args: str | None,
    ) -> tuple[str, str | None, str | None]:
        normalized_args = " ".join((raw_args or "").split()).strip()
        tokens = normalized_args.split() if normalized_args else []
        requested_emoji: str | None = None
        if tokens and self._looks_like_topic_emoji_token(tokens[0]):
            requested_emoji = tokens[0]
            tokens = tokens[1:]
        requested_title = normalize_lineage_name(" ".join(tokens))
        if not requested_title:
            requested_title = self._random_topic_title()

        current_icon = (
            state.topic_icon_custom_emoji_id
            or self._topic_metadata_for_route(state.route).icon_custom_emoji_id
        )
        available_icons = await self._available_forum_topic_icons(bot)
        emoji_to_id = {emoji: custom_id for emoji, custom_id in available_icons}
        chosen_emoji: str | None = None
        chosen_icon: str | None = None
        if requested_emoji and requested_emoji in emoji_to_id:
            chosen_emoji = requested_emoji
            chosen_icon = emoji_to_id[requested_emoji]
        else:
            choices = [(emoji, custom_id) for emoji, custom_id in available_icons if custom_id != current_icon]
            if not choices:
                choices = list(available_icons)
            if choices:
                chosen_emoji, chosen_icon = random.choice(choices)
        return requested_title, chosen_emoji, chosen_icon

    async def _apply_topic_visibility(
        self,
        *,
        route: TelegramRoute,
        bot,
        title: str,
        icon_custom_emoji_id: str | None,
    ) -> None:
        normalized_title = normalize_lineage_name(title) or self._default_topic_title(route)
        if route.thread_id is not None:
            try:
                await bot.edit_forum_topic(
                    chat_id=route.chat_id,
                    message_thread_id=route.thread_id,
                    name=normalized_title,
                    icon_custom_emoji_id=icon_custom_emoji_id,
                )
            except Exception:
                logger.warning(
                    "Failed editing forum topic route=%s title=%s icon=%s",
                    route,
                    normalized_title,
                    icon_custom_emoji_id,
                    exc_info=True,
                )
        self._set_topic_metadata(
            route=route,
            title=normalized_title,
            icon_custom_emoji_id=icon_custom_emoji_id,
        )

    def _update_topic_metadata_from_update(self, update: Update) -> None:
        if update.effective_message is None:
            return
        self._update_topic_metadata_from_message(update.effective_message)

    async def handle_forum_topic_created(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        _ = context
        self._update_topic_metadata_from_update(update)

    async def handle_forum_topic_edited(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        _ = context
        self._update_topic_metadata_from_update(update)

    async def _maybe_finalize_joined_allowed_user(
        self,
        *,
        chat_id: int,
        joined_user_id: int,
        joined_username: str | None,
    ) -> bool:
        if chat_id >= 0:
            return False
        provisioner = self._build_userbot_provisioner()
        try:
            left = await provisioner.finalize_joined_allowed_user(
                chat_id=chat_id,
                joined_user_id=joined_user_id,
                joined_username=joined_username,
            )
        except Exception:
            logger.exception(
                "Failed finalizing joined allowed user chat_id=%s joined_user_id=%s",
                chat_id,
                joined_user_id,
            )
            return False
        if left:
            logger.info(
                "Userbot left chat_id=%s after allowed user_id=%s joined",
                chat_id,
                joined_user_id,
            )
        return left

    async def handle_new_chat_members(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        _ = context
        if update.effective_message is None:
            return
        message = update.effective_message
        joined_members = list(getattr(message, "new_chat_members", []) or [])
        if not joined_members:
            return
        joined_allowed_user = next(
            (
                member
                for member in joined_members
                if isinstance(getattr(member, "id", None), int) and self._is_authorized(int(member.id))
            ),
            None,
        )
        if joined_allowed_user is None:
            return

        await self._maybe_finalize_joined_allowed_user(
            chat_id=message.chat_id,
            joined_user_id=int(joined_allowed_user.id),
            joined_username=self._coerce_username(joined_allowed_user),
        )

    async def _drop_route_state(
        self,
        route: TelegramRoute,
        *,
        terminal_status: str | None = None,
    ) -> None:
        self._outbox.retire(route)
        if self._update_table is not None:
            self._update_table.done_topic(route.chat_id, route.thread_id, "topic_gone")
        self._cancel_launcher_waits(route)
        self._state_store._require_conn().execute(
            "DELETE FROM telegram_callbacks WHERE chat=? AND topic IS ?", (route.chat_id, route.thread_id),
        )
        if terminal_status:
            self._mark_task_terminal_request(route, terminal_status)
            await self._cancel_route_fork_tasks(route, status=terminal_status)
            self._sweep_route_team_worker_mappings(
                route,
                terminal_status=terminal_status,
            )
        stale_session_ids = [
            session_id
            for session_id, mapped_route in self._route_by_session_id.items()
            if mapped_route == route
        ]
        # Track dropped agent names so collision detection allows respawn
        inbox_key = self._route_inbox_target_keys_by_route.get(route)
        self._remove_route_inbox_target(route)
        state = self._states_by_route.pop(route, None)
        self._route_locks.pop(route, None)
        self._prune_bindings_for_route(route)
        self._topic_metadata_by_route.pop(route, None)
        self._delete_topic_schedules_for_route(route)
        self._state_store.delete_route_state(
            chat_id=route.chat_id,
            thread_id=route.thread_id,
        )
        if state is None:
            return
        if state.session_id:
            stale_session_ids.append(state.session_id)
        self._unbind_route_sessions(route)
        for session_id in stale_session_ids:
            self._session_heads.pop(session_id, None)
            self._state_store.delete_session_head(session_id=session_id)
        try:
            await state.session_manager.disconnect()
        finally:
            state.hook_state.reset()

    # CACHE-PREFIX WARNING: AgentTask fork=true children start from a byte copy of the
    # parent's JSONL (fork_session_jsonl). The child's first request must be an
    # append of the parent's last request; child-only tools/env/system differences
    # invalidate the whole shared prefix.
    # A break is silent: no error, the API just re-bills the whole conversation.
    # Live check: scripts/cache_regression.py parallel_fork recovery (docs/cache-proxy-safety.md).
    async def _create_child_fork_topic(
        self,
        *,
        parent_state: TelegramSessionState,
        bot,
        source_session_id: str | None,
        source_uuid: str | None,
        source_route: TelegramRoute,
        source_message_id: int | None,
        topic_name: str,
        child_service_html: str,
        source_jsonl_path: Path | None = None,
        notify_on_completion: bool,
        is_fork: bool = True,
        team_name: str | None = None,
        agent_name: str | None = None,
        lineage_name: str | None = None,
        lineage_origin: str | None = None,
        model: str | None = None,
        model_choice: str | None = None,
        effort: str | None = None,
        inherit_schedules: bool = True,
        env_override: dict[str, str] | None = None,
        temperature: float | None = None,
        user_hooks: dict[str, str] | None = None,
        inherit_hooks: bool = False,
        launcher_lineage: bool = False,
    ) -> dict[str, Any]:
        from obs_agent.effort import child_effort_override, build_effort_env, resolve_effort

        # A fork copies its parent's transcript, so it starts on the parent's version and
        # keeps it for that session (SessionManager.effective_model); an alias moves on at its
        # next new session.
        child_request = model_choice or (
            model_request(model) if model else parent_state.session_manager.requested_model
        )
        # The model the child's first session runs on: the given (resolved) one, else for a
        # fork the parent's running version (the copied history's), else the request resolved.
        child_model = resolve_model(model) if model else (
            parent_state.session_manager.effective_model if is_fork else resolve_model(child_request)
        )
        if is_fork and not model and source_session_id and source_session_id != parent_state.session_id:
            # /fork on a message of an older session copies that session's history: run the
            # version it was written on when it is of the same line (CACHE-PREFIX WARNING).
            source_version = _session_mod.session_model(source_session_id, self._config.vault_path)
            if source_version and _same_model_line(child_request, source_version):
                child_model = source_version + child_model[len(split_context_suffix(child_model)[0]):]
        if is_fork:
            budgeted = _fork_keeps_parent_budget(child_model, parent_state.session_manager.effective_model)
            if budgeted != child_model:
                child_model = budgeted
            # The stored choice keeps the budget the child starts with (obs-115).
            model_suffix = child_model[len(split_context_suffix(child_model)[0]):]
            if model_suffix and split_context_suffix(child_request)[1] is None:
                child_request = child_request + model_suffix
        r38_mode, env_override = self._r38_launch_mode(
            parent_state=parent_state,
            child_model=child_model,
            env_override=env_override,
            source_session_id=source_session_id,
        )
        from obs_agent.agy_client import AGY_MODELS, is_agy_model

        if is_agy_model(child_model):
            if is_fork:
                raise RuntimeError("Antigravity AgentTask supports fresh sessions only; forks are not yet supported")
            if user_hooks or inherit_hooks or env_override or temperature is not None:
                raise RuntimeError("Antigravity AgentTask does not yet support hooks, env overrides or temperature")
            if parse_context_suffix(child_model)[0].lower() not in AGY_MODELS:
                raise RuntimeError("Requested Gemini model is not available in the verified Antigravity account")
        if model:
            # A Spark alias for a model the Sparks are not serving (or a window
            # larger than the serving profile) fails here with a clear message,
            # before any topic or JSONL fork exists. Fails open if unreachable.
            from obs_agent.spark import check_spark_available, is_spark_model

            if is_spark_model(child_model):
                await asyncio.to_thread(
                    check_spark_available, child_model, parse_context_suffix(child_model)[1]
                )
        selected_effort = child_effort_override(
            effort, parent_effort=parent_state.session_manager.effective_effort,
            model=model, session_env=env_override,
        )
        new_effort = getattr(self._config, "new_session_effort_level", None)
        if (
            new_effort
            and not is_fork
            and (effort is None or not str(effort).strip())
            and not (env_override or {}).get("CLAUDE_CODE_EFFORT_LEVEL")
        ):
            # Fresh sessions share no prompt cache with the parent, so they take
            # the new-session default; forks keep inheriting (cache key).
            selected_effort = new_effort
        # Check malformed extra-body JSON before creating the topic or forking JSONL.
        build_effort_env(child_model, resolve_effort(
            child_model, override=selected_effort,
            configured=self._config.effort_level,
            model_defaults=self._config.model_effort_levels,
            environ=os.environ, session_env=env_override,
        ), {**os.environ, **(env_override or {})})
        child_lineage: tuple[str, ...] | None = None
        normalized_lineage_name = normalize_lineage_name(lineage_name)
        if normalized_lineage_name:
            parent_lineage = self._ensure_state_lineage(
                parent_state,
                # A fork of a foreign session_source belongs under the LAUNCHER in the tree,
                # never under the source session's own lineage.
                session_id=(parent_state.session_id if launcher_lineage else None)
                or source_session_id
                or parent_state.session_id,
            )
            child_lineage = parent_lineage + (normalized_lineage_name,)
            # Children inherit the parent's root_team_key — only trunk generates
            # a new timestamp-based key. The agent_name is always computed fresh.
            default_agent_name = agent_name_for_lineage(child_lineage)
            parent_team_key = self._get_parent_team_key(parent_state)
            team_name = (team_name or "").strip() or parent_team_key or root_team_key_for_lineage(child_lineage)
            agent_name = (agent_name or "").strip() or default_agent_name
            if not (team_name or "").strip():
                team_name = root_team_key_for_lineage(child_lineage)
            if not _SAFE_AGENT_IDENTITY_RE.fullmatch(agent_name.lower()):
                raise ValueError("agent_name must be hash-prefixed stable identity")
            if agent_name != default_agent_name:
                # ops-641.3: parent and ancestor lookups (search_team, bootstraps,
                # SendInboxMessage from children) recompute names from the lineage,
                # so an explicit agent_name that differed from the lineage-derived
                # one was unreachable under the name its children used. The leaf
                # now carries the explicit name, so both are the same name.
                expected_prefix = default_agent_name.split("-", 1)[0] + "-"
                leaf = agent_name[len(expected_prefix):] if agent_name.startswith(expected_prefix) else ""
                if not leaf or agent_name_for_lineage(parent_lineage + (leaf,)) != agent_name:
                    raise ValueError(
                        f"agent_name {agent_name!r} must be {expected_prefix!r} (this parent's "
                        "lineage hash) followed by a lowercase slug; nothing was launched"
                    )
                normalized_lineage_name = leaf
                child_lineage = parent_lineage + (leaf,)
            # Collision detection is based on current bindings, not merely on
            # inbox-file existence. Deleted topics intentionally leave inbox
            # files behind so backlog can survive until the same identity is
            # respawned.
            is_auto_generated = bool(
                re.match(r"^F\d+$", normalized_lineage_name, re.IGNORECASE)
            )
            if team_name and agent_name:
                inbox_path = (
                    Path.home() / ".claude" / "teams" / team_name
                    / "inboxes" / f"{agent_name}.json"
                )
                agent_key = self._team_worker_key(team_name, agent_name)
                projection_is_bound = False
                if agent_key is not None:
                    projection_is_bound = (
                        self._resolve_route_inbox_target(
                            team_name=team_name,
                            agent_name=agent_name,
                        ) is not None
                        or self._resolve_team_worker_record(
                            team_name=team_name,
                            agent_name=agent_name,
                        ) is not None
                    )
                if inbox_path.exists() and projection_is_bound:
                    if is_auto_generated:
                        # Auto-increment: try F2, F3, ... until we find a free name
                        counter = int(normalized_lineage_name[1:])
                        for attempt in range(100):
                            counter += 1
                            candidate_name = f"F{counter}"
                            candidate_lineage = parent_lineage + (candidate_name,)
                            _, candidate_agent = self._default_team_projection(candidate_lineage)
                            candidate_inbox = (
                                Path.home() / ".claude" / "teams" / team_name
                                / "inboxes" / f"{candidate_agent}.json"
                            )
                            candidate_bound = (
                                self._resolve_route_inbox_target(
                                    team_name=team_name,
                                    agent_name=candidate_agent,
                                ) is not None
                                or self._resolve_team_worker_record(
                                    team_name=team_name,
                                    agent_name=candidate_agent,
                                ) is not None
                            )
                            if not candidate_inbox.exists() or not candidate_bound:
                                # Found a free name — update everything
                                normalized_lineage_name = candidate_name
                                child_lineage = candidate_lineage
                                agent_name = candidate_agent
                                # Update the parent's fork counter so next auto-gen starts from here
                                parent_state.child_fork_count = counter
                                self._persist_state_for_route(parent_state.route)
                                break
                        else:
                            raise RuntimeError(
                                f"Agent name collision: could not find a free auto-generated name "
                                f"after 100 attempts in team '{team_name}'."
                            )
                    else:
                        raise RuntimeError(
                            f"Agent name collision: '{agent_name}' already exists in team '{team_name}'. "
                            f"Choose a different name for this child agent."
                        )
        if is_fork:
            if not source_session_id or not source_uuid:
                raise RuntimeError("Cannot create fork child topic: source session head is unavailable")
            if source_jsonl_path is not None:
                safe_target = resolve_safe_jsonl_target(
                    session_id=source_session_id,
                    cwd=self._config.vault_path,
                    preferred_uuid=source_uuid,
                    source_path=source_jsonl_path,
                )
                safe_uuid = safe_target.target_uuid if safe_target is not None else source_uuid
            else:
                safe_uuid, _health = self._resolve_safe_jsonl_target(
                    session_id=source_session_id,
                    preferred_uuid=source_uuid,
                    purpose="create_child_fork",
                )
            if not safe_uuid:
                raise RuntimeError("Cannot create fork child topic: source session has no safe JSONL head")
            source_uuid = safe_uuid
            child_session_id = fork_session_jsonl(
                session_id=source_session_id,
                target_uuid=source_uuid,
                cwd=self._config.vault_path,
                source_path=source_jsonl_path,
                new_session_id=str(uuid.uuid4()),
            )
            self._set_session_head(
                session_id=child_session_id,
                jsonl_uuid=source_uuid,
            )
        else:
            child_session_id = ""
        parent_icon = (
            parent_state.topic_icon_custom_emoji_id
            or self._topic_metadata_for_route(parent_state.route).icon_custom_emoji_id
        )

        forum_topic = await self._enqueue_create_topic(
            route=TelegramRoute(chat_id=parent_state.route.chat_id, thread_id=None),
            topic_name=topic_name,
            icon_custom_emoji_id=parent_icon,
            fallback_bot=bot,
            priority=_PRIORITY_SYSTEM,
        )
        thread_id = getattr(forum_topic, "message_thread_id", None)
        if not isinstance(thread_id, int):
            raise RuntimeError("create_forum_topic returned no message_thread_id")
        raw_child_icon = getattr(forum_topic, "icon_custom_emoji_id", None)
        child_icon = (
            raw_child_icon.strip()
            if isinstance(raw_child_icon, str) and raw_child_icon.strip()
            else parent_icon
        )

        child_route = TelegramRoute(chat_id=parent_state.route.chat_id, thread_id=thread_id)
        if r38_mode is not None:
            # Before the child has a state or a session: nothing it says can predate its mark.
            self._r38_mark(child_route, r38_mode, reason=f"launched by {parent_state.route.chat_id}:{parent_state.route.thread_id}")
        child_state = self._get_state(
            child_route,
            topic_title=topic_name,
            apply_default_new_chat_hooks=False,
        )
        assert child_state is not None
        from obs_agent.spark_night import PI_TEAM

        # Mark ancestry once, at real topic allocation. Wakes and resumes can
        # reassign callback routing, but cannot mint or erase this provenance.
        child_state.spark_night_pi = team_name == PI_TEAM and self._spark_night_role(parent_state) == "pi"
        child_state.topic_title = topic_name
        child_state.topic_icon_custom_emoji_id = child_icon
        child_state.last_bot = bot
        child_state.warning_sent = False
        child_state.notify_on_completion = notify_on_completion
        self._set_topic_metadata(
            route=child_route,
            title=topic_name,
            icon_custom_emoji_id=child_icon,
        )
        if inherit_schedules:
            self._inherit_topic_schedules(
                parent_route=parent_state.route,
                child_route=child_route,
                is_fork=is_fork,
            )
        # Clear dropped key if name is being reused (respawn)
        await self._activate_route_session(child_state, child_session_id or None)
        team_env = self._build_team_worker_env(
            team_name=team_name,
            agent_name=agent_name,
        )
        # Merge user-provided env overrides (from AgentTask env parameter)
        if env_override:
            team_env.update(env_override)
        # Temperature takes precedence over thinking, but preserve unrelated fields.
        if temperature is not None:
            from obs_agent.effort import parse_extra_body

            body = parse_extra_body(team_env.get("CLAUDE_CODE_EXTRA_BODY"))
            body.update({"temperature": temperature, "thinking": {"type": "disabled"}})
            team_env["CLAUDE_CODE_EXTRA_BODY"] = json.dumps(body)
        base_team_env = self._build_team_worker_env(
            team_name=team_name,
            agent_name=agent_name,
        )
        child_state.session_manager.explicit_env_overrides = {
            key: value for key, value in team_env.items() if base_team_env.get(key) != value
        } or None
        child_state.session_manager.set_sdk_env_overrides(team_env)
        # Apply per-session model override. resolve_model handles shorthand
        # lookup and context suffix preservation. _build_options in session.py
        # picks up model_override and injects the right env vars (context window,
        # compaction threshold, API key) for non-Claude models. When no explicit
        # model is provided, inherit the parent's effective model instead of
        # falling back to the shared config default.
        child_state.session_manager.model_override = child_request
        if child_session_id:
            # A fork's copied history runs on the model it was written with; its next
            # new session follows the alias.
            _session_mod.record_session_model(child_session_id, child_model, replace=True)
        child_state.session_manager.effort_override = selected_effort
        # --- User hooks ---
        # Resolve effective hooks: explicit hooks take precedence, then
        # inheritance from the parent if inherit_hooks is True.
        effective_hooks = user_hooks
        if not effective_hooks and inherit_hooks:
            effective_hooks = parent_state.session_manager.user_hooks
        child_state.session_manager.user_hooks = effective_hooks
        if child_lineage is not None:
            self._prime_obs_bootstrap(
                child_state,
                lineage=child_lineage,
                origin=lineage_origin or ("user_fork" if is_fork else "agent_task_fresh"),
                is_fork=is_fork,
                parent_session_id=source_session_id,
                team_name=team_name,
                agent_name=agent_name,
                session_id=child_session_id or None,
            )

        source_link = (
            self._build_message_link(source_route, source_message_id)
            if source_message_id is not None
            else None
        )
        styled_service_html = self._underline_first_nonempty_line_html(child_service_html)
        # obs-54: the topic exists from here on; a failed notice must not abort
        # the launch and leave the topic empty with no task behind it.
        service_messages = await self._send_task_launch_notice(
            route=child_route,
            bot=bot,
            html_text=styled_service_html,
            underline=False,
            purpose="child service message",
        )
        service_message_id = self._sent_message_id(service_messages[0]) if service_messages else None
        if service_message_id is not None:
            if source_uuid is not None and child_session_id:
                self._record_message_binding(
                    route=child_route,
                    message_id=service_message_id,
                    jsonl_uuid=source_uuid,
                    session_id=child_session_id,
                    role="assistant",
                )
        session_marker_id: int | None = None
        session_marker_text = (
            f"session forked: {child_session_id}"
            if is_fork
            else "fresh session will be assigned on first turn"
        )
        try:
            session_marker = await self._send_system_message(
                route=child_route,
                bot=bot,
                text=session_marker_text,
                disable_notification=True,
                # obs-54: best-effort like the notices; unbounded retries held
                # the launch here for as long as Telegram stayed unreachable.
                max_attempts=_TASK_LAUNCH_SEND_MAX_ATTEMPTS,
            )
            session_marker_id = self._sent_message_id(session_marker)
            if session_marker_id is not None:
                if source_uuid is not None and child_session_id:
                    self._record_message_binding(
                        route=child_route,
                        message_id=session_marker_id,
                        jsonl_uuid=source_uuid,
                        session_id=child_session_id,
                        role="assistant",
                    )
        except Exception:
            logger.debug("Failed sending fork session marker route=%s", child_route, exc_info=True)
        child_link = (
            self._build_message_link(child_route, service_message_id)
            if service_message_id is not None
            else None
        )
        return {
            "child_route": child_route,
            "child_state": child_state,
            "child_session_id": child_session_id,
            "child_link": child_link,
            "child_service_message_id": service_message_id,
            "child_session_marker_message_id": session_marker_id,
            "source_link": source_link,
            "team_name": team_name,
            "agent_name": agent_name,
            "child_lineage": child_lineage,
        }

    def _build_fork_task_child_service_html(
        self,
        *,
        agent_id: str,
        description: str | None,
        prompt: str,
        source_link: str | None,
        max_turns: int | None = None,
        is_fork: bool = True,
        team_name: str | None = None,
        agent_name: str | None = None,
        prompt_file: str | None = None,
        prompt_file_content: str | None = None,
    ) -> str:
        lines = ["fork task launched by agent" if is_fork else "agent task launched by agent"]
        lines.append(
            html.escape(
                f"<fork_context><is_fork>{str(is_fork).lower()}</is_fork><agent_id>{agent_id}</agent_id></fork_context>"
            )
        )
        if source_link:
            lines.append(
                f'forked from <a href="{html.escape(source_link)}">source message</a>'
            )
        lines.append(f"agentId: {html.escape(agent_id)}")
        if description:
            lines.append(f"description: {html.escape(description)}")
        if team_name:
            lines.append(f"team_name: {html.escape(team_name)}")
        if agent_name:
            lines.append(f"agent_name: {html.escape(agent_name)}")
        if max_turns is not None:
            lines.append(f"max_turns: {max_turns}")
        if prompt_file:
            lines.append(f"prompt_file: {html.escape(prompt_file)}")
        if prompt:
            lines.append("prompt:")
            lines.append(html.escape(prompt))
        return "\n".join(lines)

    def _read_schedule_prompt_file(self, prompt_file: str) -> str:
        """Read a schedule prompt file (vault-relative, absolute or ~). Raises OSError."""
        path = Path(prompt_file)
        if prompt_file.startswith("~"):
            path = path.expanduser()
        elif not path.is_absolute():
            path = Path(self._config.vault_path) / path
        return path.read_text(encoding="utf-8").strip()

    def _compose_schedule_prompt(self, record: "_TopicScheduleRecord") -> str:
        """vault-wlh: inline prompt first, then the prompt file read at THIS fire.

        Raises ScheduledPromptFileError when the file cannot be read, so the fire
        fails visibly instead of sending an empty or stale prompt.
        """
        if not record.prompt_file:
            return record.prompt
        try:
            content = self._read_schedule_prompt_file(record.prompt_file)
        except OSError as exc:
            raise ScheduledPromptFileError(
                f"schedule prompt_file unreadable: {record.prompt_file}: {exc}"
            ) from exc
        file_block = "\n".join(
            [
                f'<schedule_prompt_file path="{html.escape(record.prompt_file)}">',
                content,
                "</schedule_prompt_file>",
            ]
        )
        if record.prompt:
            return f"{record.prompt}\n\n{file_block}"
        return file_block

    @staticmethod
    def _compose_prompt_file_context(
        *,
        prompt: str,
        prompt_file: str | None,
        prompt_file_content: str | None,
    ) -> str:
        if not prompt_file_content:
            return prompt
        file_block = "\n".join(
            [
                f'<prompt_file_context path="{html.escape(prompt_file or "")}">',
                html.escape(prompt_file_content),
                "</prompt_file_context>",
            ]
        )
        if prompt:
            return f"{file_block}\n\n{prompt}"
        return file_block

    def _build_fork_task_launch_text(
        self,
        *,
        task_id: str,
        output_file: str | None,
        topic_link: str | None,
        task_label: str,
        agent_name: str | None = None,
        team_name: str | None = None,
        lineage: tuple[str, ...] = (),
        session_id: str | None = None,
    ) -> str:
        lines = [f"{task_label} launched."]
        if team_name:
            lines.append(f"team_name: {team_name}")
        if agent_name:
            lines.append(f"agent_name: {agent_name}")
        lines.append(f"lineage: {' / '.join(lineage) if lineage else '<unavailable>'}")
        if session_id:
            lines.append(f"session_id: {session_id}")
        else:
            lines.append("session_id: pending until the child session starts")
        lines.append(f"task_id (deprecated/internal compatibility): {task_id}")
        lines.append(f"agentId: {task_id}")
        lines.append("task_id_scope: deprecated/internal")
        lines.append("Working in the background; completion will be posted here.")
        if output_file:
            lines.append(f"output_file (trusted internal record-derived): {output_file}")
        if topic_link:
            lines.extend(self._agent_link_lines("telegram_topic", "telegram_topic_for_notes", topic_link))
        return "\n".join(lines)

    def _build_super_task_lifecycle_html(
        self,
        *,
        record: _ForkTaskRecord,
        phase: str,
        elapsed_seconds: float | None = None,
        idle_seconds: float | None = None,
    ) -> str:
        heading = self._format_system_html(f"notification: agent task {phase}")
        body_lines = [f"agentId: {record.task_id}"]
        if record.description:
            body_lines.append(f"description: {record.description}")
        if elapsed_seconds is not None:
            body_lines.append(f"elapsed_s: {max(int(elapsed_seconds), 0)}")
        if idle_seconds is not None:
            body_lines.append(f"idle_for_s: {max(int(idle_seconds), 0)}")
        body_html = "\n".join(self._format_status_html(line) for line in body_lines)
        return "\n".join([heading, body_html]).strip()

    async def _send_super_task_lifecycle_notification(
        self,
        *,
        record: _ForkTaskRecord,
        parent_state: TelegramSessionState | None,
        phase: str,
        elapsed_seconds: float | None = None,
        idle_seconds: float | None = None,
    ) -> None:
        if phase in {"running", "idle"}:
            return
        if record.is_fork:
            return
        if parent_state is None or parent_state.last_bot is None:
            return
        html_text = self._build_super_task_lifecycle_html(
            record=record,
            phase=phase,
            elapsed_seconds=elapsed_seconds,
            idle_seconds=idle_seconds,
        )
        try:
            sent_messages = await self._send_html(
                route=record.parent_route,
                bot=parent_state.last_bot,
                html_text=html_text,
                disable_notification=True,
                reply_to_message_id=self._reply_anchor(record.launch_parent_message_id),
                priority=_PRIORITY_SYSTEM,
            )
            self._remember_system_message_ids(route=record.parent_route, sent_messages=sent_messages)
        except Exception:
            logger.debug(
                "Failed sending AgentTask lifecycle notification task_id=%s phase=%s",
                record.task_id,
                phase,
                exc_info=True,
            )

    async def _monitor_super_task_lifecycle(
        self,
        *,
        record: _ForkTaskRecord,
        child_state: TelegramSessionState,
        parent_state: TelegramSessionState | None,
    ) -> None:
        if record.is_fork:
            return
        if parent_state is None or parent_state.last_bot is None:
            return
        now = time.time()
        last_activity = child_state.session_manager.last_activity or now
        await self._send_super_task_lifecycle_notification(
            record=record,
            parent_state=parent_state,
            phase="running",
            elapsed_seconds=0.0,
        )
        idle_reported = False
        while True:
            await asyncio.sleep(self._super_task_monitor_tick_seconds)
            task = self._fork_task_tasks.get(record.task_id)
            if task is None or task.done():
                return
            now = time.time()
            current_activity = child_state.session_manager.last_activity or last_activity
            if current_activity > last_activity:
                last_activity = current_activity
                if idle_reported:
                    await self._send_super_task_lifecycle_notification(
                        record=record,
                        parent_state=parent_state,
                        phase="running",
                        elapsed_seconds=now - record.created_at,
                    )
                    idle_reported = False
                    continue
            if (
                not idle_reported
                and (now - last_activity) >= self._super_task_idle_seconds
            ):
                await self._send_super_task_lifecycle_notification(
                    record=record,
                    parent_state=parent_state,
                    phase="idle",
                    elapsed_seconds=now - record.created_at,
                    idle_seconds=now - last_activity,
                )
                idle_reported = True
                continue

    def _teammate_notice(
        self, source: TelegramRoute | None, target: TelegramRoute, team: str | None,
        sender: str | None, summary: str | None, content: str | None,
    ) -> tuple[str, str, str]:
        """Use the authenticated source route or its recorded inbox identity."""
        if source is not None:
            projection = self._route_inbox_target_keys_by_route.get(source)
            if not projection and source.chat_id:
                state = self._get_state(source, create=False)
                if state is not None:
                    projection = self._state_inbox_projection(state, allow_jsonl_lookup=False)
            if projection:
                team, sender = projection
        elif team and sender:
            source = self._route_inbox_targets.get((team, sender))
        if not team and (sender or "").startswith("external:"):
            team, sender = "external", sender.partition(":")[2]
        protected = (
            self._r38_mode(source) is not None or self._r38_mode(target) is not None
            or self._r38_route_is_local(source) or self._r38_route_is_local(target)
            or not team or not sender
        )
        return (
            team if team and _SAFE_TEAM_IDENTITY_RE.fullmatch(team.lower()) else (
                _notice_line(team, 160) if team and not _INBOX_PRIVATE.search(team) else "unknown team"
            ),
            sender if sender and _SAFE_AGENT_IDENTITY_RE.fullmatch(sender.lower()) else (
                _notice_line(sender, 160) if sender and not _INBOX_PRIVATE.search(sender) else "unknown agent"
            ),
            _notice_summary(summary, content, protected=protected),
        )

    def _build_idle_team_worker_prompt(
        self,
        *,
        team_name: str,
        agent_name: str,
        sender: str | None,
        summary: str | None,
        content: str | None,
    ) -> str:
        lines = [
            "(System: New teammate messages arrived while you were idle.)",
            f"Use ReadInbox with team_name={team_name}, agent={agent_name}, include_read=false, mark_read=true, limit=50.",
            "Process all unread teammate messages and continue team work.",
            "If needed, reply to teammates with SendInboxMessage.",
        ]
        sender_norm = (sender or "").strip()
        summary_norm = (summary or "").strip()
        content_norm = (content or "").strip()
        if sender_norm:
            lines.append(f"Latest sender: {sender_norm}.")
        if summary_norm:
            lines.append(f"Latest summary: {summary_norm}.")
        if content_norm:
            preview = content_norm if len(content_norm) <= 240 else f"{content_norm[:240]}..."
            lines.append(f"Latest content preview: {preview}")
        return "\n".join(lines)

    def _build_running_team_worker_prompt(
        self,
        *,
        team_name: str,
        agent_name: str,
        sender: str | None,
        summary: str | None,
        content: str | None,
    ) -> str:
        lines = [
            "(System notification: New teammate messages arrived while you were still running.)",
            f"At the next convenient opportunity, call ReadInbox with team_name={team_name}, agent={agent_name}, include_read=false, mark_read=true, limit=50.",
            "Process all unread teammate messages before you finish the current task if practical.",
            "If needed, reply to teammates with SendInboxMessage.",
        ]
        sender_norm = (sender or "").strip()
        summary_norm = (summary or "").strip()
        content_norm = (content or "").strip()
        if sender_norm:
            lines.append(f"Latest sender: {sender_norm}.")
        if summary_norm:
            lines.append(f"Latest summary: {summary_norm}.")
        if content_norm:
            preview = content_norm if len(content_norm) <= 240 else f"{content_norm[:240]}..."
            lines.append(f"Latest content preview: {preview}")
        return "\n".join(lines)

    def _queue_running_team_worker_notice(
        self,
        *,
        state: TelegramSessionState,
        team_name: str,
        agent_name: str,
        sender: str | None,
        summary: str | None,
        content: str | None,
        teammate: tuple[str, str, str] | None = None,
        wake_id: str | None = None,
    ) -> QueuedMessage:
        # A teammate message sent to a stopped agent is new input: it wakes the
        # agent once the stopped turn has ended (agents are idle, not dead).
        self._clear_stop_latch(state, "inbox_message")

        def _norm(value: str | None) -> str | None:
            return (value or "").strip() or None

        notice = QueuedMessage(
            teammate=teammate or self._teammate_notice(None, state.route, None, sender, summary, content),
            text=self._build_running_team_worker_prompt(
                team_name=team_name,
                agent_name=agent_name,
                sender=sender,
                summary=summary,
                content=content,
            ),
            # vault-b22t.5: the inbox poller's dedup key for this message.
            inbox_key=(team_name, agent_name, wake_id or self._inbox_wake_id(
                team_name, agent_name, _norm(sender), _norm(summary), _norm(content), None,
            )),
        )
        self._reserve_notice(state.route, notice)
        _event_tap.emit_route("inbox_delivered", self, state.route, state=state, team=team_name, agent_name=agent_name, sender=sender, mode="post_stop" if state.busy and state.hook_state.stop_requested_at is not None else "queued")
        if state.busy and state.hook_state.stop_requested_at is not None:
            # The stopped turn discards its leftover queue when it ends; keep
            # this later notice out of that discard.
            state.hook_state.post_stop_messages.append(notice)
            return notice
        state.hook_state.enqueue(notice)
        return notice

    @staticmethod
    def _team_inbox_path(team_name: str, agent_name: str) -> Path:
        return Path.home() / ".claude" / "teams" / team_name / "inboxes" / f"{agent_name}.json"

    async def _send_bounce_backs_for_dead_agent(
        self, route: TelegramRoute, *, skip_senders: set[tuple[str, str]] | None = None
    ) -> None:
        """Notify senders of a dead agent that their messages may not have been read.

        Scans the dead agent's inbox for unread messages, sends a bounce-back
        to each unique sender, and voids any must_reply obligations.
        """
        # Find team_name and agent_name for this route
        dead_team: str | None = None
        dead_agent: str | None = None
        for record in self._fork_tasks_by_id.values():
            if record.child_route == route:
                dead_team = (record.team_name or "").strip() or None
                dead_agent = (record.agent_name or "").strip() or None
                break
        if not dead_team or not dead_agent:
            # Also check route_inbox_targets (for trunk agents)
            for (team, agent), target_route in list(self._route_inbox_targets.items()):
                if target_route == route:
                    dead_team, dead_agent = team, agent
                    break
        if not dead_team or not dead_agent:
            logger.debug("Cannot send bounce-backs — no team/agent mapping for route=%s", route)
            return

        inbox_path = self._team_inbox_path(dead_team, dead_agent)
        if not inbox_path.exists():
            return

        try:
            entries = json.loads(inbox_path.read_text(encoding="utf-8"))
        except Exception:
            logger.debug("Failed reading dead agent inbox for bounce-back: %s", inbox_path, exc_info=True)
            return

        if not isinstance(entries, list):
            return

        # Collect unique senders with unread messages
        senders_to_notify: set[str] = set()
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            if entry.get("read", False):
                continue
            sender = str(entry.get("from") or "").strip()
            if sender and sender != "system":
                senders_to_notify.add(sender)
            # Void must_reply obligations
            if entry.get("must_reply") and not entry.get("replied"):
                entry["replied"] = True

        # Write back the voided must_reply flags
        try:
            inbox_path.write_text(json.dumps(entries, ensure_ascii=True), encoding="utf-8")
        except Exception:
            logger.debug("Failed writing voided must_reply flags: %s", inbox_path, exc_info=True)

        # Delete reply_wake schedules for this route
        reply_wake_id = f"reply-wake-{route.chat_id}-{route.thread_id or 'general'}"
        existing = self._topic_schedules_by_id.get(reply_wake_id)
        if existing is not None:
            self._delete_topic_schedule(reply_wake_id)

        # Send bounce-back to each unique sender (obs-123: a launcher already
        # told that this task failed with its lost topic gets no second notice)
        for sender_name in senders_to_notify:
            if (dead_team, sender_name) in (skip_senders or set()):
                continue
            sender_inbox = self._team_inbox_path(dead_team, sender_name)
            sender_inbox.parent.mkdir(parents=True, exist_ok=True)
            bounce_msg = {
                "from": "system",
                "text": (
                    f"Agent {dead_agent} is no longer available — topic was deleted. "
                    f"Your message may not have been read."
                ),
                "summary": "agent dead — message undeliverable",
                "timestamp": datetime.now(timezone.utc).isoformat(),
                "read": False,
                "must_reply": False,
                "replied": False,
            }
            try:
                sender_entries: list = []
                if sender_inbox.exists():
                    sender_entries = json.loads(sender_inbox.read_text(encoding="utf-8"))
                    if not isinstance(sender_entries, list):
                        sender_entries = []
                sender_entries.append(bounce_msg)
                sender_inbox.write_text(json.dumps(sender_entries, ensure_ascii=True), encoding="utf-8")
                logger.info(
                    "Sent bounce-back to %s: agent %s is dead (topic deleted)",
                    sender_name,
                    dead_agent,
                )
            except Exception:
                logger.debug(
                    "Failed sending bounce-back to %s for dead agent %s",
                    sender_name,
                    dead_agent,
                    exc_info=True,
                )

    def _cached_unread_team_inbox(
        self,
        *,
        team_name: str,
        agent_name: str,
    ) -> list[dict[str, Any]] | None:
        """``_unread_team_inbox``, reused while the inbox file is unchanged.

        obs-54: the wake poller asks for every team worker and route inbox
        (~19k on 2026-10-25) every 3 s, and reading and parsing each file
        blocked the event loop. The answer is a function of the file bytes and
        the wake floor, so it is reused while the file's identity (device,
        inode, size, mtime, ctime) is unchanged. Any write, and any utime that
        restores an old mtime, sets ctime to the current time, which userspace
        cannot set back. The answer is stored only for a file whose last
        change (the later of mtime and ctime) is more than
        ``_INBOX_CACHE_SETTLE_SECONDS`` old when it is read, so a later write
        gets a later timestamp even on a coarse filesystem clock.
        """
        inbox_path = self._team_inbox_path(team_name, agent_name)
        try:
            st = inbox_path.stat()
        except OSError:
            self._inbox_pending_cache.pop(inbox_path, None)
            return None
        identity = (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns)
        floor = self._inbox_wake_floor
        cached = self._inbox_pending_cache.get(inbox_path)
        if cached is not None and cached[0] == identity and cached[1] == floor:
            return cached[2]
        settled = time.time() - max(st.st_mtime, st.st_ctime) > _INBOX_CACHE_SETTLE_SECONDS
        result = self._unread_team_inbox(team_name=team_name, agent_name=agent_name)
        try:
            after = inbox_path.stat()
        except OSError:
            after = None
        if settled and after is not None and (
            after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns, after.st_ctime_ns,
        ) == identity:
            self._inbox_pending_cache[inbox_path] = (identity, floor, result)
        else:
            self._inbox_pending_cache.pop(inbox_path, None)
        return result

    def _unread_team_inbox(
        self,
        *,
        team_name: str,
        agent_name: str,
    ) -> list[dict[str, Any]] | None:
        inbox_path = self._team_inbox_path(team_name, agent_name)
        if not inbox_path.exists():
            return None
        try:
            loaded = json.loads(inbox_path.read_text(encoding="utf-8"))
        except Exception:
            logger.debug("Failed reading team inbox for wake poll: %s", inbox_path, exc_info=True)
            return None
        if not isinstance(loaded, list):
            return None
        return self._unseen_letters(team_name, agent_name, loaded)

    def _unseen_letters(self, team: str, agent: str, entries, *, suffix: bool = False) -> list[dict[str, Any]]:
        pending = []
        for item in entries:
            if (not isinstance(item, dict) or item.get("read")
                    or item.get("must_reply") and item.get("replied")):
                continue
            stamp = item.get("timestamp")
            ts = self._try_parse_rfc3339_timestamp(stamp)
            if ts is None or ts < self._inbox_wake_floor:
                continue
            sender = str(item.get("from") or "").strip() or None
            summary = str(item.get("summary") or "").strip() or None
            content = str(item.get("text") or item.get("content") or "").strip() or None
            wake_id = self._inbox_wake_id(team, agent, sender, summary, content, stamp)
            if wake_id in self._restored_inbox_wakes or (team, agent, wake_id) in self._notified_inbox_keys:
                if suffix:
                    break
                continue
            pending.append((ts, dict(
                team_name=team, recipient=agent, sender=sender, summary=summary, content=content,
                sender_team=item.get("from_team"), _sender_agent=item.get("from_agent"),
                _inbox_timestamp=stamp,
            )))
        if suffix:
            pending.reverse()
        return [payload for _, payload in sorted(pending, key=lambda pair: pair[0])]

    async def _poll_route_letters(self, team: str, agent: str, route: TelegramRoute) -> None:
        claim = self._inbox_claims.get((team, agent))
        if claim is not None and claim.locked():
            return  # the owner will claim the suffix or leave it for a later sweep
        pending = self._cached_unread_team_inbox(team_name=team, agent_name=agent)
        if not pending:
            return
        # The cached list belongs to this file version. Once claimed, future
        # unchanged sweeps visit only the stat cache, even on a large inbox.
        batch = pending[:50]
        for payload in batch:
            payload["_batch"] = len(batch) > 1
            result = await self._handle_inbox_message_notification(sender_route=route, payload=payload)
            if not result or not result.get("delivered"):
                # Retry from this letter on the next sweep. A failed wake
                # cannot consume later messages in the cached file.
                break
            if pending and pending[0] is payload:
                del pending[0]

    async def _poll_team_worker_inbox_wakes(self) -> None:
        await core_rollout.deliver(self._config.telegram_state_db_path, self._recipient_delivery_status,
                                   self._make_inbox_message_notifier(TelegramRoute(chat_id=0, thread_id=None)))
        handled_keys: set[tuple[str, str]] = set()
        task_ids = list(dict.fromkeys(self._team_worker_records.values()))
        for index, task_id in enumerate(task_ids):
            if index and index % _LOOP_YIELD_EVERY == 0:
                # obs-54: ~19k inboxes per sweep; let other topics run between batches.
                await asyncio.sleep(0)
            record = self._fork_tasks_by_id.get(task_id)
            if record is None:
                self._remove_team_worker_mappings_for_task(task_id)
                continue
            # Don't skip based on status — always try to deliver.
            # If the agent is truly dead, _handle_inbox_message_notification
            # will catch the error and send bounce-backs.
            team_name = (record.team_name or "").strip()
            agent_name = (record.agent_name or "").strip()
            if not team_name or not agent_name:
                continue
            handled_keys.add((team_name, agent_name))
            await self._poll_route_letters(team_name, agent_name, record.child_route)
        for index, (key, route) in enumerate(list(self._route_inbox_targets.items())):
            if index and index % _LOOP_YIELD_EVERY == 0:
                await asyncio.sleep(0)
            if key in handled_keys:
                continue
            state = self._get_state(route, create=False)
            if state is None:
                self._remove_route_inbox_target(route)
                continue
            await self._poll_route_letters(key[0], key[1], route)

    async def _start_idle_team_worker_wake(
        self,
        *,
        record: _ForkTaskRecord,
        sender: str | None,
        summary: str | None,
        content: str | None,
        reply_route: TelegramRoute | None = None,
        teammate: tuple[str, str, str] | None = None,
    ) -> None:
        team_name = (record.team_name or "").strip()
        agent_name = (record.agent_name or "").strip()
        if not team_name or not agent_name:
            raise RuntimeError(
                f"Cannot wake team worker: missing team_name={team_name!r} or agent_name={agent_name!r}"
            )
        child_state = self._get_state(record.child_route, create=False)
        if child_state is None:
            raise RuntimeError(
                f"Cannot wake team worker {agent_name}: child_state is None for route={record.child_route}"
            )
        bot = self._bot_for_state(child_state)
        if bot is None:
            raise RuntimeError(
                f"Cannot wake team worker {agent_name}: no bot available for route={record.child_route}"
            )
        child_state.last_bot = bot
        _event_tap.emit_route("inbox_delivered", self, record.child_route, state=child_state, team=team_name, agent_name=agent_name, sender=sender, mode="wake")

        sender_norm = (sender or "").strip() or None
        summary_norm = (summary or "").strip() or None
        content_norm = (content or "").strip() or None
        teammate = teammate or self._teammate_notice(
            None, record.child_route, None, sender_norm, summary_norm, content_norm,
        )
        wake_messages = await self._send_teammate_notices(record.child_route, bot, (teammate,))
        wake_message_id = self._sent_message_id(wake_messages[0]) if wake_messages else None
        wake_prompt = self._build_idle_team_worker_prompt(
            team_name=team_name,
            agent_name=agent_name,
            sender=sender_norm,
            summary=summary_norm,
            content=content_norm,
        )

        current_child_session_id = (child_state.session_id or "").strip() or record.child_session_id
        if current_child_session_id:
            record.child_session_id = current_child_session_id
        # vault-u3b.35: a child restored mid-run after a maintenance restart or
        # crash still owes its launching parent a completion callback. Keep the
        # original parent for this one run so the parent hears back; the flag
        # is cleared here, and the finish path persists the callback id, so it
        # is delivered at most once.
        owed_callback = record.callback_owed and self._owed_callback_deliverable(record)
        record.callback_owed = False
        reply_state = (
            self._get_state(reply_route, create=False)
            if reply_route is not None and reply_route != record.child_route
            else None
        )
        if reply_state is not None and reply_state.hook_state.stop_requested_at is not None:
            reply_state = None
        if owed_callback:
            record.answering_recheck = False
            logger.warning(
                "[restore] delivering owed parent callback on wake task_id=%s parent=%s",
                record.task_id,
                record.parent_route,
            )
        elif reply_state is not None:
            # A lineage parent that messaged this idle worker (a re-check, a
            # second round) ends its turn to wait, so this run's completion goes
            # back to it as a fresh launch's would. Without this the parent was
            # never woken (2026-12-10 breakage).
            record.parent_route = reply_state.route
            reply_session_id = (reply_state.session_id or "").strip() or None
            record.parent_session_id_at_launch = reply_session_id or record.parent_session_id_at_launch
            record.parent_source_uuid = (
                self._session_heads.get(reply_session_id or "") or record.parent_source_uuid
            )
            # The parent asked and is waiting: a launch-time opt-out (ops-1014)
            # does not silence the answer to its own re-check.
            record.notify_parent_on_completion = True
            record.answering_recheck = True
            logger.info(
                "[team_wake] completion will call back the waking parent task_id=%s parent=%s",
                record.task_id,
                record.parent_route,
            )
        else:
            record.answering_recheck = False
            record.parent_route = record.child_route
            record.parent_session_id_at_launch = (
                current_child_session_id
                or record.parent_session_id_at_launch
            )
            record.parent_source_uuid = (
                self._session_heads.get(current_child_session_id or "")
                or record.parent_source_uuid
            )
        record.prompt = wake_prompt
        record.prompt_file = None
        record.prompt_file_content = None
        record.status = "launched"
        record.error = None
        record.terminal_request = None
        record.completed_at = None
        record.result_text = None
        record.parent_callback_message_id = None
        record.child_completion_message_id = None
        record.tool_use_id = None
        record.launch_tool_name = "AgentTask"
        if reply_state is not None and not owed_callback:
            # The wake notice is in the child's topic; the parent's marker has
            # no message of its own to reply to, so it gets a synthetic generation.
            record.launch_parent_message_id = self._run_generation(None)
        elif not owed_callback:
            # An owed callback replies to the parent's original launch message.
            record.launch_parent_message_id = self._run_generation(wake_message_id)
        record.launch_child_message_id = wake_message_id
        record.idle_ready = False
        record.wake_requested = False
        record.wake_source_sender = None
        record.wake_teammate = None
        record.wake_source_summary = None
        record.wake_source_content = None
        record.wake_source_route = None
        record.emit_parent_callback = owed_callback or reply_state is not None
        record.parent_callback_discarded = False
        self._register_team_worker_record(record)
        await self._schedule_fork_task(
            task_id=record.task_id,
            parent_state=child_state,
            wake_reserved=True,
        )

    async def _start_idle_route_inbox_wake(
        self,
        *,
        state: TelegramSessionState,
        team_name: str,
        agent_name: str,
        sender: str | None,
        summary: str | None,
        content: str | None,
        teammate: tuple[str, str, str] | None = None,
    ) -> None:
        bot = self._bot_for_state(state)
        if bot is None:
            return

        sender_norm = (sender or "").strip() or None
        summary_norm = (summary or "").strip() or None
        content_norm = (content or "").strip() or None
        teammate = teammate or self._teammate_notice(
            None, state.route, None, sender_norm, summary_norm, content_norm,
        )
        wake_messages = await self._send_teammate_notices(state.route, bot, (teammate,))
        wake_message_id = self._sent_message_id(wake_messages[0]) if wake_messages else None
        wake_prompt = self._build_idle_team_worker_prompt(
            team_name=team_name,
            agent_name=agent_name,
            sender=sender_norm,
            summary=summary_norm,
            content=content_norm,
        )
        self._clear_stop_latch(state, "inbox_wake")
        _event_tap.emit_route("inbox_delivered", self, state.route, state=state, team=team_name, agent_name=agent_name, sender=sender_norm, mode="wake")
        await self._run_and_send(
            state=state,
            user_text=wake_prompt,
            bot=bot,
            trigger_message=QueuedMessage(
                text=wake_prompt,
                telegram_message_id=wake_message_id,
            ),
        )

    def _on_detached_wake_done(self, task: asyncio.Task) -> None:
        self._detached_wake_tasks.discard(task)
        if task.cancelled():
            return
        exc = task.exception()
        if exc is not None:
            logger.warning("Detached route inbox wake failed", exc_info=exc)

    def _spawn_detached_route_inbox_wake(
        self,
        *,
        state: TelegramSessionState,
        team_name: str,
        agent_name: str,
        sender: str | None,
        summary: str | None,
        content: str | None,
        teammate: tuple[str, str, str] | None = None,
    ) -> asyncio.Task:
        """Run a route-target inbox wake detached from the caller's turn.

        The wake drives the *recipient's* entire turn through ``_run_and_send``.
        Awaiting it inline blocks the caller — and on the ``SendInboxMessage``
        path the caller is the sender's MCP tool call, so the sender could not
        end its turn until the recipient finished.  The worker-record path
        already detaches (``_schedule_fork_task``); this mirrors it.

        Reserve an idle route before yielding. Only messages already
        present may precede the wake. New arrivals stay on the live queue
        for continuation after the wake prompt.
        """
        lock = self._get_route_lock(state.route)
        reserved = not (lock.locked() or state.busy or state.hook_state.pause_queue_delivery)
        if reserved:
            state.busy = True
            state.pending_messages.extend(_drain_queue(state.hook_state.message_queue))

        started = False

        async def _runner() -> None:
            nonlocal started
            started = True
            claimed = reserved
            try:
                async with lock:
                    if (state.busy and not reserved) or state.hook_state.pause_queue_delivery:
                        self._queue_running_team_worker_notice(
                            state=state,
                            team_name=team_name,
                            agent_name=agent_name,
                            sender=sender,
                            summary=summary,
                            content=content,
                            teammate=teammate,
                        )
                        return
                    claimed = state.busy = True
                    await self._start_idle_route_inbox_wake(
                        state=state,
                        team_name=team_name,
                        agent_name=agent_name,
                        sender=sender,
                        summary=summary,
                        content=content,
                        teammate=teammate,
                    )
            finally:
                if claimed:
                    state.busy = False

        def done(task: asyncio.Task) -> None:
            if reserved and not started:
                state.busy = False
            self._on_detached_wake_done(task)

        task = asyncio.create_task(_runner())
        self._detached_wake_tasks.add(task)
        task.add_done_callback(done)
        return task

    async def _maybe_wake_route_inbox_target(
        self,
        *,
        state: TelegramSessionState,
        team_name: str,
        agent_name: str,
        sender: str | None,
        summary: str | None,
        content: str | None,
        teammate: tuple[str, str, str] | None = None,
    ) -> bool:
        if state.busy or state.hook_state.pause_queue_delivery:
            return False
        lock = self._get_route_lock(state.route)
        if lock.locked():
            return False
        self._spawn_detached_route_inbox_wake(
            state=state,
            team_name=team_name,
            agent_name=agent_name,
            sender=sender,
            summary=summary,
            content=content,
            teammate=teammate,
        )
        return True

    def _lineage_parent_wake_route(
        self,
        *,
        team_name: str,
        recipient: str,
        sender: str | None,
        sender_team: str | None,
        sender_route: TelegramRoute | None,
    ) -> TelegramRoute | None:
        """The route of the recipient's lineage parent when that parent sent the message.

        Only the parent qualifies, so a peer's or a child's message never makes
        the recipient's completion wake them (no ping-pong). ``sender_route`` is
        the calling route of a direct send; a label naming the parent from
        another route does not count.
        """
        sender_name = (sender or "").strip()
        if not sender_name or sender_name == recipient:
            return None
        if sender_team and sender_team != team_name:
            return None
        try:
            meta = self._load_team_projection_metadata(team_name).get(recipient) or {}
        except Exception:
            logger.debug("lineage parent lookup failed team=%s agent=%s", team_name, recipient, exc_info=True)
            return None
        if str(meta.get("parent_agent_name") or "").strip() != sender_name:
            return None
        resolved: TelegramRoute | None = None
        parent_record = self._resolve_team_worker_record(team_name=team_name, agent_name=sender_name)
        if parent_record is not None:
            resolved = parent_record.child_route
        else:
            parent_state = self._resolve_route_inbox_target(team_name=team_name, agent_name=sender_name)
            if parent_state is not None:
                resolved = parent_state.route
        if sender_route is not None and resolved != sender_route:
            # Only the parent's own route counts; an unresolvable parent gets no callback.
            return None
        return resolved

    def _disarm_spark_morning(self, error: Exception) -> None:
        from obs_agent.spark_night import disarm

        logger.error("Spark PI morning receipt failed: %s", type(error).__name__)
        try:
            disarm(enable=self._spark_morning.enable)
        except OSError as exc:
            logger.critical("Spark PI morning disarm failed: %s", type(exc).__name__)

    async def _receive_spark_morning(self, sender_route: TelegramRoute,
                                     content: str, summary: str | None) -> dict[str, Any] | None:
        sender = self._get_state(sender_route, create=False)
        try:
            return await self._spark_morning.submit(
                content, summary,
                source_attested=(sender is not None and self._r38_route_is_local(sender_route)
                                 and self._spark_night_role(sender) == "pi"),
                wake=self._wake_spark_morning_root,
            )
        except Exception as exc:
            self._disarm_spark_morning(exc)
            return {"success": False, "outcome": "pi_handoff_ambiguous", "recovery_allowed": False}

    async def _publish_once(self, route, bot, chunks, mention, tag, day, ack, mark_attempt):
        """One ordered publication. Never retry or fail over an uncertain send."""
        from obs_agent.spark_morning import NoPublication, PublicationRateLimited, PublicationUncertain

        async with self._outbox.confirmation(route):
            ids = []
            for i, chunk in enumerate(chunks):
                stage = "send_slot"
                logger.info("Spark PI morning chunk attempt: day=%s slot=%d total=%d", day, i + 1, len(chunks))
                try:
                    await self._wait_for_chat_send_slot(route.chat_id, sender=bot)
                    mark_attempt()
                    stage = "send"
                    # Never use the ordinary retrying/alternate-bot transport here.
                    sent = await bot.send_message(
                        chat_id=route.chat_id, message_thread_id=route.thread_id,
                        text=chunk, parse_mode=None, disable_web_page_preview=True,
                        entities=mention if tag and i == 0 else None,
                        disable_notification=not tag or i > 0,
                    )
                    stage = "route_readback"
                    if sent.chat_id != route.chat_id or sent.message_thread_id != route.thread_id:
                        raise RuntimeError("Telegram publication did not confirm the intended route")
                    stage = "ack"
                    ack(i, sent.message_id)
                    ids.append(sent.message_id)
                    stage = "text_readback"
                    if sent.text != chunk:
                        raise PublicationUncertain("Telegram did not confirm the original text")
                    stage = "send_pacing"
                    self._note_chat_send_success(route.chat_id)
                except (Exception, asyncio.CancelledError) as exc:
                    # Neither Telegram exceptions nor the text readback are safe to log.
                    logger.warning("Spark PI morning chunk failed: day=%s slot=%d stage=%s class=%s",
                                   day, i + 1, stage, type(exc).__name__)
                    if stage == "send":
                        if isinstance(exc, (BadRequest, Forbidden)):
                            if i == 0:
                                raise NoPublication from None
                        elif isinstance(exc, RetryAfter):
                            self._outbox.flood(self._outbox.sender_id(bot), exc.retry_after)
                            if i == 0:
                                raise PublicationRateLimited from None
                            raise PublicationUncertain from None
                        elif isinstance(exc, NetworkError):
                            raise PublicationUncertain from None
                    raise
                logger.info("Spark PI morning chunk confirmed: day=%s slot=%d message_id=%d",
                            day, i + 1, sent.message_id)
            return ids

    async def _wake_spark_morning_root(self, route_key, private_path, day, text, tag, plan, ack) -> None:
        """The Check-ins route handles this inbox item itself, without a model retyping it."""
        from obs_agent.spark_morning import CHECK_INS, NoPublication, PublicationUncertain
        from obs_agent.spark_night import PI_TEAM
        from obs_agent.tools import append_inbox_entry_once, inbox_has_delivery

        route = TelegramRoute(*route_key)
        attempted = False
        stage = "root_check"
        deadline = asyncio.timeout(120)
        try:
            async with deadline:
                async with self._get_route_lock(route):
                    state = self._get_state(route, create=False)
                    if (state is None or self._spark_night_role(state) != "check-ins-root"
                            or not self._r38_route_is_local(route) or len(state.agent_lineage) != 1
                            or self._state_inbox_projection(state, allow_jsonl_lookup=False) != (CHECK_INS, CHECK_INS)
                            or state.busy or state.hook_state.pause_queue_delivery):
                        raise NoPublication
                    bot = self._bot_for_state(state)
                    if bot is None:
                        raise NoPublication
                    if not text.strip():
                        raise NoPublication
                    message = "Daniel\n\n" + text if tag else text
                    chunks = []
                    # Cut without removing or adding characters. Where possible
                    # keep whitespace away from new edges that Telegram may trim.
                    while len(wire := message.encode("utf-16-le")) > 8000:
                        limit = len(wire[:8000].decode("utf-16-le", errors="ignore"))
                        end = next((i for i in range(limit, max(0, limit - 128), -1)
                                    if not message[i - 1].isspace() and not message[i].isspace()), limit)
                        chunks.append(message[:end])
                        message = message[end:]
                    chunks.append(message)
                    mention = [MessageEntity(type=MessageEntity.TEXT_MENTION, offset=0, length=6,
                                             user=User(id=227177188, first_name="Daniel", is_bot=False))]
                    plan(len(chunks))
                    def mark_attempt():
                        nonlocal attempted, stage
                        attempted, stage = True, "send"
                    ids = await self._publish_once(route, bot, chunks, mention, tag, day, ack, mark_attempt)
                    # No body in the ordinary inbox, notifier, or event tap. The
                    # local root may read its R38-protected copy to answer replies.
                    stage = "root_notice"
                    delivery_id = f"pi-morning-posted:{private_path.name}"
                    await append_inbox_entry_once(CHECK_INS, CHECK_INS, {
                        "from": "PI morning relay",
                        "from_team": PI_TEAM,
                        "summary": f"morning-update already delivered {day}",
                        "text": (f"morning-update already delivered {day}; Telegram message IDs: {ids}. "
                                 "Do not repost. For replies only, the original text is the second value "
                                 f"in the local-only file {private_path}."),
                        "timestamp": datetime.now(timezone.utc).isoformat(),
                        "read": False,
                    }, delivery_id=delivery_id)
                    if not await inbox_has_delivery(CHECK_INS, CHECK_INS, delivery_id):
                        raise RuntimeError("Check-ins root did not receive its non-posting record")
        except TimeoutError:
            if not attempted:
                raise NoPublication from None
            if deadline.expired() and stage in {"send_slot", "send"}:
                raise PublicationUncertain from None
            raise

    async def _receive_spark_morning_fallback(self, sender_route: TelegramRoute, content: str) -> dict[str, Any]:
        from obs_agent.spark_morning import CHECK_INS
        from obs_agent.spark_morning_fallback import REQUEST, _bot_send, deliver, posted_receipt
        from obs_agent.spark_night import CHECK_INS_ROOT_ROUTE, PI_TEAM
        from obs_agent.tools import append_inbox_entry_once, inbox_has_delivery

        try:
            request = REQUEST.fullmatch(content)
            route = TelegramRoute(*CHECK_INS_ROOT_ROUTE)
            if request is None or sender_route != route:
                return {"status": "ineligible"}
            # The exact local Check-ins root owns the history decision. An
            # attested PI producer still cannot use the command on its behalf.
            state = self._get_state(route, create=False)
            if (state is None or self._spark_night_role(state) != "check-ins-root"
                    or not self._r38_route_is_local(route) or len(state.agent_lineage) != 1
                    or self._state_inbox_projection(state, allow_jsonl_lookup=False) != (CHECK_INS, CHECK_INS)
                    or state.hook_state.pause_queue_delivery):
                return {"status": "unavailable"}
            day, key, topic_status = request.groups()
            inbox = self._spark_morning
            if topic_status == "receipt":
                record = await asyncio.to_thread(posted_receipt, day, key, state_dir=inbox.enable.parent)
            else:
                send = None
                if topic_status != "present":
                    bot = self._bot_for_state(state)
                    if bot is None:
                        return {"status": "unavailable"}
                    send = _bot_send(bot.token)
                record = await asyncio.to_thread(
                    deliver, day, key, topic_status=topic_status, send=send,
                    state_dir=inbox.enable.parent, spool=inbox.private_inbox,
                )
        except Exception as exc:
            logger.warning("Spark PI fallback unavailable: %s", type(exc).__name__)
            return {"status": "unavailable"}
        if record["status"] == "posted":
            record["check_ins_notice"] = False
            try:
                ids = record["telegram_message_ids"]
                delivery_id = f"pi-retained-fallback-posted:{day}"
                await append_inbox_entry_once(CHECK_INS, CHECK_INS, {
                    "from": "PI morning relay",
                    "from_team": PI_TEAM,
                    "summary": f"morning-update already delivered {day}",
                    "text": (f"morning-update already delivered {day} by direct fallback; "
                             f"Telegram message IDs: {ids}; posted UTC: {record['telegram_posted_utc']}. "
                             "Do not repost. For replies only, verify the pinned original locally."),
                    "timestamp": datetime.now(timezone.utc).isoformat(),
                    "read": False,
                }, delivery_id=delivery_id)
                record["check_ins_notice"] = await inbox_has_delivery(CHECK_INS, CHECK_INS, delivery_id)
            except Exception as exc:
                logger.warning("Spark PI fallback notice unavailable: %s", type(exc).__name__)
        return record

    async def _handle_inbox_message_notification(
        self,
        *,
        sender_route: TelegramRoute,
        payload: dict[str, Any],
    ) -> dict[str, Any] | None:
        if payload.get("_pi_fallback_probe"):
            return await self._receive_spark_morning_fallback(sender_route, payload["content"])
        if payload.get("_pi_morning_probe"):
            return await self._receive_spark_morning(sender_route, payload["content"], payload.get("summary"))
        team_name = str(payload.get("team_name") or "").strip()
        recipient = str(payload.get("recipient") or "").strip()
        if not team_name or not recipient:
            return {"delivered": False, "reason": "recipient has no current route binding"}

        lock = self._inbox_claims.setdefault((team_name, recipient), asyncio.Lock())
        async with lock:
            return await self._claim_inbox_letter(team_name, recipient, sender_route, payload)

    async def _claim_inbox_letter(self, team_name, recipient, sender_route, payload):
        sender = str(payload.get("sender") or "").strip() or None
        summary = str(payload.get("summary") or "").strip() or None
        content = str(payload.get("content") or "").strip() or None
        stamp = payload.get("_inbox_timestamp")
        wake_id = self._inbox_wake_id(team_name, recipient, sender, summary, content, stamp) if stamp else None
        direct_notified_key = (team_name, recipient, wake_id) if wake_id else None
        if wake_id and (wake_id in self._restored_inbox_wakes or direct_notified_key in self._notified_inbox_keys):
            return {"delivered": True}

        if payload.get("_direct_send") and payload.get("_prior_unread"):
            previous_entries = payload["_prior_unread"]
            next(previous_entries, None)  # skip the current append
            earlier = self._unseen_letters(team_name, recipient, previous_entries, suffix=True)
            if earlier:
                payload["_batch"] = True
                for index, previous in enumerate(earlier):
                    if index and index % 50 == 0:
                        await asyncio.sleep(0)
                    previous["_batch"] = True
                    result = await self._claim_inbox_letter(team_name, recipient, sender_route, previous)
                    if not result or not result.get("delivered"):
                        return result

        def _mark_direct_send_notified() -> None:
            if direct_notified_key is not None:
                self._notified_inbox_keys.add(direct_notified_key)
            if wake_id is not None:
                when = self._try_parse_rfc3339_timestamp(stamp)
                if when is not None:
                    self._recent_inbox_wakes[wake_id] = when
                    self._refresh_crash_snapshot("inbox_wake")

        # vault-5lko: name the sender's team when it differs from the
        # recipient's, so the recipient can reply. Display only; dedup above
        # uses the raw sender.
        sender_team = str(payload.get("sender_team") or "").strip() or None
        raw_sender = sender
        actual_sender = str(payload.get("_sender_agent") or "").strip() or raw_sender
        if payload.get("_direct_send"):
            origin = self._route_inbox_target_keys_by_route.get(sender_route)
            if origin:
                actual_sender = origin[1]

        def _display(target: TelegramRoute) -> tuple[str, str, str]:
            return self._teammate_notice(
                sender_route if payload.get("_direct_send") else None, target, sender_team,
                str(payload.get("_sender_agent") or "").strip() or raw_sender, summary, content,
            )

        if sender and sender_team and sender_team != team_name:
            sender = f"{sender} (team {sender_team})"

        # Handle reply_wake_clear signal: all must_reply messages replied
        if payload.get("_reply_wake_clear"):
            # Find and delete the reply_wake schedule for the recipient's route
            recipient_state = self._resolve_route_inbox_target(
                team_name=team_name,
                agent_name=recipient,
            )
            if recipient_state is not None:
                wake_id = reply_wake_schedule_id(recipient_state.route)
                if wake_id in self._topic_schedules_by_id:
                    self._delete_topic_schedule(wake_id)
                    logger.info(
                        "Deleted reply_wake schedule %s: all must_reply messages replied",
                        wake_id,
                    )
            return {"delivered": True}

        # Create reply_wake schedule if this is a must_reply message
        if payload.get("_must_reply"):
            recipient_state = self._resolve_route_inbox_target(
                team_name=team_name,
                agent_name=recipient,
            )
            if recipient_state is not None:
                wake_record = create_reply_wake_schedule(recipient_state.route)
                existing = self._topic_schedules_by_id.get(wake_record.schedule_id)
                if existing is not None:
                    # Upsert: reset run_count for the new message — fresh attempts.
                    existing.enabled = True
                    existing.run_count = 0
                    existing.next_run_at = time.time() + (existing.interval_seconds or 1)
                    self._register_topic_schedule(existing)
                    logger.info(
                        "Upserted reply_wake schedule %s: run_count reset to 0",
                        wake_record.schedule_id,
                    )
                else:
                    wake_record.next_run_at = time.time() + (wake_record.interval_seconds or 1)
                    self._register_topic_schedule(wake_record)
                    logger.info(
                        "Created reply_wake schedule %s for route=%s",
                        wake_record.schedule_id,
                        recipient_state.route,
                    )

        record = self._resolve_team_worker_record(
            team_name=team_name,
            agent_name=recipient,
        )
        if record is None:
            state = self._resolve_route_inbox_target(
                team_name=team_name,
                agent_name=recipient,
            )
            if state is None:
                return {"delivered": False, "reason": "recipient has no current route binding"}
            try:
                queued = payload.get("_batch") or self._has_wake_worthy_queue(state)
                woken = not queued and await self._maybe_wake_route_inbox_target(
                    state=state,
                    team_name=team_name,
                    agent_name=recipient,
                    sender=sender,
                    summary=summary,
                    content=content,
                    teammate=_display(state.route),
                )
                if not woken:
                    self._queue_running_team_worker_notice(
                        wake_id=wake_id,
                        state=state,
                        team_name=team_name,
                        agent_name=recipient,
                        sender=sender,
                        summary=summary,
                        content=content,
                        teammate=_display(state.route),
                    )
                _mark_direct_send_notified()
                return {"delivered": True}
            except Exception as exc:
                logger.warning(
                    "Failed waking lineage route from inbox notification route=%s team=%s agent=%s sender_route=%s",
                    state.route,
                    team_name,
                    recipient,
                    sender_route,
                    exc_info=True,
                )
                return {
                    "delivered": False,
                    "reason": self._notification_failure_reason(exc),
                }
        # If the agent task is actively running, queue the wake for when the
        # turn completes — we can't start two fork tasks simultaneously.
        running = self._fork_task_tasks.get(record.task_id)
        if running is not None and not running.done():
            child_state = self._get_state(record.child_route, create=False)
            if child_state is not None:
                notice = self._queue_running_team_worker_notice(
                    wake_id=wake_id,
                    state=child_state,
                    team_name=team_name,
                    agent_name=recipient,
                    sender=sender,
                    summary=summary,
                    content=content,
                    teammate=_display(record.child_route),
                )
                parent_reply_route = self._lineage_parent_wake_route(
                    team_name=team_name,
                    recipient=recipient,
                    sender=actual_sender,
                    sender_team=sender_team,
                    sender_route=sender_route if payload.get("_direct_send") else None,
                )
                if parent_reply_route is not None:
                    # obs-121: the turn that takes the notice owes the parent.
                    # If that turn is this run and the run already calls this
                    # parent back, _fire_owed_route_callbacks leaves it to the
                    # finish callback; if the notice stays queued past this run,
                    # the later turn that takes it calls back (2026-12-12 07:41Z).
                    self._owe_parent_callback(child_state, notice, record, parent_reply_route)
            else:
                record.wake_requested = True
                record.wake_source_id = wake_id
                record.wake_source_sender = sender
                record.wake_teammate = _display(record.child_route)
                record.wake_source_summary = summary
                record.wake_source_content = content
                record.wake_source_route = self._lineage_parent_wake_route(
                    team_name=team_name,
                    recipient=recipient,
                    sender=actual_sender,
                    sender_team=sender_team,
                    sender_route=sender_route if payload.get("_direct_send") else None,
                )
                self._persist_task_handle_record(record)
            _mark_direct_send_notified()
            return {"delivered": True}

        child_state = self._get_state(record.child_route, create=False)
        if child_state is not None and (
            payload.get("_batch") or child_state.busy or self._has_wake_worthy_queue(child_state)
            or child_state.hook_state.pause_queue_delivery
            or self._get_route_lock(child_state.route).locked()
        ):
            notice = self._queue_running_team_worker_notice(
                wake_id=wake_id,
                state=child_state,
                team_name=team_name,
                agent_name=recipient,
                sender=sender,
                summary=summary,
                content=content,
                teammate=_display(record.child_route),
            )
            parent_reply_route = self._lineage_parent_wake_route(
                team_name=team_name,
                recipient=recipient,
                sender=actual_sender,
                sender_team=sender_team,
                sender_route=sender_route if payload.get("_direct_send") else None,
            )
            if parent_reply_route is not None:
                # obs-121: the notice is delivered as before (mid-turn into a
                # running turn, or as the next queued turn); the turn that takes
                # it now owes the waiting parent a callback when it ends.
                self._owe_parent_callback(child_state, notice, record, parent_reply_route)
            _mark_direct_send_notified()
            return {"delivered": True}

        # Always try to wake regardless of record status (completed, failed,
        # stopped, etc.).  Over-deliver rather than under-deliver.
        reply_route = self._lineage_parent_wake_route(
            team_name=team_name,
            recipient=recipient,
            sender=actual_sender,
            sender_team=sender_team,
            sender_route=sender_route if payload.get("_direct_send") else None,
        )
        if reply_route is None and record.wake_requested:
            # obs-121: this run also answers a parent re-check still pending on
            # the record (the woken agent reads every unread message), so it
            # keeps that parent's callback.
            reply_route = record.wake_source_route
        record.idle_ready = True
        if child_state is not None:
            child_state.busy = True
        wake_scheduled = False
        try:
            await self._start_idle_team_worker_wake(
                record=record,
                sender=sender,
                summary=summary,
                content=content,
                teammate=_display(record.child_route),
                reply_route=reply_route,
            )
            wake_scheduled = True
            _mark_direct_send_notified()
            return {"delivered": True}
        except Exception as exc:
            logger.warning(
                "Failed waking team worker from inbox notification route=%s task_id=%s status=%s sender_route=%s",
                record.child_route,
                record.task_id,
                record.status,
                sender_route,
                exc_info=True,
            )
            # Wake failed — send bounce-back so senders know.
            await self._send_bounce_backs_for_dead_agent(record.child_route)
            return {
                "delivered": False,
                "reason": self._notification_failure_reason(exc),
            }
        finally:
            if child_state is not None and not wake_scheduled:
                child_state.busy = False

    async def _schedule_fork_task(
        self,
        *,
        task_id: str,
        parent_state: TelegramSessionState,
        wake_reserved: bool = False,
    ) -> None:
        record = self._fork_tasks_by_id[task_id]
        if self._update_table and _updates.delivering() and not _maint.is_resume_note(record.prompt):
            # Scheduling a child admits its launch, before cache warmup or
            # waiting for a client slot. The same key survives either delay.
            self._update_table.reserve(record.child_route.chat_id, record.child_route.thread_id,
                                       core_door.message_id('launch', task_id, record.launch_parent_message_id))
        parent_state.active_fork_task_ids.add(task_id)
        started = False

        async def execute() -> None:
            nonlocal started
            started = True
            if wake_reserved and task_id not in self._fork_tasks_by_id:
                parent_state.busy = False
                parent_state.active_fork_task_ids.discard(task_id)
                return
            if wake_reserved:
                await self._execute_fork_task(task_id, wake_reserved=True)
            else:
                await self._execute_fork_task(task_id)

        def completed(done: asyncio.Task) -> None:
            if wake_reserved and not started:
                # Cancellation before the coroutine's first step bypasses its finally.
                parent_state.busy = False
                parent_state.active_fork_task_ids.discard(task_id)
            if self._fork_task_tasks.get(task_id) is done:
                self._fork_task_tasks.pop(task_id, None)
                if wake_reserved:
                    parent_state.active_fork_task_ids.discard(task_id)

        task = asyncio.create_task(execute())
        self._fork_task_tasks[task_id] = task
        task.add_done_callback(completed)

    async def _resume_fork_task(
        self,
        *,
        route: TelegramRoute,
        state: TelegramSessionState,
        args: dict[str, Any],
        task_id: str,
    ) -> dict[str, Any]:
        record = self._fork_tasks_by_id.get(task_id)
        if record is None:
            return self._task_not_found_result(task_id)
        task_label = "ForkTask" if record.is_fork else "AgentTask"
        caller_r38 = self._r38_mode(route)
        resume_env = args.get("env") if isinstance(args.get("env"), dict) else {}
        try:
            requested_r38 = _r38.parse_mode(resume_env.get(_r38.ENV_MARKER))
        except ValueError as exc:
            return {"content": [{"type": "text", "text": f"{task_label} failed: {exc}"}], "is_error": True}
        if requested_r38 is not None:
            # obs-76.3: a launcher may mark an existing local agent it resumes as a reader.
            if not self._r38_route_is_local(record.child_route):
                return {
                    "content": [{"type": "text", "text": (
                        f"{task_label} failed: R38: a recording reader must run on a local model, and "
                        "this agent does not. Nothing was sent."
                    )}],
                    "is_error": True,
                }
            self._r38_mark(record.child_route, requested_r38, reason=f"resume marker from {route.chat_id}:{route.thread_id}")
        if caller_r38 is not None and record.child_route != route:
            # obs-76.3: the resume prompt is this marked agent's words.
            if not self._r38_route_is_local(record.child_route):
                return {
                    "content": [{"type": "text", "text": (
                        f"{task_label} failed: R38 marks this agent as reading Daniel's recordings, "
                        "and the agent it would resume does not run on a local model. Nothing was sent."
                    )}],
                    "is_error": True,
                }
            self._r38_mark(record.child_route, caller_r38, reason=f"resumed by {route.chat_id}:{route.thread_id}")
        existing_task = self._fork_task_tasks.get(task_id)
        if existing_task is not None and not existing_task.done():
            return {
                "content": [
                    {
                        "type": "text",
                        "text": f"{task_label} failed: task {task_id} is already running",
                    }
                ],
                "is_error": True,
            }

        prompt = str(args["prompt"])
        description = (
            str(
                args.get("display_name")
                or args.get("alias")
                or args.get("description")
                or args.get("name")
                or ""
            ).strip()
            or record.description
        )
        if caller_r38 is not None:
            # obs-76.3: no new name or team from a marked resumer
            args = {k: v for k, v in args.items() if k not in ("team_name", "agent_name")}
            description = record.description
        team_name = str(args.get("team_name") or "").strip() or record.team_name
        agent_name = (
            str(args.get("agent_name") or "").strip()
            or record.agent_name
        )
        # timeout_ms and max_turns disabled — all agents run without limits.
        timeout_ms = None
        max_turns = None
        child_state = self._get_state(record.child_route, create=False)
        if child_state is None or state.last_bot is None:
            return self._task_not_found_result(task_id)
        record.parent_route = route
        record.parent_session_id_at_launch = state.session_id or record.parent_session_id_at_launch
        record.parent_source_uuid = self._session_heads.get(state.session_id or "") or record.parent_source_uuid
        record.prompt = prompt
        record.description = description
        record.timeout_ms = timeout_ms
        record.max_turns = max_turns
        record.team_name = team_name
        record.agent_name = agent_name
        record.tool_use_id = str(args.get("tool_use_id") or "").strip() or None
        launch_tool_name = str(args.get("task_tool_name") or "").strip()
        if launch_tool_name:
            record.launch_tool_name = launch_tool_name
        record.status = "launched"
        record.error = None
        record.terminal_request = None
        record.result_text = None
        record.completed_at = None
        record.parent_callback_message_id = None
        record.child_completion_message_id = None
        child_state.last_bot = state.last_bot
        record.idle_ready = False
        if record.wake_requested and record.wake_source_route is not None:
            # obs-121: hand a pending parent re-check to this run as a queued
            # notice; the resumer gets this run's callback.
            self._queue_running_team_worker_notice(
                state=child_state,
                team_name=(record.team_name or "").strip(),
                agent_name=(record.agent_name or "").strip(),
                sender=record.wake_source_sender,
                teammate=record.wake_teammate,
                summary=record.wake_source_summary,
                content=record.wake_source_content,
            )
        record.wake_requested = False
        record.wake_source_sender = None
        record.wake_teammate = None
        record.wake_source_summary = None
        record.wake_source_content = None
        record.wake_source_route = None
        record.emit_parent_callback = True
        record.parent_callback_discarded = False
        record.notify_parent_on_completion = self._coerce_fork_flag(args.get("notify_parent_on_completion"))
        record.hold_parent_notice = args.get("hold_parent_notice") is True
        record.answering_recheck = False
        # The resumer gets the callback of this run; nothing else is owed.
        record.callback_owed = False
        self._register_team_worker_record(record)
        self._record_launch_attempt(record, args, launch_kind="resume")
        child_state.session_manager.set_sdk_env_overrides(
            self._with_explicit_env(
                child_state,
                self._build_team_worker_env(
                    team_name=record.team_name,
                    agent_name=record.agent_name,
                ),
            )
        )

        resume_service_html = self._build_fork_task_child_service_html(
            agent_id=task_id,
            description=description,
            prompt=prompt,
            source_link=None,
            max_turns=max_turns,
            is_fork=record.is_fork,
            team_name=record.team_name,
            agent_name=record.agent_name,
        )
        resume_service_messages = await self._send_task_launch_notice(
            route=record.child_route,
            bot=state.last_bot,
            html_text=self._underline_first_nonempty_line_html(resume_service_html),
            underline=False,
            purpose="resume service message",
        )
        record.launch_child_message_id = (
            self._sent_message_id(resume_service_messages[0]) if resume_service_messages else None
        )
        if record.launch_child_message_id is not None:
            current_child_session_id = child_state.session_id or record.child_session_id
            if current_child_session_id:
                record.child_session_id = current_child_session_id
            latest_child_uuid = self._session_heads.get(current_child_session_id or "") or record.parent_source_uuid
            self._record_message_binding(
                route=record.child_route,
                message_id=record.launch_child_message_id,
                jsonl_uuid=latest_child_uuid,
                session_id=current_child_session_id or record.child_session_id,
                role="assistant",
            )
        child_link = (
            self._build_message_link(record.child_route, record.launch_child_message_id)
            if record.launch_child_message_id is not None
            else None
        )
        record.child_session_id = child_state.session_id or record.child_session_id
        parent_html = "fork task resumed" if record.is_fork else "agent task resumed"
        if child_link:
            parent_html = (
                f'{"fork task resumed" if record.is_fork else "agent task resumed"}: '
                f'<a href="{html.escape(child_link)}">'
                f"{html.escape(self._current_topic_title(record.child_route))}</a>"
            )
        parent_messages = await self._send_task_launch_notice(
            route=route,
            bot=state.last_bot,
            html_text=parent_html,
            purpose="parent resume notice",
        )
        record.launch_parent_message_id = self._run_generation(
            self._sent_message_id(parent_messages[0]) if parent_messages else None
        )
        # obs-54 V1: make the new generation durable before the run starts, so a
        # restart in between restores the generation a control stop will pin.
        self._persist_task_handle_record(record)
        await self._schedule_fork_task(task_id=task_id, parent_state=state)
        return {
            "content": [
                {
                    "type": "text",
                    "text": self._build_fork_task_launch_text(
                        task_id=task_id,
                        output_file=self._record_output_file(record),
                        topic_link=child_link,
                        task_label=record.launch_tool_name,
                        agent_name=record.agent_name,
                        team_name=record.team_name,
                        lineage=self._record_lineage_for_record(record),
                        session_id=record.child_session_id or None,
                    ),
                }
            ]
        }

    async def _launch_new_tree_task(
        self,
        *,
        state: TelegramSessionState,
        args: dict[str, Any],
    ) -> dict[str, Any]:
        """AgentTask(new_tree_chat=...): start a NEW root tree in an existing chat (ops-61).

        The tree is not the caller's lineage child. The caller is recorded as its origin so
        report-back and attribution can reach it, and the prompt says who launched it.
        """
        env_arg = args.get("env") if isinstance(args.get("env"), dict) else {}
        if self._r38_mode(state.route) is not None or _r38.parse_mode(env_arg.get(_r38.ENV_MARKER)):
            text = ("AgentTask new tree refused: R38 marks this agent or launch as reading Daniel's "
                    "recordings, and a new tree has no parent for the gate. Launch a child with AgentTask instead.")
            return {"content": [{"type": "text", "text": text}], "tool_use_result": {"error": text}, "is_error": True}
        projection = self._state_inbox_projection(state)
        origin_team, origin_agent = projection if projection is not None else (None, None)
        origin = {
            "kind": "agent",
            "origin_team": origin_team,
            "origin_agent": origin_agent,
            "origin_session_id": state.session_id,
            "origin_chat_id": state.route.chat_id,
            "origin_thread_id": state.route.thread_id,
        }
        launcher = origin_agent or "an agent"
        trigger = f"new tree launched by {launcher}"
        if origin_team and origin_agent:
            trigger += f" (team {origin_team}); report completion to it with SendInboxMessage team_name={origin_team}"
        result = await self._create_new_tree(
            trigger_label=trigger,
            notice_text=f"new tree started by {launcher}",
            chat=args.get("new_tree_chat"),
            title=str(args.get("description") or "").strip(),
            prompt=str(args.get("prompt") or ""),
            prompt_file=str(args.get("prompt_file") or "").strip() or None,
            prompt_file_content=str(args.get("prompt_file_content") or "").strip() or None,
            hooks=args.get("hooks"),
            # Like AgentTask fork=false: an omitted model means the launcher's own model.
            model=args.get("model") or state.session_manager.requested_model,
            effort=args.get("effort") if args.get("effort") not in (None, "inherit") else None,
            env=args.get("env"),
            origin=origin,
        )
        if not result.get("ok"):
            text = f"AgentTask new tree failed: {result.get('error')}"
            return {"content": [{"type": "text", "text": text}], "tool_use_result": {"error": text}, "is_error": True}
        return {
            "content": [{"type": "text", "text": result["text"]}],
            "tool_use_result": result["result"],
        }

    async def _launch_fork_task(
        self,
        *,
        route: TelegramRoute,
        args: dict[str, Any],
    ) -> dict[str, Any]:
        state = self._get_state(route, create=False)
        if state is None or state.last_bot is None:
            raise RuntimeError("ForkTask is only available inside an active Telegram topic")

        if args.get("new_tree_chat") is not None:
            return await self._launch_new_tree_task(state=state, args=args)

        resume_task_id = self._normalize_resume_task_id(args.get("resume"))
        session_source_raw = str(args.get("session_source") or "").strip() or None
        if resume_task_id and session_source_raw:
            raise ValueError("resume and session_source are mutually exclusive")
        allow_cold_wake = bool(args.get("allow_cold_wake"))
        if resume_task_id:
            if args.get("effort") is not None or "CLAUDE_CODE_EFFORT_LEVEL" in (args.get("env") or {}):
                raise ValueError("resume preserves the child's effort; use /effort in its topic")
            if not allow_cold_wake:
                resume_record = self._fork_tasks_by_id.get(resume_task_id)
                if resume_record is not None:
                    child_state = self._get_state(resume_record.child_route, create=False)
                    readiness = self._state_cache_readiness(
                        state=child_state,
                        session_id=(child_state.session_id if child_state is not None else None)
                        or resume_record.child_session_id,
                    )
                    if readiness is not None and readiness.cold:
                        raise ValueError(
                            _cache_readiness.cold_warning(
                                readiness,
                                action="resume of",
                                target=resume_record.agent_name or resume_task_id,
                            )
                        )
            return await self._resume_fork_task(
                route=route,
                state=state,
                args=args,
                task_id=resume_task_id,
            )

        is_fork = self._coerce_fork_flag(args.get("fork"))
        if session_source_raw and not is_fork:
            raise ValueError("session_source is only supported with fork=true")
        launch_tool_name = str(args.get("task_tool_name") or "").strip() or (
            "ForkTask" if is_fork else "AgentTask"
        )
        team_name = str(args.get("team_name") or "").strip() or None
        if team_name and not _SAFE_TEAM_IDENTITY_RE.fullmatch(team_name.lower()):
            raise ValueError("team_name must be a timestamp-prefixed stable identity")
        # With two-tier naming, the 'name' parameter is a display name (alias),
        # NOT the machine agent_name. The agent_name is computed from the lineage
        # by _create_child_fork_topic via agent_name_for_lineage.
        # Only use an explicit 'agent_name' if it's provided separately.
        agent_name = str(args.get("agent_name") or "").strip() or None
        source_session_id: str | None = None
        source_uuid: str | None = None
        source_route = route
        source_message_id: int | None = None
        source_jsonl_path: Path | None = None
        explicit_session_source = False
        if is_fork:
            if session_source_raw:
                source_descriptor = resolve_session_source(
                    session_source_raw,
                    cwd=self._config.vault_path,
                )
                explicit_session_source = True
                source_session_id = source_descriptor.source_session_id
                source_jsonl_path = source_descriptor.source_jsonl_path
                if not allow_cold_wake and source_jsonl_path is not None:
                    source_route_for_check = self._route_by_session_id.get(source_session_id or "")
                    source_state = (
                        self._get_state(source_route_for_check, create=False)
                        if source_route_for_check is not None
                        else None
                    )
                    readiness = _cache_readiness.assess(
                        jsonl_path=source_jsonl_path,
                        running=bool(
                            source_state is not None
                            and (source_state.busy or source_state.hook_state.execution_active)
                        ),
                    )
                    if readiness.cold:
                        raise ValueError(
                            _cache_readiness.cold_warning(
                                readiness,
                                action="fork from",
                                target=f"session {source_session_id}",
                            )
                        )
            else:
                source_session_id, source_uuid, source_route, source_message_id = self._resolve_fork_source(
                    state=state
                )
            fallback_session_id = str(args.get("session_id") or "").strip() or None
            if not explicit_session_source and not source_session_id and fallback_session_id:
                source_session_id = fallback_session_id
            if source_session_id and not source_uuid:
                persisted_uuid = await self._await_persisted_session_uuid(
                    session_id=source_session_id,
                    jsonl_path=source_jsonl_path,
                    timeout_seconds=8.0,
                )
                if persisted_uuid:
                    source_uuid = persisted_uuid
                    self._set_session_head(
                        session_id=source_session_id,
                        jsonl_uuid=persisted_uuid,
                    )
                    if not explicit_session_source:
                        resolved_uuid, resolved_route, resolved_message_id = self._resolve_persisted_fork_source(
                            session_id=source_session_id,
                            preferred_uuid=persisted_uuid,
                            preferred_route=source_route,
                        )
                        source_uuid = resolved_uuid
                        source_route = resolved_route
                        source_message_id = resolved_message_id
            if not source_session_id or not source_uuid:
                raise RuntimeError("Cannot launch ForkTask yet: no mapped head in this topic")

            # Wait for the parent's JSONL to stabilize before copying.
            # The parent may still be streaming tool_use blocks to JSONL;
            # copying now would produce a truncated prefix → cache miss.
            stable_uuid = await self._await_jsonl_stability(
                jsonl_path=source_jsonl_path,
            ) if source_jsonl_path is not None else await self._await_jsonl_stability(
                session_id=source_session_id,
            )
            if not stable_uuid:
                if explicit_session_source:
                    raise RuntimeError("Cannot launch ForkTask yet: no persisted head for session_source")
            elif stable_uuid != source_uuid:
                logger.info(
                    "[fork_task] JSONL advanced during stability wait: %s → %s",
                    source_uuid,
                    stable_uuid,
                )
                if explicit_session_source:
                    source_uuid = stable_uuid
                else:
                    resolved_uuid, resolved_route, resolved_message_id = (
                        self._resolve_persisted_fork_source(
                            session_id=source_session_id,
                            preferred_uuid=stable_uuid,
                            preferred_route=source_route,
                        )
                    )
                    source_uuid = resolved_uuid
                    source_route = resolved_route
                    source_message_id = resolved_message_id

        task_id = str(uuid.uuid4())
        description = str(
            args.get("display_name")
            or args.get("alias")
            or args.get("description")
            or args.get("name")
            or ""
        ).strip() or None
        worker_id: str | None = None
        if self._r38_mode(route) is not None:
            # obs-76.3: names a recording-marked launcher chooses reach hosted agents through
            # lineage, search_team and task output; its children get neutral ones.
            launcher_name = description
            worker_id = uuid.uuid4().hex[:6]
            description = f"R38 worker {worker_id}"
            agent_name = None
            team_name = None  # the child joins its launcher's team
        prompt = str(args["prompt"])
        # timeout_ms and max_turns disabled — all agents run without limits.
        timeout_ms = None
        max_turns = None
        lineage_name, topic_name = self._next_topic_alias_and_title(state, description)
        if worker_id is not None:
            # Daniel sees a role from a fixed list in Telegram; the identity above stays neutral.
            topic_name = _r38_title.readable_title(
                launcher_name=launcher_name,
                team_name=self._get_parent_team_key(state),
                worker_id=worker_id,
                today=datetime.now(self._user_timezone).date(),
                parent_title=state.topic_title,
            )
        source_link = (
            self._build_message_link(source_route, source_message_id)
            if is_fork and source_message_id is not None
            else None
        )
        prompt_file = str(args.get("prompt_file") or "").strip() or None
        prompt_file_content = str(args.get("prompt_file_content") or "").strip() or None
        model_raw = str(args.get("model") or "").strip()
        model = model_raw if model_raw and model_raw.lower() not in ("inherit", "source") else None
        # What the child stores: an alias follows the newest version at its next new session, a
        # full id given on purpose stays pinned (Daniel 2026-12-12; review ff006e8 F4).
        model_choice = model_request(model) if model else None
        child_effort = args.get("effort")
        if is_fork:
            # A fork runs on its SOURCE's model and effort unless a same-family model is given
            # (fork_model.py; Daniel 2026-10-15: never silently use the launcher's model).
            source = self._fork_source_model(
                state=state,
                source_session_id=source_session_id,
                source_jsonl_path=source_jsonl_path,
                explicit=explicit_session_source,
            )
            if model and is_floating_alias(model) and _same_model_line(model, source.model):
                # CACHE-PREFIX WARNING: an alias of the source's own line means the source's running
                # version, not the newest one; the copied history was written on it (review F3).
                suffix = model[len(split_context_suffix(model)[0]):]
                model = split_context_suffix(source.model)[0] + suffix if suffix.strip() else source.model
            if model_choice is None:
                if source.origin == "launcher":
                    model_choice = state.session_manager.requested_model
                else:
                    owner_route = self._route_by_session_id.get(source_session_id) if source_session_id else None
                    owner = self._get_state(owner_route, create=False) if owner_route is not None else None
                    model_choice = (
                        owner.session_manager.requested_model if owner is not None and source.origin == "route"
                        else alias_for_line(source.model)
                    )
            model, same_as_source = _fork_model.choose(
                model,
                source,
                source_label=(f"session {source_session_id}" if explicit_session_source else "this session"),
            )
            if source.origin == "launcher" and same_as_source:
                model = None  # own-head fork: unchanged path, the child inherits the parent
            elif same_as_source and child_effort is None and "CLAUDE_CODE_EFFORT_LEVEL" not in (args.get("env") or {}):
                child_effort = source.effort or "auto"
            logger.info(
                "[fork_task] child model=%s effort=%s source=%s origin=%s explicit_source=%s",
                model, child_effort, source_session_id, source.origin, explicit_session_source,
            )
        inherit_schedules = args.get("inherit_schedules", True)
        env_override: dict[str, str] | None = args.get("env")
        temperature: float | None = args.get("temperature")
        user_hooks: dict[str, str] | None = args.get("hooks")
        inherit_hooks: bool = bool(args.get("inherit_hooks", False))
        child_service_html = self._build_fork_task_child_service_html(
            agent_id=task_id,
            description=description,
            prompt=prompt,
            source_link=source_link,
            max_turns=max_turns,
            is_fork=is_fork,
            team_name=team_name,
            agent_name=agent_name,
            prompt_file=prompt_file,
            prompt_file_content=prompt_file_content,
        )
        launched_by = await core_runner.launches(state.session_manager)  # obs-137.8
        created = await self._create_child_fork_topic(
            parent_state=state,
            bot=state.last_bot,
            source_session_id=source_session_id,
            source_uuid=source_uuid,
            source_route=source_route,
            source_message_id=source_message_id,
            topic_name=topic_name,
            child_service_html=child_service_html,
            source_jsonl_path=source_jsonl_path,
            notify_on_completion=True,
            is_fork=is_fork,
            team_name=team_name,
            agent_name=agent_name,
            lineage_name=lineage_name,
            lineage_origin="agent_task_fork" if is_fork else "agent_task_fresh",
            model=model,
            model_choice=model_choice,
            effort=child_effort,
            inherit_schedules=inherit_schedules,
            launcher_lineage=bool(is_fork and explicit_session_source),
            env_override=env_override,
            temperature=temperature,
            user_hooks=user_hooks,
            inherit_hooks=inherit_hooks,
        )
        child_route: TelegramRoute = created["child_route"]
        if self._get_state(child_route, create=False) is None:
            # ops-641.3: the route was dropped while the topic was being set up
            # (Telegram reported it missing). Fail the call itself rather than
            # returning "launched" for a child that can never run.
            raise RuntimeError(
                f"child topic {child_route.thread_id} was lost during launch "
                "(Telegram reported it missing); nothing was started, launch again"
            )
        await core_runner.may_launch(launched_by)
        self._get_state(child_route, create=False).session_manager.launched_by = launched_by
        child_service_message_id: int | None = created["child_service_message_id"]
        child_link: str | None = created["child_link"]
        team_name = str(created.get("team_name") or team_name or "").strip() or None
        agent_name = str(created.get("agent_name") or agent_name or "").strip() or None
        if team_name and agent_name:
            self._upsert_team_projection_config(
                team_name=team_name,
                agent_name=agent_name,
                child_session_id=created.get("child_session_id") or None,
                obs_metadata=self._build_team_projection_obs_metadata(
                    lineage=created.get("child_lineage") or (),
                    team_name=team_name,
                    agent_name=agent_name,
                    route=child_route,
                ),
            )

            await self._wait_member_projection((team_name, agent_name))

        confirmation = "fork task launched" if is_fork else "agent task launched"
        if child_link:
            confirmation = (
                f'{"fork task launched" if is_fork else "agent task launched"}: '
                f'<a href="{html.escape(child_link)}">'
                f"{html.escape(topic_name)}</a>"
            )
        confirmation_messages = await self._send_task_launch_notice(
            route=route,
            bot=state.last_bot,
            html_text=confirmation,
            purpose="parent launch confirmation",
        )
        confirmation_id = (
            self._sent_message_id(confirmation_messages[0]) if confirmation_messages else None
        )
        if confirmation_id is not None and source_uuid and source_session_id:
            self._record_message_binding(
                route=route,
                message_id=confirmation_id,
                jsonl_uuid=source_uuid,
                session_id=source_session_id,
                role="assistant",
            )

        record = _ForkTaskRecord(
            task_id=task_id,
            tool_use_id=str(args.get("tool_use_id") or "").strip() or None,
            parent_route=route,
            parent_session_id_at_launch=source_session_id or (state.session_id or ""),
            parent_source_uuid=source_uuid or "",
            child_route=child_route,
            child_session_id=created["child_session_id"],
            prompt=prompt,
            prompt_file=prompt_file,
            prompt_file_content=prompt_file_content,
            description=description,
            timeout_ms=timeout_ms,
            max_turns=max_turns,
            launch_parent_message_id=self._run_generation(confirmation_id),
            launch_child_message_id=child_service_message_id,
            is_fork=is_fork,
            launch_tool_name=launch_tool_name,
            team_name=team_name,
            agent_name=agent_name,
            notify_parent_on_completion=self._coerce_fork_flag(args.get("notify_parent_on_completion")),
            hold_parent_notice=args.get("hold_parent_notice") is True,
        )
        self._fork_tasks_by_id[task_id] = record
        self._task_launch_parent[task_id] = record.parent_route
        self._fork_task_by_child_route[child_route] = task_id
        self._register_team_worker_record(record)
        self._record_launch_attempt(record, args, launch_kind="fork" if is_fork else "new")
        await self._schedule_fork_task(task_id=task_id, parent_state=state)
        return {
            "content": [
                {
                    "type": "text",
                    "text": self._build_fork_task_launch_text(
                        task_id=task_id,
                        output_file=self._record_output_file(record),
                        topic_link=child_link,
                        task_label=launch_tool_name,
                        agent_name=record.agent_name,
                        team_name=record.team_name,
                        lineage=self._record_lineage_for_record(record),
                        session_id=record.child_session_id or None,
                    ),
                }
            ]
        }

    @staticmethod
    def _normalize_resume_task_id(value: Any) -> str | None:
        if value is None:
            return None
        normalized = str(value).strip()
        if not normalized:
            return None
        if normalized.lower() in {"false", "none", "null", "nil", "0", "no"}:
            return None
        return normalized

    @staticmethod
    def _coerce_fork_flag(value: Any) -> bool:
        if value is None:
            return True
        if isinstance(value, bool):
            return value
        normalized = str(value).strip().lower()
        if normalized in {"true", "1", "yes", "on"}:
            return True
        if normalized in {"false", "0", "no", "off"}:
            return False
        return True

    async def _execute_fork_task(self, task_id: str, *, wake_reserved: bool = False) -> None:
        record = self._fork_tasks_by_id.get(task_id)
        if record is None:
            return

        child_state = self._get_state(record.child_route, create=False)
        parent_state = self._get_state(record.parent_route, create=False)
        bot = (
            (child_state.last_bot if child_state is not None else None)
            or (parent_state.last_bot if parent_state is not None else None)
            or self._primary_bot
        )
        if child_state is not None:
            # Launch, resume and wake of this task are explicit (re)starts.
            self._clear_stop_latch(child_state, "agent_task_run")
        if child_state is None or bot is None:
            if wake_reserved and child_state is not None:
                child_state.busy = False
            record.status = record.terminal_request or "failed"
            record.error = record.error or "child route unavailable before launch"
            record.completed_at = time.time()
            if parent_state is not None:
                parent_state.active_fork_task_ids.discard(task_id)
            if child_state is None:
                # ops-641.3: a wake re-registers the worker before this run; with the
                # route gone that left a "launched" binding behind (half-alive in
                # search_team). Route teardown is authoritative, so unbind here too.
                if self._fork_task_by_child_route.get(record.child_route) == task_id:
                    self._fork_task_by_child_route.pop(record.child_route, None)
                self._remove_team_worker_mappings_for_task(task_id)
            self._persist_task_handle_record(record)
            return
        child_state.last_bot = bot

        current_child_session_id = (child_state.session_id or "").strip()
        if current_child_session_id and current_child_session_id != record.child_session_id:
            record.child_session_id = current_child_session_id

        child_lock = self._get_route_lock(record.child_route)
        lifecycle_monitor_task: asyncio.Task | None = None
        if not record.is_fork and parent_state is not None and parent_state.last_bot is not None:
            lifecycle_monitor_task = asyncio.create_task(
                self._monitor_super_task_lifecycle(
                    record=record,
                    child_state=child_state,
                    parent_state=parent_state,
                )
            )
        try:
            async with child_lock:
                if record.is_fork and self._config.fork_cache_warmup_delay_seconds > 0:
                    await asyncio.sleep(self._config.fork_cache_warmup_delay_seconds)
                child_prompt = self._compose_prompt_file_context(
                    prompt=record.prompt,
                    prompt_file=record.prompt_file,
                    prompt_file_content=record.prompt_file_content,
                )
                if record.max_turns is not None:
                    child_prompt = (
                        f"(System: complete this task in at most {record.max_turns} turns.)\n\n"
                        f"{child_prompt}"
                    )
                # obs-121: mark this run's own turn (a wait_for task copies the context).
                fork_turn_token = _FORK_TURN_TASK_ID.set(record.task_id)
                try:
                    trigger, record.resume_trigger = record.resume_trigger, None
                    answer, record.resume_answer = record.resume_answer, False
                    outcome_coro = self._run_and_send(
                        state=child_state,
                        resume_answer=answer,
                        user_text=child_prompt,
                        bot=bot,
                        trigger_message=trigger or QueuedMessage(
                            text=child_prompt,
                            telegram_message_id=record.launch_child_message_id,
                        ),
                    )
                    if record.timeout_ms is not None:
                        outcome = await asyncio.wait_for(
                            outcome_coro,
                            timeout=record.timeout_ms / 1000.0,
                        )
                    else:
                        outcome = await outcome_coro
                finally:
                    _FORK_TURN_TASK_ID.reset(fork_turn_token)
            record.result_text = outcome.answer_text or None
            if record.terminal_request:
                record.status = record.terminal_request
            elif outcome.failed:
                record.status = "failed"
                record.error = outcome.error
            else:
                record.status = "completed"
        except asyncio.TimeoutError:
            record.status = record.terminal_request or "failed"
            record.error = "timed out"
        except Exception as exc:
            record.status = record.terminal_request or "failed"
            record.error = f"{type(exc).__name__}: {exc}"
        finally:
            if wake_reserved:
                child_state.busy = False
                if parent_state is not None:
                    parent_state.active_fork_task_ids.discard(task_id)
            record.completed_at = time.time()
            # vault-1i53: the run's own session, even if it changed after the last event.
            finished_session_id = (child_state.session_id or "").strip() if child_state is not None else ""
            if finished_session_id:
                record.child_session_id = finished_session_id
            result_data = child_state.hook_state.last_result_data if child_state is not None else None
            usage = result_data.get("usage") if isinstance(result_data, dict) else None
            if isinstance(usage, dict):
                record.usage_total_tokens = sum(
                    int(usage.get(key) or 0)
                    for key in (
                        "input_tokens",
                        "output_tokens",
                        "cache_creation_input_tokens",
                        "cache_read_input_tokens",
                    )
                )
            if isinstance(result_data, dict):
                duration = result_data.get("duration_ms")
                if duration is not None:
                    record.usage_duration_ms = int(duration)
            output_snapshot = self._record_output_snapshot(record)
            record.usage_tool_uses = output_snapshot.count('"type":"tool_use"')
            if lifecycle_monitor_task is not None and not lifecycle_monitor_task.done():
                lifecycle_monitor_task.cancel()
                try:
                    await lifecycle_monitor_task
                except asyncio.CancelledError:
                    pass

        await self._finish_fork_delivery(record, parent_state)

    async def _finish_fork_delivery(self, record, parent_state) -> None:
        task_id = record.task_id
        is_team_worker = bool((record.team_name or "").strip()) and bool(
            (record.agent_name or "").strip()
        )
        # All team workers become idle_ready after their task finishes,
        # regardless of outcome (completed, failed, stopped).  The inbox
        # wake path will attempt to restart them; if that fails it sends
        # bounce-backs.  Over-deliver rather than under-deliver.
        if is_team_worker and record.terminal_request is None:
            record.idle_ready = True

        if parent_state is not None:
            parent_state.active_fork_task_ids.discard(task_id)

        if record.terminal_request == "failed":
            self._state_store._require_conn().execute("DELETE FROM telegram_finishing WHERE task=?", (task_id,))
            self._persist_task_handle_record(record)
            self._fork_task_by_child_route.pop(record.child_route, None)
            return

        self._note_interim_launcher(record)

        parent_callback_enabled = record.parent_route != record.child_route and record.emit_parent_callback and (
            record.status != "completed" or record.notify_parent_on_completion
        )
        child_state = self._get_state(record.child_route, create=False)
        if (child_state is not None and child_state.last_bot is not None
                and record.child_completion_message_id is None):
            # The parent's callback does not have a Telegram ID yet. Link to
            # its topic instead of awaiting two sends and an edit on this path.
            terminal_text = self._build_completion_summary(
                child_state,
                subtask_status=f"{'fork' if record.is_fork else 'agent task'} {self._record_status_label(record)}",
                return_to_parent_link=self._build_topic_link(record.parent_route) if parent_callback_enabled else None,
            )
            # The system send only prepares local rows. Keep the ticket and
            # its binding atomic so a failed binding can never duplicate a
            # notice. A local projection error must not strand the parent.
            for attempt in range(2):
                try:
                    with self._state_store.transaction():
                        terminal_message = await self._send_system_message(
                            route=record.child_route,
                            bot=child_state.last_bot,
                            text=terminal_text,
                            disable_notification=True,
                        )
                        terminal_id = (
                            self._sent_message_id(terminal_message) if terminal_message is not None else None
                        )
                        latest_uuid = self._session_heads.get(record.child_session_id) or record.parent_source_uuid
                        if terminal_id and latest_uuid:
                            self._record_message_binding(
                                route=record.child_route,
                                message_id=terminal_id,
                                jsonl_uuid=latest_uuid,
                                session_id=record.child_session_id,
                                role="assistant",
                            )
                        self._state_store._require_conn().execute(
                            "UPDATE telegram_finishing SET child_anchor=? WHERE task=?", (terminal_id, task_id),
                        )
                    record.child_completion_message_id = terminal_id
                    break
                except Exception as exc:
                    logger.error("Child terminal notice write failed task=%s attempt=%s error=%s",
                                 task_id, attempt + 1, type(exc).__name__)
                    if attempt:
                        record.error = ((record.error or "") + " Child terminal notice could not be stored.").strip()

        with self._state_store.transaction():
            if (
                parent_callback_enabled
                and parent_state is not None
                and parent_state.last_bot is None
            ):
                # A parent restored after a restart has no bot until its next turn;
                # without one its owed callback would be dropped (vault-u3b.35).
                parent_state.last_bot = self._bot_for_state(parent_state)
            if (
                parent_callback_enabled and record.emit_parent_callback
                and parent_state is not None
                and parent_state.last_bot is not None
            ):
                child_anchor_id = record.child_completion_message_id or record.launch_child_message_id
                child_anchor_link = (
                    self._build_message_link(record.child_route, child_anchor_id)
                    if child_anchor_id is not None
                    else None
                )
                task_prefix = "fork task" if record.is_fork else "agent task"
                parent_marker = f"{task_prefix} {html.escape(self._record_status_label(record))}"
                if child_anchor_link:
                    parent_marker = (
                        f'{task_prefix} {html.escape(self._record_status_label(record))}: '
                        f'<a href="{html.escape(child_anchor_link)}">open child idle notice</a>'
                    )
                try:
                    marker_messages = await self._send_system_html_message(
                        route=record.parent_route,
                        bot=parent_state.last_bot,
                        html_text=parent_marker,
                        disable_notification=True,
                        reply_to_message_id=self._reply_anchor(record.launch_parent_message_id),
                    )
                    record.parent_callback_message_id = (
                        self._sent_message_id(marker_messages[0]) if marker_messages else None
                    )
                    if record.parent_callback_message_id is not None:
                        latest_parent_uuid = self._session_heads.get(parent_state.session_id or "")
                        self._record_message_binding(
                            route=record.parent_route,
                            message_id=record.parent_callback_message_id,
                            jsonl_uuid=latest_parent_uuid or record.parent_source_uuid,
                            session_id=parent_state.session_id or record.parent_session_id_at_launch,
                            role="assistant",
                        )
                except Exception:
                    logger.exception("Failed to send parent completion marker for ForkTask task_id=%s", task_id)
                finally:
                    # An explicit reset can retire the recipient during
                    # terminal delivery. Never recreate the discarded row.
                    if record.emit_parent_callback:
                        self._enqueue_parent_notice(
                            parent_state, record, self._build_fork_task_callback_payload(record)
                        )

            self._persist_task_handle_record(record)
            self._state_store._require_conn().execute("DELETE FROM telegram_finishing WHERE task=?", (task_id,))
        if record.idle_ready and record.terminal_request is None:
            # Keep the team worker registered regardless of outcome status
            # (completed, failed, stopped) so inbox wakes can reach it.
            self._fork_task_by_child_route[record.child_route] = record.task_id
            self._register_team_worker_record(record)
            await self._prune_idle_claude_processes(completing_task_id=record.task_id)
            await self._replay_pending_team_worker_wake(record)
            return

        self._fork_task_by_child_route.pop(record.child_route, None)
        self._remove_team_worker_mappings_for_task(task_id)

    async def _replay_pending_team_worker_wake(self, record: _ForkTaskRecord) -> None:
        """Replay a pending worker wake once that recipient can accept a turn."""
        if not record.wake_requested:
            return
        child_state = self._get_state(record.child_route, create=False)
        if child_state is not None and (
            child_state.busy
            or child_state.hook_state.pause_queue_delivery
            or self._get_route_lock(child_state.route).locked()
        ):
            if record.wake_source_route is not None and not (
                child_state.busy and child_state.hook_state.stop_requested_at is not None
            ):
                # obs-121: a lineage parent waits on this wake's answer. Converting
                # it to a queued notice would drop the callback; leave it pending
                # for the background poller, which replays it once the route is free.
                self._persist_task_handle_record(record)
                return
            # Keep the wake recoverable until this recipient and its transport
            # are ready. Other agents do not affect admission.
            record.wake_requested = False
            self._queue_running_team_worker_notice(
                state=child_state,
                team_name=record.team_name or "",
                agent_name=record.agent_name or "",
                sender=record.wake_source_sender,
                teammate=record.wake_teammate,
                summary=record.wake_source_summary,
                content=record.wake_source_content,
            )
            self._persist_task_handle_record(record)
            return
        if child_state is not None:
            child_state.busy = True
        wake_scheduled = False
        try:
            await self._start_idle_team_worker_wake(
                record=record,
                sender=record.wake_source_sender,
                teammate=record.wake_teammate,
                summary=record.wake_source_summary,
                content=record.wake_source_content,
                reply_route=record.wake_source_route,
            )
            wake_scheduled = True
        except Exception:
            logger.warning(
                "Failed immediate wake for team worker task_id=%s status=%s",
                record.task_id,
                record.status,
                exc_info=True,
            )
            # obs-121: a failed replay is reported by bounce-back, not retried by the poller.
            record.wake_requested = False
            record.wake_source_route = None
            await self._send_bounce_backs_for_dead_agent(record.child_route)
        finally:
            if child_state is not None and not wake_scheduled:
                child_state.busy = False

    async def _fork_task_output(
        self,
        *,
        route: TelegramRoute,
        args: dict[str, Any],
    ) -> dict[str, Any]:
        try:
            task_id, team_name, agent_name = self._task_lookup_args(args)
        except ValueError as exc:
            return self._task_lookup_error_result(str(exc))
        block = bool(args["block"])
        timeout = max(int(args["timeout"]), 0)
        record = self._resolve_task_lookup(
            route=route,
            task_id=task_id,
            team_name=team_name,
            agent_name=agent_name,
        )
        lookup_label = task_id or f"{team_name or '<caller-team>'}/{agent_name}"
        if record is None:
            return self._task_not_found_result(lookup_label)
        task_id = record.task_id

        task = self._fork_task_tasks.get(task_id)
        output_file = self._record_output_file(record)
        # R38 (obs-76.3): a marked child's words reach a hosted caller only through
        # _r38_outbound, never as a running snapshot, transcript path or raw error.
        r38_gated = self._r38_mode(record.child_route) is not None and not (
            route == record.child_route or self._r38_route_is_local(route)
        )

        def _r38_out(text: str | None) -> str | None:
            gated_text, _ = self._r38_outbound(
                source=record.child_route,
                recipient=route,
                text=text,
                surface="agent_task_output",
                sender=record.agent_name or record.task_id,
                recipient_label=f"caller {route.chat_id}:{route.thread_id}",
            )
            return gated_text or None

        if r38_gated:
            output_file = None
        if task is not None and not task.done():
            if block:
                # ops-1028.3: the launching parent blocked here may admit its child over
                # the CLI cap; any other caller waits like everyone else.
                parent_waiting = route == record.parent_route and route != record.child_route
                wait_started = time.monotonic()
                if parent_waiting:
                    self._cli_parent_waits[task_id] = self._cli_parent_waits.get(task_id, 0) + 1
                # vault-b22t: input queued for the caller ends the wait early, so
                # the caller's next tool boundary can hand it over.
                caller = self._get_state(route, create=False)
                caller_hooks = caller.hook_state if caller is not None else None
                incoming: asyncio.Task | None = None
                if (caller_hooks is not None and caller_hooks.soft_queue_delivery
                        and self._runs_cli_tool_hooks(caller)):
                    if caller_hooks.message_queue.empty():
                        caller_hooks.inbound_queued.clear()
                    else:
                        caller_hooks.inbound_queued.set()
                    incoming = asyncio.create_task(caller_hooks.inbound_queued.wait())
                    logger.info("[agent_task_output_wait] waiting route=%s task_id=%s", route, task_id)
                try:
                    done, _ = await asyncio.wait(
                        {task, incoming} if incoming is not None else {task},
                        timeout=timeout / 1000.0,
                        return_when=asyncio.FIRST_COMPLETED,
                    )
                    if task not in done:
                        if incoming is not None and incoming in done and caller_hooks.soft_input_waiting():
                            logger.info("[agent_task_output_wait] input queued route=%s task_id=%s", route, task_id)
                            return {
                                "content": [{"type": "text", "text": (
                                    "<retrieval_status>not_ready</retrieval_status>\n"
                                    "Returned early: new input is queued for you; it follows this result."
                                )}],
                                "tool_use_result": {"retrieval_status": "not_ready", "task": None},
                            }
                        if incoming is not None and incoming in done:
                            # Queued input that waits for the turn's end (a reply);
                            # keep waiting for the rest of the timeout as before.
                            remaining_s = max(timeout / 1000.0 - (time.monotonic() - wait_started), 0.0)
                            done, _ = await asyncio.wait({task}, timeout=remaining_s)
                        if task not in done:
                            return {
                                "content": [{"type": "text", "text": "<retrieval_status>timeout</retrieval_status>"}],
                                "tool_use_result": {"retrieval_status": "timeout", "task": None},
                            }
                    task.result()  # a failed or cancelled child raises here, as before
                finally:
                    if incoming is not None:
                        incoming.cancel()
                    if parent_waiting:
                        remaining = self._cli_parent_waits.get(task_id, 1) - 1
                        if remaining > 0:
                            self._cli_parent_waits[task_id] = remaining
                        else:
                            self._cli_parent_waits.pop(task_id, None)
            else:
                if r38_gated:
                    running_output = None
                else:
                    running_output = _r38_out(
                        (record.result_text or "").strip() or self._record_output_snapshot(record).strip() or None
                    )
                return self._build_fork_task_output_result(
                    record=record,
                    retrieval_status="not_ready",
                    status="stalled" if record.stalled_since is not None else "running",
                    output=running_output,
                    output_file=output_file,
                )

        if record.status not in {"completed", "stopped", "failed"} and record.terminal_request in {"stopped", "killed"}:
            terminal_status = "stopped"
        elif record.status in {"completed", "stopped", "failed"}:
            terminal_status = record.status
        else:
            return self._task_not_found_result(task_id)

        if terminal_status == "failed":
            terminal_output = (record.error or record.result_text or "").strip() or None
        else:
            terminal_output = (record.result_text or "").strip() or None
        terminal_output = _r38_out(terminal_output)

        retrieval_status = "completed" if terminal_status == "completed" else terminal_status
        return self._build_fork_task_output_result(
            record=record,
            retrieval_status=retrieval_status,
            status=terminal_status,
            output=terminal_output,
            output_file=output_file,
        )

    async def _fork_task_stop(
        self,
        *,
        route: TelegramRoute,
        args: dict[str, Any],
    ) -> dict[str, Any]:
        try:
            task_id, team_name, agent_name = self._task_lookup_args(args)
        except ValueError as exc:
            return self._task_lookup_error_result(str(exc))
        record = self._resolve_task_lookup(
            route=route,
            task_id=task_id,
            team_name=team_name,
            agent_name=agent_name,
        )
        lookup_label = task_id or f"{team_name or '<caller-team>'}/{agent_name}"
        if record is None:
            return self._task_not_found_result(lookup_label)
        task_id = record.task_id
        task = self._fork_task_tasks.get(task_id)
        child_state = self._get_state(record.child_route, create=False)
        # obs-2: the task record can look idle or finished while its route is
        # still running a turn that is not this task's fork run (a maintenance
        # resume, a queued-update delivery). Stop the route itself, always.
        record.wake_requested = False  # a wake queued before the stop
        if child_state is not None:
            self._latch_task_stop(child_state)
            await self._interrupt_live_client(child_state)
        route_active = child_state is not None and bool(
            child_state.busy or child_state.hook_state.execution_active
        )
        if record.idle_ready and (task is None or task.done()):
            record.idle_ready = False
            record.wake_requested = False
            record.wake_source_sender = None
            record.wake_teammate = None
            record.wake_source_summary = None
            record.wake_source_content = None
            record.wake_source_route = None
            record.terminal_request = "stopped"
            record.status = "stopped"
            record.completed_at = time.time()
            self._fork_task_by_child_route.pop(record.child_route, None)
            self._remove_team_worker_mappings_for_task(task_id)
            self._persist_task_handle_record(record)
            payload = {
                "message": f"Successfully stopped task: {task_id} ({record.description or 'fork task'})",
                "task_id": task_id,
                "task_id_scope": "deprecated_internal_compatibility",
                "team_name": record.team_name,
                "agent_name": record.agent_name,
                "session_id": record.child_session_id or None,
                "task_type": "local_agent",
                "command": record.description or "fork task",
                "status": "stopped",
                "idempotent": False,
            }
            return {
                "content": [{"type": "text", "text": json.dumps(payload, ensure_ascii=True)}],
                "tool_use_result": payload,
            }
        if record.status in {"completed", "failed", "stopped"} and route_active:
            # The record is terminal but its route is still executing (obs-2).
            prior_status = record.status
            record.terminal_request = "stopped"
            record.status = "stopped"
            self._persist_task_handle_record(record)
            payload = {
                "message": f"Task was {prior_status} but its agent was still running; interrupting it: {task_id}",
                "task_id": task_id,
                "task_id_scope": "deprecated_internal_compatibility",
                "team_name": record.team_name,
                "agent_name": record.agent_name,
                "session_id": record.child_session_id or None,
                "task_type": "local_agent",
                "status": "stopping",
                "idempotent": False,
            }
            return {
                "content": [{"type": "text", "text": json.dumps(payload, ensure_ascii=True)}],
                "tool_use_result": payload,
            }
        if record.status in {"completed", "failed", "stopped"}:
            payload = {
                "message": f"Task already {record.status}: {task_id}",
                "task_id": task_id,
                "task_id_scope": "deprecated_internal_compatibility",
                "team_name": record.team_name,
                "agent_name": record.agent_name,
                "session_id": record.child_session_id or None,
                "task_type": "local_agent",
                "status": record.status,
                "idempotent": True,
            }
            return {
                "content": [{"type": "text", "text": json.dumps(payload, ensure_ascii=True)}],
                "tool_use_result": payload,
            }
        if record.terminal_request == "stopped":
            payload = {
                "message": f"Task stop already requested: {task_id}",
                "task_id": task_id,
                "task_id_scope": "deprecated_internal_compatibility",
                "team_name": record.team_name,
                "agent_name": record.agent_name,
                "session_id": record.child_session_id or None,
                "task_type": "local_agent",
                "status": "stopping",
                "idempotent": True,
            }
            return {
                "content": [{"type": "text", "text": json.dumps(payload, ensure_ascii=True)}],
                "tool_use_result": payload,
            }

        record.terminal_request = "stopped"
        self._persist_task_handle_record(record)
        payload = {
            "message": f"Successfully stopped task: {task_id} ({record.description or 'fork task'})",
            "task_id": task_id,
            "task_id_scope": "deprecated_internal_compatibility",
            "team_name": record.team_name,
            "agent_name": record.agent_name,
            "session_id": record.child_session_id or None,
            "task_type": "local_agent",
            "command": record.description or "fork task",
            "status": "stopping",
            "idempotent": False,
        }
        return {
            "content": [{"type": "text", "text": json.dumps(payload, ensure_ascii=True)}],
            "tool_use_result": payload,
        }

    async def handle_fork(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        """Handle /fork and report failures in its originating topic."""
        try:
            await self._handle_fork(update, context)
        except Exception as exc:
            logger.exception("Error in /fork")
            await self._report_command_error(update, context.bot, exc)

    async def _report_command_error(self, update: object, bot: Bot, exc: BaseException) -> None:
        if not isinstance(update, Update):
            return
        message = update.effective_message
        user = update.effective_user
        if message is None or user is None or not self._is_authorized(user.id):
            return
        cause = " ".join(str(exc).splitlines()).strip()
        for name, value in os.environ.items():
            if re.search(r"TOKEN|SECRET|PASSWORD|AUTH|API_?KEY|SESSION", name, re.IGNORECASE) and len(value) >= 8:
                cause = cause.replace(value, "[redacted]")
        for token in self._config.telegram_sender_bot_tokens:
            if token:
                cause = cause.replace(token, "[redacted]")
        cause = re.sub(r"(?i)(/bot)\d+:[A-Za-z0-9_-]+", r"\1[redacted]", cause)
        cause = re.sub(r"(?i)(bearer\s+)\S+", r"\1[redacted]", cause)
        cause = re.sub(r'''(?i)\b(token|secret|password|authorization|api[_-]?key)(["']?\s*[:=]\s*)(?:"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'|[^\s,;}]+)''', r"\1\2[redacted]", cause)
        cause = re.sub(r"(https?://)[^/@\s]+:[^/@\s]+@", r"\1[redacted]@", cause)
        text = f"Command error (operation may have partially completed): {type(exc).__name__}: {cause[:200] or 'no details'}"
        try:
            self._queue_command_reply(message, text)
        except Exception as send_exc:
            logger.error("Failed to queue command error reply (%s)", type(send_exc).__name__)

    async def handle_application_error(
        self, update: object, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        exc = context.error
        logger.error("Telegram update failed", exc_info=exc)
        if (
            exc is not None
            and isinstance(update, Update)
            and update.effective_message is not None
            and (update.effective_message.text or "").startswith("/")
        ):
            await self._report_command_error(update, context.bot, exc)
            raise ApplicationHandlerStop

    async def _handle_fork(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        """Create a new topic from current head or replied message."""
        if update.effective_user is None or update.effective_message is None:
            return
        if not self._is_authorized(update.effective_user.id):
            return

        await self._ensure_background_poller(context.bot)
        message = update.effective_message
        route = self._route_for_message(message)
        state = self._get_state(route)
        if state is None:
            return
        state.last_bot = context.bot

        reply_message = message.reply_to_message
        reply_message_id = getattr(reply_message, "message_id", None)
        if isinstance(reply_message_id, int) and reply_message_id != route.thread_id:
            await self._wait_reply_receipt(route, reply_message_id)
        if isinstance(reply_message_id, int) and self._is_system_message_id(
            chat_id=route.chat_id,
            message_id=reply_message_id,
        ):
            reply_message_id = None
        elif (
            isinstance(reply_message_id, int)
            and route.thread_id is not None
            and reply_message_id == route.thread_id
            and self._message_map.get((route.chat_id, reply_message_id)) is None
        ):
            reply_message_id = None
        elif (
            reply_message_id is not None
            and self._message_map.get((route.chat_id, reply_message_id)) is None
        ):
            await self._send_system_message(
                route=route,
                bot=context.bot,
                text="can't fork from this message",
                disable_notification=True,
                reply_to_message_id=message.message_id,
            )
            return

        source_session_id, source_uuid, source_route, source_message_id = self._resolve_fork_source(
            state=state,
            reply_message_id=reply_message_id,
        )

        logger.info(
            "[fork_command] route=%s state_session_id=%s source_session_id=%s source_uuid=%s "
            "reply_message_id=%s source_head=%s",
            route,
            state.session_id,
            source_session_id,
            source_uuid,
            reply_message_id,
            self._session_heads.get(source_session_id or ""),
        )

        if not source_session_id or not source_uuid:
            await self._send_system_message(
                route=route,
                bot=context.bot,
                text="can't fork yet: no mapped head in this topic",
                disable_notification=True,
                reply_to_message_id=message.message_id,
            )
            return

        # Wait for the parent's JSONL to stabilize before copying.
        stable_uuid = await self._await_jsonl_stability(
            session_id=source_session_id,
        )
        # Only an unanchored /fork follows an advancing head. Even a
        # reply to the current head remains pinned to the visible UUID.
        if reply_message_id is not None:
            persisted = self._persisted_session_uuids(source_session_id)
            if persisted and source_uuid not in persisted:
                logger.warning(
                    "[fork_command] replied uuid missing from JSONL route=%s session_id=%s uuid=%s",
                    route, source_session_id, source_uuid,
                )
                await self._send_system_message(
                    route=route,
                    bot=context.bot,
                    text="can't fork from this message",
                    disable_notification=True,
                    reply_to_message_id=message.message_id,
                )
                return
        elif stable_uuid and stable_uuid != source_uuid:
            logger.info(
                "[fork_command] JSONL advanced during stability wait: %s → %s",
                source_uuid,
                stable_uuid,
            )
            resolved_uuid, resolved_route, resolved_message_id = (
                self._resolve_persisted_fork_source(
                    session_id=source_session_id,
                    preferred_uuid=stable_uuid,
                    preferred_route=source_route,
                )
            )
            source_uuid = resolved_uuid
            source_route = resolved_route
            source_message_id = resolved_message_id

        lineage_name, topic_name = self._next_topic_alias_and_title(
            state,
            " ".join(context.args).strip() or None,
        )
        source_link = (
            self._build_message_link(source_route, source_message_id)
            if source_message_id is not None
            else None
        )
        service_lines = ["fork created"]
        if source_link:
            service_lines.append(f'forked from <a href="{html.escape(source_link)}">source message</a>')
        service_html = "\n".join(service_lines)
        created = await self._create_child_fork_topic(
            parent_state=state,
            bot=context.bot,
            source_session_id=source_session_id,
            source_uuid=source_uuid,
            source_route=source_route,
            source_message_id=source_message_id,
            topic_name=topic_name,
            child_service_html=service_html,
            notify_on_completion=True,
            lineage_name=lineage_name,
            lineage_origin="user_fork",
        )
        child_link = created["child_link"]
        confirmation = "fork created"
        if child_link:
            confirmation = f'fork created: <a href="{html.escape(child_link)}">{html.escape(topic_name)}</a>'
        confirmation_message = await self._send_system_html_message(
            route=route,
            bot=context.bot,
            html_text=confirmation,
            disable_notification=True,
            reply_to_message_id=message.message_id,
        )
        confirmation_id = self._sent_message_id(confirmation_message[0]) if confirmation_message else None
        if confirmation_id is not None:
            self._record_message_binding(
                route=route,
                message_id=confirmation_id,
                jsonl_uuid=source_uuid,
                session_id=source_session_id,
                role="assistant",
            )

    async def handle_delete(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        """Handle deprecated /delete commands without removing topics or state."""
        if update.effective_user is None or update.effective_message is None:
            return
        if not self._is_authorized(update.effective_user.id):
            return

        route = self._route_for_message(update.effective_message)
        scope = "stop_tree" if len(context.args) == 1 and context.args[0].strip().lower() == "all" else "stop_branch"
        await self._send_system_message(
            route=route,
            bot=context.bot,
            text=f"/delete is deprecated and non-destructive; use /{scope} instead",
            disable_notification=True,
        )


_TELEGRAM_POLL_RETRY_DELAYS = (2.0, 4.0, 8.0, 16.0, 30.0)


class _TelegramPollingRetryExhaustedError(TelegramError):
    pass


class _TelegramPollingRequest(HTTPXRequest):
    def __init__(self) -> None:
        super().__init__(connection_pool_size=1)
        self.exhausted_error: TelegramError | None = None
        self.stopping = asyncio.Event()
        self.record_updates: Callable[[list[dict]], None] | None = None

    async def post(self, *args: Any, **kwargs: Any) -> Any:
        if self.exhausted_error is not None:
            raise _TelegramPollingRetryExhaustedError("Telegram polling retry budget exhausted")
        if self.stopping.is_set():
            # PTB's final offset acknowledgement must never enter a retry loop.
            return await super().post(*args, **kwargs)
        failures = conflicts = 0
        started = time.monotonic()
        while True:
            try:
                result = await super().post(*args, **kwargs)
                url = str(args[0] if args else kwargs.get("url", ""))
                if self.record_updates is not None and url.endswith("/getUpdates") and result:
                    # obs-145: on disk before the library moves its position.
                    try:
                        self.record_updates(result)
                    except core_door.DoorClosed as exc:
                        raise NetworkError(str(exc)) from exc  # retry with the same offset
                    except Exception as exc:
                        logger.error("[update_table] could not save updates error=%s", type(exc).__name__)
                        if _updates.delivering():
                            raise NetworkError("Telegram updates were not saved") from exc
            except BadRequest:
                raise
            except (Conflict, NetworkError) as exc:
                if self.stopping.is_set():
                    raise
                if isinstance(exc, Conflict):
                    # A second consumer is not a timeout. Preserve the existing
                    # bounded failover without charging stalls to its budget.
                    if conflicts == len(_TELEGRAM_POLL_RETRY_DELAYS):
                        self.exhausted_error = exc
                        raise _TelegramPollingRetryExhaustedError(
                            "Telegram polling conflict retry budget exhausted"
                        ) from exc
                    delay = _TELEGRAM_POLL_RETRY_DELAYS[conflicts]
                    conflicts += 1
                else:
                    delay = _TELEGRAM_POLL_RETRY_DELAYS[min(failures, len(_TELEGRAM_POLL_RETRY_DELAYS) - 1)]
                failures += 1
                logger.warning(
                    "[polling_retry] error=%s failures=%d conflicts=%d elapsed=%.1fs backoff=%.1fs",
                    type(exc).__name__, failures, conflicts, time.monotonic() - started, delay,
                )
                try:
                    await asyncio.wait_for(self.stopping.wait(), timeout=delay)
                except TimeoutError:
                    continue
                raise
            else:
                if failures:
                    logger.info("[polling_retry] recovered after %s retries", failures)
                return result


def create_telegram_app(config: OBSConfig) -> Application:
    """Create and configure a python-telegram-bot Application."""
    primary_token = config.telegram_primary_bot_token
    if not primary_token:
        raise ValueError("OBS_TELEGRAM_BOT_TOKEN or OBS_TELEGRAM_BOT_TOKENS is required")
    if not config.telegram_allowed_user_ids:
        raise ValueError(
            "OBS_TELEGRAM_ALLOWED_USERS is required (comma-separated Telegram user IDs). "
            "The bot will not start without an explicit allowlist."
        )

    bot = TelegramBot(config)
    polling_request = _TelegramPollingRequest()
    polling_request.record_updates = bot.record_updates
    app = (
        Application.builder()
        .token(primary_token)
        .get_updates_request(polling_request)
        .concurrent_updates(True)
        .build()
    )
    app.bot_data["obs_telegram_bot"] = bot
    app.bot_data["obs_polling_request"] = polling_request
    app.add_error_handler(bot.handle_application_error)
    app.add_handler(TypeHandler(Update, bot.screen_update), group=-100)
    app.add_handler(TypeHandler(Update, bot.settle_update), group=100)
    app.add_handler(MessageHandler(filters.COMMAND, bot.log_command_update), group=-1)
    app.add_handler(
        MessageHandler(
            filters.TEXT & filters.Regex(r"^/(?:tree-|tree-(?:ancestors|descendants|children))(?:@[A-Za-z0-9_]+)?(?:\s|$)"),
            bot.handle_tree_alias_command,
        )
    )
    app.add_handler(CommandHandler("help", bot.handle_help))
    app.add_handler(CommandHandler("priority", bot.handle_priority))
    app.add_handler(CommandHandler("clear", bot.handle_clear))
    app.add_handler(CommandHandler("new", bot.handle_new))
    app.add_handler(CommandHandler("new_group", bot.handle_new_group))
    app.add_handler(CommandHandler("new_bot", bot.handle_new_bot))
    app.add_handler(CommandHandler("unschedule", bot.handle_unschedule))
    app.add_handler(CommandHandler("stop", bot.handle_stop))
    app.add_handler(CommandHandler("stop_branch", bot.handle_stop_branch))
    app.add_handler(CommandHandler("stop_tree", bot.handle_stop_tree))
    app.add_handler(CommandHandler("maintenance_restart", bot.handle_restart))
    app.add_handler(CommandHandler("restart", bot.handle_restart))
    app.add_handler(CommandHandler("shutdown", bot.handle_shutdown))
    app.add_handler(CommandHandler("shutdown_autoresume", bot.handle_shutdown_autoresume))
    app.add_handler(CommandHandler("model", bot.handle_model))
    app.add_handler(CommandHandler("effort", bot.handle_effort))
    app.add_handler(CommandHandler("session", bot.handle_session))
    app.add_handler(CommandHandler("report", bot.handle_report))
    app.add_handler(CommandHandler("schedule", bot.handle_schedule))
    app.add_handler(CommandHandler("tree", bot.handle_tree))
    app.add_handler(CommandHandler("tree_descendants", bot.handle_tree_descendants))
    app.add_handler(CommandHandler("tree_children", bot.handle_tree_children))
    app.add_handler(CommandHandler("tree_ancestors", bot.handle_tree_ancestors))
    app.add_handler(CommandHandler("fork", bot.handle_fork))
    app.add_handler(CommandHandler("delete", bot.handle_delete))
    app.add_handler(
        MessageHandler(
            filters.TEXT & filters.Regex(_NEW_GROUP_ALIAS_PATTERN),
            bot.handle_new_group_alias,
        )
    )
    app.add_handler(
        MessageHandler(
            filters.TEXT & filters.Regex(_NEW_BOT_ALIAS_PATTERN),
            bot.handle_new_bot_alias,
        )
    )
    app.add_handler(MessageHandler(filters.COMMAND, bot.handle_unknown_command))
    app.add_handler(MessageHandler(filters.StatusUpdate.FORUM_TOPIC_CREATED, bot.handle_forum_topic_created))
    app.add_handler(MessageHandler(filters.StatusUpdate.FORUM_TOPIC_EDITED, bot.handle_forum_topic_edited))
    app.add_handler(MessageHandler(filters.StatusUpdate.NEW_CHAT_MEMBERS, bot.handle_new_chat_members))
    inbound_filter = (
        filters.TEXT
        | filters.CAPTION
        | filters.PHOTO
        | filters.VIDEO
        | filters.Document.ALL
        | filters.AUDIO
        | filters.VOICE
        | filters.VIDEO_NOTE
        | filters.ANIMATION
        | filters.ATTACHMENT
    ) & ~filters.COMMAND
    app.add_handler(MessageHandler(inbound_filter, bot.handle_message))
    return app


async def _set_bot_commands(app: Application) -> None:
    """Register bot commands with Telegram for menu auto-suggestion."""
    from telegram import BotCommand

    await app.bot.set_my_commands([
        BotCommand("help", "Show concise command usage"),
        BotCommand("priority", "Prioritize current work without starting a turn. Optional queue and target"),
        BotCommand("clear", "Clear this topic but keep its agent identity; use '/clear all' for the whole group"),
        BotCommand("new", "Reset this topic into a new trunk agent; optional: /new [emoji] [name]"),
        BotCommand("new_group", "Create a new forum supergroup and add the configured OBS bots"),
        BotCommand("new_bot", "Create a new Claudia sender bot through BotFather"),
        BotCommand("unschedule", "Remove schedules: topic, or branch|tree|all|chat; --include-protected"),
        BotCommand("stop", "Interrupt this topic; '/stop all' every tree, '/stop chat' this chat"),
        BotCommand("stop_branch", "Interrupt this agent and all recursive descendants"),
        BotCommand("stop_tree", "Interrupt the complete root team tree"),
        BotCommand("restart", "Restart OBS, auto-resuming mid-turn agents; '/restart plain' resumes nothing"),
        BotCommand("shutdown", "Stop OBS only; no running agents auto-resume at next startup"),
        BotCommand("shutdown_autoresume", "Stop OBS only; save running agents for auto-resume at next startup, without expiry"),
        BotCommand("model", "Select model before the first message of a new or cleared session"),
        BotCommand("effort", "Show or set effort: low, medium, high, xhigh, max, auto"),
        BotCommand("session", "Show agent, model, files, runtime and hooks"),
        BotCommand("report", "Save a debug case file for this message/topic"),
        BotCommand("schedule", "Not available here: ask an agent to schedule it"),
        BotCommand("tree", "Render the full agent tree for this team"),
        BotCommand("tree_descendants", "Render this agent and all descendants"),
        BotCommand("tree_children", "Render this agent and direct children"),
        BotCommand("tree_ancestors", "Render this agent and all ancestors"),
        BotCommand("fork", "Create a new topic from this head or replied message"),
    ])


async def _clear_secondary_bot_commands(config: OBSConfig) -> None:
    """Clear stale official command menus from secondary sender bots."""
    for token in config.telegram_sender_bot_tokens[1:]:
        try:
            await Bot(token=token).delete_my_commands()
        except Exception:
            logger.warning("Failed clearing commands on secondary sender bot", exc_info=True)


_TELEGRAM_RUNTIME_HEALTH_POLL_SECONDS = 0.5
_TELEGRAM_RUNTIME_RESTART_BASE_SECONDS = 1.0
_TELEGRAM_RUNTIME_RESTART_MAX_SECONDS = 30.0


async def _shutdown_telegram_runtime(*, app: Application, tg_bot: TelegramBot) -> None:
    """Best-effort shutdown for Telegram runtime resources."""
    polling_request = app.bot_data.get("obs_polling_request")
    if isinstance(polling_request, _TelegramPollingRequest):
        polling_request.stopping.set()
    try:
        updater = app.updater
        if updater is not None and updater.running:
            await updater.stop()
    except Exception:
        logger.warning("Telegram updater stop failed", exc_info=True)

    try:
        if app.running:
            await app.stop()
    except Exception:
        logger.warning("Telegram application stop failed", exc_info=True)

    try:
        await tg_bot.shutdown()
    except Exception:
        logger.warning("Telegram bot runtime shutdown failed", exc_info=True)

    try:
        await app.shutdown()
    except Exception:
        logger.warning("Telegram application shutdown failed", exc_info=True)


# Set once this process's first runtime reaches the resume step (see below).
_PROCESS_CRASH_RESUME_ATTEMPTED = False


async def _run_telegram_bot_once(config: OBSConfig, *, first_start: bool = True) -> None:
    """Run one Telegram runtime instance until cancellation or runtime failure."""
    app = create_telegram_app(config)
    tg_bot: TelegramBot = app.bot_data["obs_telegram_bot"]
    polling_error: asyncio.Queue[TelegramError] = asyncio.Queue(maxsize=1)

    def _record_polling_error(exc: TelegramError) -> None:
        logger.exception("Exception happened while polling for updates.", exc_info=exc)
        if isinstance(exc, Conflict) and polling_error.empty():
            polling_error.put_nowait(exc)

    logger.info("Starting Telegram bot...")
    try:
        await tg_bot.initialize_runtime()
        await app.initialize()
        await tg_bot._ensure_background_poller(app.bot)
        await _clear_secondary_bot_commands(config)
        await _set_bot_commands(app)
        await app.start()
        drop_pending_updates = (
            (os.environ.get("OBS_TELEGRAM_DROP_PENDING_UPDATES") or "").strip().lower()
            in {"1", "true", "yes", "on"}
        )
        await app.updater.start_polling(
            drop_pending_updates=drop_pending_updates,
            error_callback=_record_polling_error,
        )
        _install_maintenance_signal_handler(tg_bot)
        # Crash snapshot and orphan reaping belong to the FIRST runtime of this
        # process that gets this far, not to restart_count == 0: when Telegram is
        # unreachable at boot (power cut, Wi-Fi still down) the first runtime dies
        # in app.initialize() before reaching this point, and keying on
        # first_start skipped the previous process's snapshot forever while the
        # new writer overwrote it (2026-10-21 10:17Z power cut, vault-scg2). An
        # in-process restart after this point still must not replay this
        # process's own snapshot, so the flag is set before anything acts.
        global _PROCESS_CRASH_RESUME_ATTEMPTED
        resume_crash = not _PROCESS_CRASH_RESUME_ATTEMPTED
        _PROCESS_CRASH_RESUME_ATTEMPTED = True
        tg_bot.start_maintenance_resume(include_crash=resume_crash)
        if resume_crash:
            tg_bot.send_saved_updates_again(app)
        tg_bot.resume_pending_voice(app.bot)
        tg_bot.start_crash_snapshot_writer()
        if resume_crash:
            _start_orphan_cli_reaper()

        while True:
            await asyncio.sleep(_TELEGRAM_RUNTIME_HEALTH_POLL_SECONDS)
            updater_running = app.updater.running if app.updater is not None else False
            polling_request = app.bot_data.get("obs_polling_request")
            if isinstance(polling_request, _TelegramPollingRequest) and polling_request.exhausted_error is not None:
                raise _TelegramPollingRetryExhaustedError(
                    "Telegram polling retry budget exhausted"
                ) from polling_request.exhausted_error
            if not polling_error.empty():
                raise _TelegramPollingConflictError(
                    "Telegram polling conflict: another getUpdates consumer is active"
                ) from polling_error.get_nowait()
            if not app.running or not updater_running:
                raise RuntimeError(
                    "Telegram runtime stopped unexpectedly: "
                    f"app.running={app.running} updater.running={updater_running}"
                )
    finally:
        await _shutdown_telegram_runtime(app=app, tg_bot=tg_bot)


def _cli_hang_watchdog_seconds() -> float:
    """Seconds a turn's CLI may spin at full CPU without JSONL progress (0 = off)."""
    raw = (os.environ.get("OBS_CLI_HANG_WATCHDOG_SECONDS") or "").strip()
    try:
        return max(0.0, float(raw)) if raw else 900.0
    except ValueError:
        return 900.0


_RESTART_INTERRUPTED_ERROR = (
    "interrupted: OBS restarted while this agent was mid-turn and did not resume the turn; "
    "it is idle now, and a message wakes it to continue"
)


def _cli_stall_notify_seconds() -> float:
    """Seconds without JSONL progress before a child's parent is told it stalled (0 = off)."""
    raw = (os.environ.get("OBS_CLI_STALL_NOTIFY_SECONDS") or "").strip()
    try:
        return max(0.0, float(raw)) if raw else 1800.0
    except ValueError:
        return 1800.0


_REMEMBER_LIST_PATH = "Projects/Personal Projects/Vault System/Remember for Next Time.md"
_REMEMBER_LIST_MAX_CHARS = 8000  # about 2,000 tokens


def _remember_list_block(vault_path) -> str:
    """Daniel's "remember this" list for a chat's first message from him (vault-6l11l.3).

    Written into the saved first message, so it survives resume and is part of
    the cached prefix from the start. Same lines as register.py's task briefs.
    """
    try:
        text = (Path(vault_path) / _REMEMBER_LIST_PATH).read_text(encoding="utf-8")
    except (OSError, TypeError, ValueError):
        return ""
    lines = [re.sub(r"\s*%%src: ([^%]*)%%", r" (his words: \1)", line)
             for line in text.splitlines() if line.startswith("- ") and "%%src:" in line]
    if not lines:
        return ""
    head = ('<remember-list source="' + _REMEMBER_LIST_PATH + '">\n'
            'What Daniel asked agents to remember ("you" is Daniel; apply what fits this chat, ignore the rest):\n')
    body, used = [], len(head)
    for line in lines:
        if used + len(line) + 1 > _REMEMBER_LIST_MAX_CHARS:
            body.append("- (list cut here; the rest is in the note)")
            break
        body.append(line)
        used += len(line) + 1
    # Inside a system-note: tools that read his words (autoreg, transcript-quote)
    # already skip OBS's notes, so the list is never quoted as something he said.
    return "<system-note>\n" + head + "\n".join(body) + "\n</remember-list>\n</system-note>"


def _read_proc_rchar(pid: int) -> int | None:
    """Bytes one process has read so far (sockets, pipes and files), or None."""
    try:
        for line in Path(f"/proc/{pid}/io").read_text().splitlines():
            if line.startswith("rchar:"):
                return int(line.split(":", 1)[1])
    except (OSError, ValueError):
        pass
    return None


def _read_proc_cpu_seconds(pid: int) -> float | None:
    """User+system CPU seconds of one process (not its children), or None."""
    try:
        raw = Path(f"/proc/{pid}/stat").read_text()
        fields = raw[raw.rindex(")") + 2:].split()
        return (int(fields[11]) + int(fields[12])) / os.sysconf("SC_CLK_TCK")
    except (OSError, ValueError, IndexError):
        return None


def _stop_kill_grace_seconds() -> float:
    """Seconds a stopped turn may keep running before its CLI is killed (0 = never)."""
    raw = (os.environ.get("OBS_STOP_KILL_GRACE_SECONDS") or "").strip()
    try:
        return max(0.0, float(raw)) if raw else 30.0
    except ValueError:
        return 30.0


_orphan_reaper_tasks: set[asyncio.Task] = set()


def _start_orphan_cli_reaper() -> None:
    """Kill Claude CLIs orphaned by a previous daemon (vault-u3b.66), off the event loop."""
    if (os.environ.get("OBS_ORPHAN_CLI_REAP") or "").strip().lower() in {"0", "false", "no", "off"}:
        return

    async def _reap() -> None:
        try:
            pids = await asyncio.to_thread(_maint.reap_orphaned_agent_clis, own_pgid=os.getpgrp())
        except Exception:
            logger.warning("[orphan_reaper] failed", exc_info=True)
            return
        if pids:
            logger.warning("[orphan_reaper] terminated orphaned Claude CLIs pids=%s", pids)
        else:
            logger.info("[orphan_reaper] no orphaned Claude CLIs")

    task = asyncio.create_task(_reap())
    _orphan_reaper_tasks.add(task)
    task.add_done_callback(_orphan_reaper_tasks.discard)


def _install_kill_switch_sigterm_handler(tg_bot: "TelegramBot") -> None:
    """SIGTERM = kill switch: discard the crash snapshot, then die as before (143).

    ``supervisorctl stop|restart``, a plain restart and the group SIGTERM of a
    maintenance restart all arrive here, so none of them resumes the crash
    snapshot. A Python-level handler (not loop.add_signal_handler) runs at the
    next bytecode boundary even when the event loop is saturated. Crashes (OOM
    SIGKILL, watchdog SIGKILL fallback, unhandled exit) never run it.
    """

    def _handler(signum, frame):  # noqa: ARG001
        try:
            discarded = tg_bot.discard_crash_snapshot_for_kill_switch()
            os.write(2, f"[crash_resume] SIGTERM: kill switch, crash snapshot discarded={discarded}\n".encode())
        except Exception:
            pass
        signal.signal(signal.SIGTERM, signal.SIG_DFL)
        os.kill(os.getpid(), signal.SIGTERM)

    try:
        signal.signal(signal.SIGTERM, _handler)
    except (ValueError, OSError):
        logger.warning("Kill-switch SIGTERM handler unavailable", exc_info=True)


def _install_maintenance_signal_handler(tg_bot: "TelegramBot") -> None:
    """SIGUSR1 = maintenance restart (``python -m obs_agent.maintenance_restart``); SIGTERM = kill switch."""
    _install_kill_switch_sigterm_handler(tg_bot)
    try:
        loop = asyncio.get_running_loop()
        loop.add_signal_handler(
            _maint.MAINTENANCE_SIGNAL,
            lambda: asyncio.ensure_future(
                tg_bot.request_maintenance_restart(source="signal:SIGUSR1")
            ),
        )
    except (NotImplementedError, RuntimeError, ValueError):
        logger.warning("Maintenance-restart signal handler unavailable", exc_info=True)


def _is_fatal_telegram_runtime_error(exc: Exception) -> bool:
    """Errors that should fail fast rather than trigger restart loops."""
    return isinstance(exc, (ValueError, _TelegramPollingConflictError, _TelegramPollingRetryExhaustedError))


async def run_telegram_bot(config: OBSConfig) -> None:
    """Start Telegram bot with runtime supervision and bounded backoff restart."""
    # Outage age is measured to this process's start, not to the moment the
    # first Telegram runtime reaches the resume step (vault-9tij).
    _maint.set_process_started_at(time.time())
    restart_count = 0
    while True:
        try:
            await _run_telegram_bot_once(config, first_start=restart_count == 0)
            logger.warning("Telegram runtime exited unexpectedly; scheduling restart")
        except KeyboardInterrupt:
            logger.info("Telegram runtime interrupted; exiting")
            return
        except asyncio.CancelledError:
            logger.info("Telegram runtime cancelled; exiting")
            raise
        except Exception as exc:
            if _is_fatal_telegram_runtime_error(exc):
                raise
            logger.exception("Telegram runtime crashed; scheduling restart")

        restart_count += 1
        delay_seconds = min(
            _TELEGRAM_RUNTIME_RESTART_MAX_SECONDS,
            _TELEGRAM_RUNTIME_RESTART_BASE_SECONDS * (2 ** min(restart_count - 1, 5)),
        )
        logger.warning(
            "Restarting Telegram runtime in %.1fs (attempt=%d)",
            delay_seconds,
            restart_count,
        )
        await asyncio.sleep(delay_seconds)
