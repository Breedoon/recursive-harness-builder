"""ConversationRunner: core orchestration loop extracted from daemon.py.

Manages the query -> receive -> continuation -> background-fork-wait cycle.
Yields RunnerEvent objects that platform adapters (HTTP/SSE, Telegram, etc.)
can consume and render in their own format.

See daemon.py for the original inline implementation.
"""

from __future__ import annotations

# CACHE-PREFIX WARNING: queued notifications/continuations must append to
# the same JSONL-visible history, not splice runtime-only content into its past.
# A break is silent: no error, the API just re-bills the whole conversation.
# Live check: scripts/cache_regression.py queued_midturn queued_resume (docs/cache-proxy-safety.md).

import asyncio
import hashlib
import json
import re
import urllib.request
from pathlib import Path
import logging
from dataclasses import dataclass
from typing import TYPE_CHECKING, AsyncIterator

from claude_agent_sdk import (
    CLIConnectionError,
    CLIJSONDecodeError,
    CLINotFoundError,
    ProcessError,
    TextBlock,
    ThinkingBlock,
    ToolUseBlock,
)

from obs_agent import inbox_notice
from obs_agent.events import StatusEvent, summarize_tool_use
from obs_agent.hooks import DEFAULT_COMPACTION_HANDOFF_PROMPT, HookState
from obs_agent.metrics import log_result
from obs_agent.queueing import QueuedMessage, coerce_queued_message, first_routing_group, queued_texts
from obs_agent.session import SessionConnectStopped, SessionManager

if TYPE_CHECKING:
    from obs_agent.config import OBSConfig

LOADED_SOURCE_SHA256 = hashlib.sha256(Path(__file__).read_bytes()).hexdigest()
logger = logging.getLogger("obs_agent.runner")

_RECOVERY_PROMPT = (
    "Resume the interrupted response only. "
    "Do not treat this as a new user message or as part of the conversation history."
)
# Local-model backend failures (bead obs-8, 2026-10-18). When a local model's
# backend dies mid-turn the CLI ends the turn with a synthetic "API Error: ..."
# message and the agent sits idle until someone writes to it. For local-* models
# OBS instead waits until the backend is healthy again (the Spark proxy's /health
# carries the watchdog's verdict) and resumes the turn itself, a bounded number
# of times. Hosted models are unchanged (their limits have their own handling).
_LOCAL_RESUME_MAX = 3
_LOCAL_RESUME_WAIT_SECONDS = 3600.0
_LOCAL_RESUME_POLL_SECONDS = 30.0
_LOCAL_RESUME_MIN_DELAY_SECONDS = 60.0
_LOCAL_RESUME_PROMPT = (
    "The local model backend failed during your last step ({error}). It is available "
    "again. Continue the task from where you left off; do not repeat completed tool calls."
)
_LOCAL_TRANSIENT_ERROR_RE = re.compile(
    r"overloaded|\b5\d\d\b|socket connection was closed|unable to connect|connection (?:error|refused|reset)"
    r"|econn|timed? ?out|failed to parse json|local upstream|proxy upstream|fetch failed|terminated",
    re.IGNORECASE,
)
_LOCAL_PERMANENT_ERROR_RE = re.compile(
    r"prompt is too long|context (?:window|length)|invalid_request|authentication|permission|\b40[0134]\b",
    re.IGNORECASE,
)


def _is_transient_local_error(text: str | None) -> bool:
    if not text:
        return False
    return bool(_LOCAL_TRANSIENT_ERROR_RE.search(text)) and not _LOCAL_PERMANENT_ERROR_RE.search(text)


_SILENT_RESPONSE_PROMPT = (
    "Your previous turn ended without any visible assistant text. "
    "Answer the previous user request now. Do not say that you produced an empty response."
)


# ---------------------------------------------------------------------------
# Runner event types
# ---------------------------------------------------------------------------

@dataclass
class TextEvent:
    """A chunk of text from one SDK message; ``role`` is that message's role.

    User-role blocks (skill texts, compaction summaries, delivered messages)
    are shown like any other text but are not an agent's answer, so a parent's
    task notice leaves them out (telegram ``captured_text_parts``).
    """
    text: str
    role: str | None = None
    msg_seq: int = 0  # which SDK message of this stream the block came from


@dataclass
class TurnEndEvent:
    """Signals that one SDK assistant message has fully streamed."""

    jsonl_uuid: str | None = None
    message_role: str | None = None
    has_text: bool = False
    is_error: bool = False
    error_text: str | None = None
    error_key: str | None = None


@dataclass
class ResponseEndEvent:
    """One submitted prompt has finished, before any queued continuation."""


@dataclass
class DoneEvent:
    """Signals the end of the response stream."""
    pass


RunnerEvent = TextEvent | StatusEvent | TurnEndEvent | ResponseEndEvent | DoneEvent


class SilentResponseError(RuntimeError):
    """Raised when Claude Code completes a turn without visible assistant text."""


# ---------------------------------------------------------------------------
# Error classification
# ---------------------------------------------------------------------------

_QUEUED_MARKER = "[Queued message from user]"


def _queued_line(text: str) -> str:
    """One queued item, prefixed with the queue marker (ops-1078).

    The marker inside the item's own text is defanged: an inbox preview or task
    result that quoted it would otherwise read, in the transcript, as a separate
    message of the principal's, and the vault's freeze and grant checks
    (daniel_words.his_words) split on it.
    """
    return f"{_QUEUED_MARKER}: " + str(text).replace(_QUEUED_MARKER, "[Queued message from user (quoted)]")


def _is_recoverable(exc: BaseException) -> bool:
    """Classify whether an error is recoverable via session reconnect.

    Almost everything is recoverable: even when the CLI process dies
    (ProcessError), a new client with ``resume=session_id`` starts a fresh
    process that loads conversation history from disk.

    The only truly unrecoverable case is ``CLINotFoundError`` — the ``claude``
    binary isn't installed, so no reconnect can succeed.
    """
    from obs_agent.agy_client import AgyError

    if isinstance(exc, (CLINotFoundError, AgyError, SessionConnectStopped)):
        return False
    return True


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


def _message_role(message) -> str | None:
    role = getattr(message, "role", None)
    if isinstance(role, str) and role:
        return role

    type_name = type(message).__name__
    if type_name == "AssistantMessage":
        return "assistant"
    if type_name == "UserMessage":
        return "user"
    if type_name == "SystemMessage":
        return "system"
    return None


def _error_message_text(message, text_parts: list[str]) -> str | None:
    text = "\n".join(part for part in text_parts if part).strip()
    if type(message).__name__ == "AgyResultMessage" and getattr(message, "is_error", False):
        return str(getattr(message, "result", None) or "Antigravity request failed")
    if getattr(message, "isApiErrorMessage", False) is True:
        if text:
            return text
        error = getattr(message, "error", None)
        if isinstance(error, str) and error.strip():
            return error.strip()
        return "API error"
    error = getattr(message, "error", None)
    if isinstance(error, str) and error:
        return text or error.strip()
    if text == "Prompt is too long":
        return text
    return None


def _is_error_message(message, text_parts: list[str]) -> bool:
    return _error_message_text(message, text_parts) is not None


def _is_result_message(message) -> bool:
    num_turns = getattr(message, "num_turns", None)
    total_cost = getattr(message, "total_cost_usd", None)
    return isinstance(num_turns, int) and (
        isinstance(total_cost, (int, float)) or type(message).__name__ == "AgyResultMessage"
    )


def _init_session_id(message) -> str | None:
    """Session id from the CLI's ``system``/``init`` message (vault-1i53).

    Claude Code emits ``system/init`` at the start of every query, before its
    first API call. The SDK parses it into ``SystemMessage(subtype, data)``,
    which keeps the id only in ``data``; the messages that carry
    ``session_id`` as an attribute (``ResultMessage``, ``StreamEvent``) arrive
    at the end of the turn or only with partial messages enabled. Reading init
    makes a fresh session's id known within a second of its first turn
    starting instead of when that turn ends.
    """
    if _message_role(message) != "system" or getattr(message, "subtype", None) != "init":
        return None
    data = getattr(message, "data", None)
    if not isinstance(data, dict):
        return None
    session_id = data.get("session_id")
    if isinstance(session_id, str) and session_id.strip():
        return session_id.strip()
    return None


def _usage_signal(usage: dict) -> int:
    total = 0
    for key in (
        "input_tokens",
        "output_tokens",
        "cache_creation_input_tokens",
        "cache_read_input_tokens",
    ):
        value = usage.get(key)
        if isinstance(value, int):
            total += max(0, value)
    return total


def _system_message_to_status_event(message) -> StatusEvent | None:
    """Convert selected SystemMessage subtypes into visible status events."""
    subtype = getattr(message, "subtype", None)
    if not isinstance(subtype, str) or not subtype:
        return None
    recognized_exact = {"task_started", "task_progress", "task_notification"}
    if subtype not in recognized_exact and not subtype.startswith("task_"):
        return None
    data = getattr(message, "data", None)
    payload = data if isinstance(data, dict) else {}
    lines: list[str] = []
    task_id = str(payload.get("task_id") or "").strip()
    if task_id:
        lines.append(f"task_id: {task_id}")
    description = str(payload.get("description") or "").strip()
    if description:
        lines.append(f"description: {description}")

    if subtype == "task_progress":
        last_tool_name = str(payload.get("last_tool_name") or "").strip()
        usage = payload.get("usage")
        if last_tool_name:
            lines.append(f"last_tool: {last_tool_name}")
        if isinstance(usage, dict):
            tool_uses = usage.get("tool_uses")
            total_tokens = usage.get("total_tokens")
            duration_ms = usage.get("duration_ms")
            usage_bits: list[str] = []
            if tool_uses is not None:
                usage_bits.append(f"tool_uses={tool_uses}")
            if total_tokens is not None:
                usage_bits.append(f"total_tokens={total_tokens}")
            if duration_ms is not None:
                usage_bits.append(f"duration_ms={duration_ms}")
            if usage_bits:
                lines.append("usage: " + " ".join(usage_bits))

    if subtype == "task_notification":
        status = str(payload.get("status") or "").strip()
        summary = str(payload.get("summary") or "").strip()
        if status:
            lines.append(f"status: {status}")
        if summary:
            lines.append(summary)
    elif subtype not in {"task_started", "task_progress"}:
        status = str(payload.get("status") or "").strip()
        summary = str(payload.get("summary") or "").strip()
        if status:
            lines.append(f"status: {status}")
        if summary:
            lines.append(summary)
        usage = payload.get("usage")
        if isinstance(usage, dict):
            usage_bits: list[str] = []
            tool_uses = usage.get("tool_uses")
            total_tokens = usage.get("total_tokens")
            duration_ms = usage.get("duration_ms")
            if tool_uses is not None:
                usage_bits.append(f"tool_uses={tool_uses}")
            if total_tokens is not None:
                usage_bits.append(f"total_tokens={total_tokens}")
            if duration_ms is not None:
                usage_bits.append(f"duration_ms={duration_ms}")
            if usage_bits:
                lines.append("usage: " + " ".join(usage_bits))

    return StatusEvent(
        type="notification",
        summary=f"notification: {subtype}",
        messages=lines or None,
    )


# ---------------------------------------------------------------------------
# ConversationRunner
# ---------------------------------------------------------------------------

class ConversationRunner:
    """Drives a single conversation turn through the SDK.

    Usage::

        runner = ConversationRunner(session_mgr, hook_state, config)
        async for event in runner.run("Hello"):
            if isinstance(event, TextEvent):
                print(event.text, end="")
            elif isinstance(event, StatusEvent):
                show_status(event)
            elif isinstance(event, DoneEvent):
                break
    """

    def __init__(
        self,
        session_manager: SessionManager,
        hook_state: HookState,
        config: OBSConfig,
        *,
        pending_messages: list[QueuedMessage | str] | None = None,
        direct_human: bool = False,
        spark_night_role: str | None = None,
        record_submission=None,
        reconcile_submission=None,
        inbox_owners=(),
    ) -> None:
        self._notices = inbox_notice.Expander(inbox_owners)  # obs-145
        self._direct_human = direct_human
        self._spark_night_role = spark_night_role
        self._record_submission = record_submission
        self._reconcile_submission = reconcile_submission
        self._native_submission = None
        self._session_mgr = session_manager
        self._hook_state = hook_state
        self._config = config
        self._pending_messages = [
            coerce_queued_message(message)
            for message in pending_messages or []
        ]
        self._client = None  # set during run()
        self._last_message = None  # tracks last SDK message for metrics
        self._last_result_message = None  # latest ResultMessage-like payload
        self._last_assistant_usage: dict | None = None  # latest assistant step usage
        self._last_assistant_uuid: str | None = None
        self._msg_seq = 0  # monotonic across every stream of this runner (TextEvent.msg_seq)

    def _refresh_last_result_data(self) -> None:
        """Refresh hook_state.last_result_data from the latest SDK result-like message."""
        result_msg = self._last_result_message or self._last_message
        if result_msg is None:
            return
        self._hook_state.last_result_data = {
            "session_id": getattr(result_msg, "session_id", None),
            "num_turns": getattr(result_msg, "num_turns", None),
            "total_cost_usd": getattr(result_msg, "total_cost_usd", None),
            "duration_ms": getattr(result_msg, "duration_ms", None),
            "usage": None,
        }
        usage = self._last_assistant_usage
        if not isinstance(usage, dict):
            usage = getattr(result_msg, "usage", None)
        if isinstance(usage, dict):
            self._hook_state.last_result_data["usage"] = {
                "input_tokens": usage.get("input_tokens"),
                "output_tokens": usage.get("output_tokens"),
                "cache_creation_input_tokens": usage.get("cache_creation_input_tokens"),
                "cache_read_input_tokens": usage.get("cache_read_input_tokens"),
            }

    def _sync_session_id_from_client(self) -> None:
        if self._client is None:
            return
        session_id = getattr(self._client, "session_id", None)
        if isinstance(session_id, str) and session_id:
            self._session_mgr.set_session_id(session_id)

    @property
    def remaining_pending(self) -> list[QueuedMessage]:
        """Messages left in the queue after run() completes (for next turn)."""
        return self._pending_messages

    # ------------------------------------------------------------------
    # Streaming helpers
    # ------------------------------------------------------------------

    async def _stream_response(self) -> AsyncIterator[RunnerEvent]:
        """Stream one SDK response from ``self._client``, yielding events.

        Updates ``self._last_message`` for each message received.
        """
        async for message in self._client.receive_response():
            self._last_message = message
            self._msg_seq += 1
            msg_seq = self._msg_seq
            raw_uuid = getattr(message, "_raw_uuid", None)
            message_role = _message_role(message)
            has_text = False
            text_parts: list[str] = []
            if _is_result_message(message):
                self._last_result_message = message
            if hasattr(message, "session_id") and message.session_id:
                self._session_mgr.set_session_id(message.session_id)
            else:
                init_session_id = _init_session_id(message)
                if init_session_id:
                    if init_session_id != self._session_mgr.session_id:
                        logger.info(
                            "[session_init] session_id=%s previous=%s",
                            init_session_id,
                            self._session_mgr.session_id,
                        )
                    self._session_mgr.set_session_id(init_session_id)
            if message_role == "assistant" and isinstance(raw_uuid, str) and raw_uuid:
                self._last_assistant_uuid = raw_uuid
            if (_is_result_message(message) and getattr(message, "subtype", None) == "success"
                    and not getattr(message, "is_error", False) and self._session_mgr.session_id
                    # A soft queue boundary ends the CLI turn after a tool result,
                    # not an answer: the last assistant row is a tool call.
                    and not self._hook_state.soft_queue_boundary):
                from obs_agent.jsonl_replay import record_terminal_completion
                record_terminal_completion(session_id=self._session_mgr.session_id,
                                           cwd=self._config.vault_path,
                                           target_uuid=self._last_assistant_uuid,
                                           observer="obs_runner", observer_source_sha256=LOADED_SOURCE_SHA256)
            if hasattr(message, "content") and isinstance(message.content, list):
                usage = getattr(message, "usage", None)
                if message.content and isinstance(usage, dict):
                    if (
                        self._last_assistant_usage is None
                        or _usage_signal(usage) > 0
                    ):
                        self._last_assistant_usage = usage
                for block in message.content:
                    if isinstance(block, ToolUseBlock):
                        tool_name = getattr(block, "name", "")
                        tool_input = getattr(block, "input", {}) or {}
                        yield StatusEvent(
                            type="tool_use",
                            summary=summarize_tool_use(tool_name, tool_input),
                        )
                    elif isinstance(block, ThinkingBlock):
                        thinking_text = getattr(block, "thinking", "") or ""
                        thinking_text = thinking_text.strip()
                        yield StatusEvent(
                            type="thinking",
                            summary=thinking_text or "thinking...",
                        )
                    elif isinstance(block, TextBlock):
                        if self._hook_state.compaction_intercepted:
                            # Residue of the interrupted (about-to-compact)
                            # turn, e.g. "[Request interrupted by user]".
                            continue
                        has_text = True
                        text_parts.append(block.text)
                        yield TextEvent(text=block.text, role=message_role, msg_seq=msg_seq)

            system_status = _system_message_to_status_event(message)
            if system_status is not None:
                yield system_status

            error_text = _error_message_text(message, text_parts)
            if (message_role == "assistant" and not error_text
                    and getattr(message, "model", None) != "<synthetic>"
                    and getattr(self, "_notices", None) is not None):
                await self._notices.answered(self._hook_state)

            if error_text and self._hook_state.compaction_intercepted:
                error_text = None
            if error_text and not has_text:
                has_text = True
                yield TextEvent(text=error_text)

            # Drain status_queue after each message
            while not self._hook_state.status_queue.empty():
                try:
                    yield self._hook_state.status_queue.get_nowait()
                except asyncio.QueueEmpty:
                    break

            yield TurnEndEvent(
                jsonl_uuid=raw_uuid if isinstance(raw_uuid, str) and raw_uuid else None,
                message_role=message_role,
                has_text=has_text,
                is_error=error_text is not None,
                error_text=error_text,
            )

    async def _submit_recovery(self, fallback: str) -> None:
        """The old client has disconnected. Only retry a proven missing native row."""
        attempt = self._native_submission
        if attempt and self._reconcile_submission:
            sid, row, keys, prompt, items = attempt
            if sid and sid == self._session_mgr.session_id:
                absent = self._reconcile_submission(keys, sid)
                if all((key, row) in absent for key in keys):
                    # One SDK user envelope, possibly containing several callbacks.
                    # Its first write has no complete row. Give this retry a new
                    # receipt UUID, preserving all queue metadata and input order.
                    await self._submit(prompt, items)
                    return
        await self._submit(fallback)

    async def _stream_or_reconnect(
        self, retry_prompt: str,
    ) -> AsyncIterator[RunnerEvent]:
        """Stream response; on recoverable error reconnect and re-stream.

        On unrecoverable errors (e.g. ``CLINotFoundError``) the exception
        propagates immediately.  On recoverable errors we reconnect via
        ``SessionManager.reconnect()`` (preserves session_id), send
        *retry_prompt* and stream again.  If reconnect fails (e.g. no
        session_id yet), falls back to a fresh session via disconnect +
        get_client.  If the retry also fails the exception propagates.
        """
        saw_answer = False
        try:
            async for event in self._stream_response():
                if isinstance(event, TextEvent) and event.text.strip():
                    saw_answer = True
                yield event
            if self._native_submission and not saw_answer and self._last_result_message is None:
                # The SDK can also end iteration at EOF without a ProcessError.
                raise ConnectionError("Native response ended before the result")
        except Exception as exc:
            if self._hook_state.compaction_intercepted:
                # The interrupted about-to-compact turn ended abnormally. Do not
                # resend on a compaction-enabled process: the caller resumes the
                # session with auto-compaction disabled (_run_compaction_handoff).
                logger.warning("Stream ended after compaction interception: %s", exc)
                return
            if self._hook_state.stop_requested_at is not None:
                # The user/parent stopped this turn and the CLI then exited
                # (possibly killed by the stop escalation). Do not reconnect
                # and "resume the interrupted response" (vault-u3b.65).
                logger.warning("Stream ended after a stop request; not reconnecting: %s", exc)
                return
            if not _is_recoverable(exc):
                raise
            logger.warning("Stream error, attempting reconnect: %s", exc)
            try:
                self._client = await self._session_mgr.reconnect()
            except SessionConnectStopped:
                raise
            except Exception:
                logger.warning(
                    "Reconnect failed (no session_id?), falling back to fresh session",
                    exc_info=True,
                )
                await self._session_mgr.disconnect()
                try:
                    self._client = await self._session_mgr.get_client()
                except SessionConnectStopped:
                    raise
                except Exception:
                    logger.error("Fresh session also failed", exc_info=True)
                    raise exc from None
            if (self._hook_state.stop_requested_at is not None
                    or (self._native_submission and not self._queue_delivery_enabled())):
                return
            await self._submit_recovery(f"(System: {retry_prompt})")
            self._sync_session_id_from_client()
            async for event in self._stream_response():
                yield event

    async def _query_or_reconnect(self, prompt: str, items: list[QueuedMessage]) -> bool:
        """Hand off queued input, rechecking pause after reconnect awaits."""
        if not self._queue_delivery_enabled():
            return False
        try:
            await self._submit(prompt, items)
            self._sync_session_id_from_client()
        except Exception as exc:
            if not _is_recoverable(exc):
                raise
            logger.warning("Error sending query, attempting reconnect: %s", exc)
            try:
                self._client = await self._session_mgr.reconnect()
            except SessionConnectStopped:
                raise
            except Exception:
                logger.warning(
                    "Reconnect failed (no session_id?), falling back to fresh session",
                    exc_info=True,
                )
                await self._session_mgr.disconnect()
                try:
                    self._client = await self._session_mgr.get_client()
                except SessionConnectStopped:
                    raise
                except Exception:
                    logger.error("Fresh session also failed", exc_info=True)
                    raise exc from None
            if not self._queue_delivery_enabled():
                return False
            await self._submit(prompt, items)
            self._sync_session_id_from_client()
        return True

    async def _retry_after_silent_response(self, original_prompt: str) -> str:
        """Reconnect after an SDK result with no visible assistant text.

        If JSONL health can identify an unsafe tail, fork back to the last
        complete assistant response and resend the original user prompt. If no
        unsafe tail is visible, keep the same session and send a system nudge
        so Claude Code answers the already-recorded user request.
        """
        recovered = await self._session_mgr.recover_poisoned_session_if_needed()
        if recovered is None:
            await self._session_mgr.soft_reset()
            retry_query = f"(System: {_SILENT_RESPONSE_PROMPT})"
        else:
            retry_query = original_prompt
        self._client = await self._session_mgr.get_client()
        self._sync_session_id_from_client()
        if self._hook_state.stop_requested_at is not None:
            return "stopped"
        if recovered is None:
            await self._submit_recovery(retry_query)
        else:
            await self._submit(retry_query)
        self._sync_session_id_from_client()
        return "forked" if recovered is not None else "reconnected"

    def _local_backend_health_url(self) -> str | None:
        from obs_agent.config import resolve_model_context
        from obs_agent.spark import is_spark_model, spark_base_url

        try:
            model = resolve_model_context(self._session_mgr.effective_model).model
        except Exception:
            return None
        if not model.lower().startswith("local-"):
            return None
        if is_spark_model(model):
            return spark_base_url() + "/health"
        port = getattr(self._config, "cache_proxy_port", None)
        return f"http://127.0.0.1:{port}/health" if port else ""

    async def _wait_for_local_backend(self, url: str) -> bool:
        """Wait until the local route reports a healthy upstream (bounded)."""
        def probe() -> bool | None:
            try:
                with urllib.request.urlopen(url, timeout=10) as resp:
                    doc = json.loads(resp.read())
            except Exception:
                return False
            verdict = doc.get("local_upstream") if isinstance(doc, dict) else None
            if isinstance(verdict, dict) and verdict.get("state") != "unknown":
                return verdict.get("state") == "healthy"
            return None          # no watchdog verdict on this route: reachable is all we know

        await asyncio.sleep(_LOCAL_RESUME_MIN_DELAY_SECONDS)
        loop = asyncio.get_running_loop()
        deadline = loop.time() + _LOCAL_RESUME_WAIT_SECONDS
        while True:
            if self._hook_state.stop_requested_at is not None or not self._queue_delivery_enabled():
                return False
            ok = await asyncio.to_thread(probe) if url else None
            if ok is None or ok:
                return True
            if loop.time() >= deadline:
                return False
            await asyncio.sleep(_LOCAL_RESUME_POLL_SECONDS)

    async def _stream_with_silent_recovery(
        self,
        *,
        original_prompt: str,
        retry_prompt: str,
        stage: str,
    ) -> AsyncIterator[RunnerEvent]:
        """Stream a response; resume local-model turns that end in a backend error."""
        prompt = original_prompt
        resumes = 0
        while True:
            last_error: str | None = None
            async for event in self._stream_with_silent_recovery_once(
                original_prompt=prompt, retry_prompt=retry_prompt, stage=stage,
            ):
                if isinstance(event, TurnEndEvent):
                    last_error = event.error_text if event.is_error else None
                elif isinstance(event, TextEvent) and event.text.strip():
                    text = event.text.strip()
                    last_error = text if text.startswith("API Error") else None
                yield event
            if (
                resumes >= _LOCAL_RESUME_MAX
                or not _is_transient_local_error(last_error)
                or self._hook_state.stop_requested_at is not None
                or self._hook_state.compaction_intercepted
                or not self._queue_delivery_enabled()
            ):
                return
            url = self._local_backend_health_url()
            if url is None:
                return
            resumes += 1
            logger.warning(
                "Local backend error ended %s (%s); waiting for recovery, resume %d/%d",
                stage, last_error, resumes, _LOCAL_RESUME_MAX,
            )
            yield StatusEvent(
                type="notification",
                summary=(f"local model backend error; waiting for it to recover, then "
                         f"resuming ({resumes}/{_LOCAL_RESUME_MAX})"),
            )
            if not await self._wait_for_local_backend(url):
                logger.warning("Local backend did not recover in time; leaving the turn ended")
                return
            prompt = f"(System: {_LOCAL_RESUME_PROMPT.format(error=(last_error or '')[:300])})"
            try:
                await self._submit(prompt)
            except Exception as exc:
                if not _is_recoverable(exc):
                    raise
                self._client = await self._session_mgr.reconnect()
                await self._submit(prompt)
            self._sync_session_id_from_client()

    async def _stream_with_silent_recovery_once(
        self,
        *,
        original_prompt: str,
        retry_prompt: str,
        stage: str,
    ) -> AsyncIterator[RunnerEvent]:
        """Stream a response and retry once if Claude Code silently completes."""
        for attempt in range(2):
            self._last_message = None
            self._last_result_message = None
            self._last_assistant_usage = None
            saw_visible_text = False
            saw_status_event = False
            async for event in self._stream_or_reconnect(retry_prompt):
                if isinstance(event, TextEvent) and event.text.strip():
                    saw_visible_text = True
                elif isinstance(event, StatusEvent):
                    saw_status_event = True
                yield event

            if self._hook_state.compaction_intercepted:
                async for event in self._run_compaction_handoff():
                    yield event
                return

            if self._hook_state.stop_requested_at is not None:
                return  # stopped turn: no silent-response recovery either

            result = self._last_result_message
            if (self._hook_state.soft_queue_boundary and getattr(result, "subtype", None) == "success"
                    and not getattr(result, "is_error", False)):
                return  # ended at a tool boundary for queued input; the runner continues
            self._hook_state.soft_queue_boundary = False

            silent_completion = self._last_result_message is not None or not saw_status_event
            if saw_visible_text or not silent_completion:
                return

            api_error_text = self._session_mgr.latest_jsonl_api_error_text()
            if api_error_text:
                logger.warning(
                    "Claude Code completed %s with JSONL API error tail: %s",
                    stage,
                    api_error_text,
                )
                yield TextEvent(text=api_error_text)
                return

            if attempt >= 1:
                raise SilentResponseError(
                    f"Claude Code completed {stage} without visible assistant text"
                )

            logger.warning(
                "Claude Code completed %s without visible assistant text; attempting recovery",
                stage,
            )
            recovery_mode = await self._retry_after_silent_response(original_prompt)
            if recovery_mode == "stopped":
                return
            logger.warning(
                "Retrying %s after silent response via %s recovery",
                stage,
                recovery_mode,
            )

    async def _run_compaction_handoff(self) -> AsyncIterator[RunnerEvent]:
        """Resume an intercepted session with auto-compaction off and ask for a handoff.

        The PreCompact handoff policy interrupted this CLI process before it
        summarized (hooks._make_pre_compact_callback). A running CLI cannot have
        DISABLE_AUTO_COMPACT added and re-fires compaction on its next query
        (E3 trial interrupt-same1), so end that process and resume the SAME
        session id in a new process with auto-compaction disabled (sticky for
        this session id), then send the handoff prompt as a persisted query.
        """
        state = self._hook_state
        prompt = state.compaction_handoff_prompt or DEFAULT_COMPACTION_HANDOFF_PROMPT
        info = dict(state.compaction_intercept_info or {})
        state.compaction_intercepted = False
        state.compaction_handoff_prompt = None
        state.compaction_intercept_info = None
        self._session_mgr.activate_compaction_handoff()
        logger.warning(
            "Compaction handoff: resuming session_id=%s without auto-compaction (trigger=%s)",
            self._session_mgr.session_id,
            info.get("trigger"),
        )
        yield StatusEvent(
            type="notification",
            summary="compaction intercepted: resuming without auto-compaction for handoff",
        )
        self._client = await self._session_mgr.reconnect()
        self._sync_session_id_from_client()
        handoff_query = f"(System: {prompt})"
        await self._submit(handoff_query)
        self._sync_session_id_from_client()
        async for event in self._stream_with_silent_recovery(
            original_prompt=handoff_query,
            retry_prompt=_RECOVERY_PROMPT,
            stage="compaction handoff",
        ):
            yield event

    # ------------------------------------------------------------------
    # Main orchestration
    # ------------------------------------------------------------------

    async def run(self, user_message: str) -> AsyncIterator[RunnerEvent]:
        """Run canonical queries, retaining unaccepted queued input on every exit.

        Hooks must not consume this queue: their additionalContext is absent
        from JSONL and is stripped by the fork-cache normalization contract.
        A queued batch stays runner-owned until query() accepts it; adapters
        must return remaining_pending to their route even on failure/cancellation.
        This is an SDK handoff, not a durable crash/exactly-once acknowledgement.
        """
        try:
            if self._spark_night_role is not None:
                self._session_mgr.set_spark_route_role(self._spark_night_role)
            async for event in self._run_turn(user_message):
                yield event
        finally:
            if self._spark_night_role is not None:
                self._session_mgr.set_spark_route_role(None)
            self._session_mgr.set_turn_foreground(False)
            self._pending_messages.extend(_drain_queue(self._hook_state.message_queue))

        self._session_mgr.touch()
        yield DoneEvent()

    def _queued_prompt(self, items) -> str:
        """The queued lines of one prompt, teammate notices carrying their messages (obs-145)."""
        lines = []
        for item in items:
            text = item.text if item.direct_human else self._notices.expand(item.text)
            if text is not None:
                lines.append(_queued_line(text))
        return "\n".join(lines)

    async def _submit(self, prompt: str, items=()) -> None:
        """Send one ordinary query; a new query starts a new tool wave."""
        self._hook_state.soft_queue_boundary = False
        self._native_submission = None
        keys = tuple(item.callback_id for item in items if item.callback_id)
        if keys and self._record_submission:
            from claude_agent_sdk import ClaudeSDKClient
            if isinstance(self._client, ClaudeSDKClient):
                import uuid
                self._sync_session_id_from_client()
                row_id = str(uuid.uuid4())
                sid = self._session_mgr.session_id
                self._record_submission(keys, sid, row_id)
                self._native_submission = (sid, row_id, keys, prompt, tuple(items))

                async def envelope():
                    yield {"type": "user", "message": {"role": "user", "content": prompt},
                           "parent_tool_use_id": None, "session_id": "default", "uuid": row_id}

                await self._client.query(envelope())
                self._notices.sent(prompt)
                self._accepted(items)
                return
        await self._client.query(prompt)
        self._notices.sent(prompt)
        self._accepted(items)

    def _accepted(self, items) -> None:
        """obs-145: tell the adapter which queued input the backend now has."""
        callback = getattr(self, "on_accepted", None)
        if callback is not None:
            callback(items)

    def _queue_delivery_enabled(self) -> bool:
        return self._hook_state.queue_delivery_enabled()

    async def _run_turn(self, user_message: str) -> AsyncIterator[RunnerEvent]:
        # 1. Keep ownership until the canonical initial query is accepted.
        pending, _ = first_routing_group(self._pending_messages) if self._queue_delivery_enabled() else ([], [])
        had_pending = bool(pending)
        pending_count = len(pending)
        actual_message = user_message
        self._session_mgr.set_turn_foreground(self._direct_human)
        self._notices.begin()
        self._notices.failed()

        if pending:
            prefix = self._queued_prompt(pending)
        if not self._direct_human:
            actual_message = self._notices.expand(user_message)
        if pending:
            if actual_message is None:
                actual_message = prefix
            else:
                actual_message = f"{prefix}\n\n{actual_message}"
        elif actual_message is None:
            actual_message = user_message

        # 2. Get client and send query (with reconnect on connection loss)
        await self._session_mgr.recover_poisoned_session_if_needed()
        try:
            self._client = await self._session_mgr.get_client()
            self._sync_session_id_from_client()
        except Exception as exc:
            if not _is_recoverable(exc):
                raise
            logger.warning("Connection failed on get_client, reconnecting: %s", exc)
            await self._session_mgr.disconnect()
            try:
                self._client = await self._session_mgr.get_client()
                self._sync_session_id_from_client()
            except Exception as retry_exc:
                if not _is_recoverable(retry_exc):
                    raise
                logger.warning(
                    "Reconnect on get_client also failed, dropping session and starting fresh: %s",
                    retry_exc,
                )
                await self._session_mgr.async_reset()
                self._client = await self._session_mgr.get_client()
                self._sync_session_id_from_client()

        if had_pending and not self._queue_delivery_enabled():
            return
        actual_message = self._session_mgr.prepare_user_message(actual_message)

        try:
            await self._submit(actual_message, pending)
            self._sync_session_id_from_client()
        except Exception as exc:
            if not _is_recoverable(exc):
                raise
            logger.warning("Connection lost on initial query, reconnecting: %s", exc)
            await self._session_mgr.disconnect()
            self._client = await self._session_mgr.get_client()
            self._sync_session_id_from_client()
            if had_pending and not self._queue_delivery_enabled():
                return
            await self._submit(actual_message, pending)
            self._sync_session_id_from_client()

        if had_pending:
            del self._pending_messages[:pending_count]
            yield StatusEvent(
                type="queue_delivered",
                summary="queued message delivered",
                count=pending_count,
                messages=queued_texts(pending),
                callback_ids=tuple(m.callback_id for m in pending if m.callback_id),
                teammates=tuple(m.teammate for m in pending if m.teammate is not None),
                direct_human=any(message.direct_human for message in pending),
            )

        # 3. Stream response (with reconnect on recoverable errors)
        async for event in self._stream_with_silent_recovery(
            original_prompt=actual_message,
            retry_prompt=_RECOVERY_PROMPT,
            stage="initial response",
        ):
            yield event
        yield ResponseEndEvent()

        if self._last_message is not None:
            log_result(self._last_message, label="conversation")
            self._refresh_last_result_data()

        # 4. Continuation loop: queued input, including input that ended the
        # CLI turn at a tool boundary (soft_queue_boundary, vault-b22t). Soft
        # continuations do not count toward max_queue_continuations: each one
        # needs real queued input and resumes the agent's own work.
        continuation_count = 0
        state = self._hook_state
        while self._queue_delivery_enabled() and not self._pending_messages:
            soft = state.soft_queue_boundary
            if not soft and continuation_count >= self._config.max_queue_continuations:
                break
            batch = _drain_queue(state.message_queue)
            if not batch:
                if soft:
                    # Ended for input that is no longer queued (taken by a stop
                    # or reset); nothing to continue with.
                    state.soft_queue_boundary = False
                break
            # A reply starts a separate routing group, even when followed
            # by ordinary input. Only the adapter may choose its fork point.
            group, remainder = first_routing_group(batch)
            if group[0].reply_to_message_id is not None:
                state.soft_queue_boundary = False
                self._pending_messages.extend(batch)
                break
            self._pending_messages.extend(group)
            for item in remainder:
                state.message_queue.put_nowait(item)
            if not soft:
                continuation_count += 1
            else:
                logger.info("[inbound_soft_boundary] continuing with %d queued item(s) session_id=%s",
                            len(group), self._session_mgr.session_id)

            self._notices.begin()
            continuation_prompt = (
                self._queued_prompt(group)
                + (
                    "\n\n(User sent these while you were working. Address them, then continue your task.)"
                    if soft else
                    "\n\n(User sent these while you were responding. Address them briefly.)"
                )
            )

            self._session_mgr.set_turn_foreground(all(message.direct_human for message in group))
            if not await self._query_or_reconnect(continuation_prompt, group):
                break
            del self._pending_messages[:len(group)]
            yield StatusEvent(
                type="queue_delivered",
                summary="queued message delivered",
                count=len(group),
                messages=queued_texts(group),
                callback_ids=tuple(m.callback_id for m in group if m.callback_id),
                teammates=tuple(m.teammate for m in group if m.teammate is not None),
                direct_human=any(message.direct_human for message in group),
            )

            async for event in self._stream_with_silent_recovery(
                original_prompt=continuation_prompt,
                retry_prompt=_RECOVERY_PROMPT,
                stage="queued continuation",
            ):
                yield event
            yield ResponseEndEvent()
            self._refresh_last_result_data()

        # 5. Background fork wait loop
        while (
            (self._hook_state.background_tasks or self._hook_state.soft_queue_boundary)
            and self._queue_delivery_enabled()
            and not self._pending_messages
        ):
            tasks = set(self._hook_state.background_tasks)
            soft = self._hook_state.soft_queue_boundary
            if not tasks and not soft:
                break
            if not soft:
                # vault-b22t: queued input also ends the wait, not only a finished fork.
                if self._hook_state.message_queue.empty():
                    self._hook_state.inbound_queued.clear()
                else:
                    self._hook_state.inbound_queued.set()
                incoming = asyncio.create_task(self._hook_state.inbound_queued.wait())
                try:
                    done, _ = await asyncio.wait(
                        tasks | {incoming},
                        timeout=self._config.bg_fork_timeout,
                        return_when=asyncio.FIRST_COMPLETED,
                    )
                except ValueError:
                    break
                finally:
                    incoming.cancel()
                if not done:
                    break

                await asyncio.sleep(0.1)
                if not self._queue_delivery_enabled():
                    break
            # A continuation below that ends at another tool boundary loops back here.
            self._hook_state.soft_queue_boundary = False

            bg_remaining = _drain_queue(self._hook_state.message_queue)
            if not bg_remaining:
                continue
            bg_remaining, remainder = first_routing_group(bg_remaining)
            self._pending_messages.extend(bg_remaining)
            for item in remainder:
                self._hook_state.message_queue.put_nowait(item)
            if bg_remaining[0].reply_to_message_id is not None:
                break

            human = any(m.is_human for m in bg_remaining)
            self._notices.begin()
            bg_prompt = (
                self._queued_prompt(bg_remaining)
                + (
                    "\n\n(User sent these while you were working. Address them, then continue your task.)"
                    if soft or human else
                    "\n\n(Background fork results arrived. Process and summarize them.)"
                )
            )

            self._session_mgr.set_turn_foreground(
                (soft or human) and all(message.direct_human for message in bg_remaining))
            if not await self._query_or_reconnect(bg_prompt, bg_remaining):
                break
            del self._pending_messages[:len(bg_remaining)]
            yield StatusEvent(
                type="queue_delivered",
                summary="background fork result delivered",
                count=len(bg_remaining),
                messages=queued_texts(bg_remaining),
                callback_ids=tuple(m.callback_id for m in bg_remaining if m.callback_id),
                teammates=tuple(m.teammate for m in bg_remaining if m.teammate is not None),
                direct_human=any(message.direct_human for message in bg_remaining),
            )

            async for event in self._stream_with_silent_recovery(
                original_prompt=bg_prompt,
                retry_prompt=_RECOVERY_PROMPT,
                stage="background result continuation",
            ):
                yield event
            yield ResponseEndEvent()
            self._refresh_last_result_data()
