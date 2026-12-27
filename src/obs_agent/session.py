"""Session lifecycle management.

Manages a ClaudeSDKClient for interactive multi-turn conversations.
Handles connection lifecycle, cache-window-based reconnection, and
builds ClaudeAgentOptions integrating hooks and project-level settings.

See decisions D014 (SDK cache for continuity) and D022 (no compaction).
"""

from __future__ import annotations

# CACHE-PREFIX WARNING: model/effort/env and tool configuration participate
# in the request prefix. Reconnect/eviction must replay identical old content,
# not regenerate historical bootstrap/context with current runtime values.
# A break is silent: no error, the API just re-bills the whole conversation.
# Live check: scripts/cache_regression.py resume_new_proc boundary_flip ws_resume (docs/cache-proxy-safety.md).

import asyncio
from contextlib import contextmanager
import json
import hashlib
from pathlib import Path
import logging
import os
import time
import secrets
from collections.abc import Callable, Iterator
from typing import TYPE_CHECKING, Any

from claude_agent_sdk import ClaudeAgentOptions, ClaudeSDKClient

from obs_agent import event_tap as _event_tap
from obs_agent._sdk_patch import (
    ensure_production_bot_env_patch,
    ensure_query_close_patch,
    ensure_raw_uuid_patch,
)
from obs_agent.hooks import HookState, create_hook_matchers
from obs_agent.prompt import (
    ENTRY_FILE_SENTINEL,
    build_entry_file_context_message,
)
from obs_agent.skill_edit_permission import make_can_use_tool
from obs_agent.tools import create_obs_tools

if TYPE_CHECKING:
    from obs_agent.config import OBSConfig

LOADED_SOURCE_SHA256 = hashlib.sha256(Path(__file__).read_bytes()).hexdigest()
logger = logging.getLogger("obs_agent.session")

ensure_raw_uuid_patch()
ensure_query_close_patch()
ensure_production_bot_env_patch()

_ANTHROPIC_AUTH_ENV_KEYS = (
    "ANTHROPIC_API_KEY",
    "ANTHROPIC_AUTH_TOKEN",
    "CLAUDE_CODE_OAUTH_TOKEN",
)


_DEFAULT_SDK_ENV: dict[str, str] = {
    # CACHE-PREFIX: terminal ResultMessage must follow the JSONL writer flush,
    # so immediate idle eviction/new-process resume cannot lose the final answer.
    "CLAUDE_CODE_EAGER_FLUSH": "1",
    # Disable background tasks (skill auto-improvement, magic docs, plugin autoupdate).
    # The skill_improvement_apply feature crashes headless SDK sessions.
    "CLAUDE_CODE_DISABLE_BACKGROUND_TASKS": "1",
    # Suppress git status from the system prompt and git instructions from
    # Bash tool description.  Git status is memoized per-CLI-process; when the
    # worktree changes mid-session (agent edits files), forks recompute it and
    # get a different dynamic system prompt → cache miss on the entire prefix
    # past the ~48K static portion.  Spike-verified: 53% → 92% fork cache hit.
    # Git commands (status, commit, log) via Bash still work normally.
    # See Drafts/2026-04/cache-analysis/ and CC utils/gitSettings.ts:13-18.
    "CLAUDE_CODE_DISABLE_GIT_INSTRUCTIONS": "1",
    # Disable tool search discovery. Uses eager loading of available tools instead.
    # Avoids the nested tool_reference representation bug and reduces startup overhead.
    "ENABLE_TOOL_SEARCH": "false",
    # Every session (trunks, forks, fresh children, restores, resumes) must have
    # the same tool schema prefix. Disabling these ~32K tokens of claude.ai
    # connector schemas only for AgentTask children breaks the parent's entire
    # cached conversation prefix in every fork. Do not make this child-only.
    "ENABLE_CLAUDEAI_MCP_SERVERS": "false",
    # NOTE: CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC was here until 2026-04-04.
    # Removed because it disables GrowthBook, which gates 1h prompt cache TTL.
    # See Drafts/2026-04/cache-analysis/query-source-investigation.md
}
def _on_cli_stderr(line: str) -> None:
    """Capture stderr output from the Claude Code CLI subprocess.

    Without this callback, stderr goes directly to the terminal (inherited
    from the daemon process).  Routing it through the logger makes errors
    visible in structured logs and prevents terminal noise.
    """
    logger.warning("CLI stderr: %s", line.rstrip())


def _raise_cli_oom_score(client: Any) -> None:
    """Make a Claude CLI child the kernel's preferred OOM victim (best effort).

    On 2026-09-24/25 three container OOMs each killed the cache proxy (the
    largest process), which restarted the whole daemon (vault-u3b.73). Raising
    the CLIs' ``oom_score_adj`` (allowed without privileges) makes the kernel
    kill one CLI instead; its turn then reconnects and resumes on its own.
    ``OBS_CLI_OOM_SCORE_ADJ=0`` turns this off.
    """
    raw = (os.environ.get("OBS_CLI_OOM_SCORE_ADJ") or "").strip()
    try:
        value = int(raw) if raw else 300
    except ValueError:
        value = 300
    if value <= 0:
        return
    process = getattr(getattr(client, "_transport", None), "_process", None)
    pid = getattr(process, "pid", None)
    if not pid:
        return
    try:
        with open(f"/proc/{int(pid)}/oom_score_adj", "w", encoding="ascii") as handle:
            handle.write(str(min(value, 1000)))
    except OSError:
        logger.debug("Could not raise oom_score_adj for Claude CLI pid=%s", pid, exc_info=True)


@contextmanager
def _scrub_process_env(keys: tuple[str, ...]) -> Iterator[None]:
    previous = {key: os.environ.get(key) for key in keys}
    for key in keys:
        os.environ.pop(key, None)
    try:
        yield
    finally:
        for key, value in previous.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


def _is_cache_proxy_url(url: str, port: int) -> bool:
    """Return whether *url* points at the local cache-normalizing proxy."""
    from urllib.parse import urlsplit

    try:
        parts = urlsplit(str(url).strip())
        return parts.hostname in {"127.0.0.1", "localhost", "::1"} and parts.port == int(port)
    except (TypeError, ValueError):
        return False


_CLIENT_CONNECT_MAX_ATTEMPTS = 3
_CLIENT_CONNECT_RETRY_DELAY_SECONDS = 1.0
_CLIENT_CONNECT_ENV_LOCK = asyncio.Lock()
_CONNECT_ABORT_WAIT_SECONDS = 2.0


# CACHE-PREFIX WARNING: the model a session runs on, by session id. An alias resolves to
# the newest version when a session starts; every later build of that same conversation
# (resume, restart, reconnect, recovery fork, reply to an older session) must reuse the
# recorded version, or the API silently re-bills the whole history. Persisted by the
# Telegram transport (TelegramStateStore.session_model); see docs/cache-proxy-safety.md.
_SESSION_MODELS: dict[str, str] = {}
_SESSION_MODEL_SAVER: "Callable[[str, str], None] | None" = None
_NO_TRANSCRIPT_MODEL: set[str] = set()


def install_session_model_store(models: dict[str, str], saver: "Callable[[str, str], None] | None") -> None:
    global _SESSION_MODEL_SAVER
    _SESSION_MODELS.update(models)
    _SESSION_MODEL_SAVER = saver


def seed_session_models(models: dict[str, str]) -> dict[str, str]:
    """Add records for sessions that have none (no save); returns the ones added."""
    from obs_agent.config import split_context_suffix

    added: dict[str, str] = {}
    for session_id, model in models.items():
        if not session_id or not model or session_id in _SESSION_MODELS:
            continue
        try:
            clean = split_context_suffix(model)[0].strip()
        except ValueError:
            continue
        _SESSION_MODELS[session_id] = added[session_id] = clean
    return added


def record_session_model(session_id: str | None, model: str | None, *, replace: bool = False) -> None:
    """Record the version a session runs on; an existing record wins unless ``replace``."""
    from obs_agent.config import split_context_suffix

    if not session_id or not model:
        return
    try:
        clean = split_context_suffix(model)[0].strip()
    except ValueError:
        return
    if not replace and session_id in _SESSION_MODELS:
        return
    if _SESSION_MODELS.get(session_id) == clean:
        return
    _SESSION_MODELS[session_id] = clean
    _NO_TRANSCRIPT_MODEL.discard(session_id)
    if _SESSION_MODEL_SAVER is not None:
        try:
            _SESSION_MODEL_SAVER(session_id, clean)
        except Exception:
            logger.warning("could not persist session model session=%s", session_id, exc_info=True)


# The effort each session ran at, so that a fork of a session whose topic has moved on
# keeps it (obs-145). Read back through TelegramStateStore.load_session_effort.
_SESSION_EFFORT_SAVER: "Callable[[str, str], None] | None" = None


def install_session_effort_saver(saver: "Callable[[str, str], None] | None") -> None:
    global _SESSION_EFFORT_SAVER
    _SESSION_EFFORT_SAVER = saver


def _deep_transcript_model(path: Path, limit: int = 64 * 1024 * 1024) -> str | None:
    """The last assistant row's model, reading backwards in blocks (a large last row hides it)."""
    block = 1024 * 1024
    from obs_agent.context_jsonl import committed_size
    with Path(path).open("rb") as fh:
        end = pos = committed_size(fh, os.fstat(fh.fileno()).st_size)
        carry = b""
        while pos > 0 and end - pos < limit:
            start = max(0, pos - block)
            fh.seek(start)
            chunk = fh.read(pos - start) + carry
            pos = start
            lines = chunk.split(b"\n")
            carry = lines.pop(0) if pos > 0 else b""
            for raw in reversed(lines):
                if b'"assistant"' not in raw or b'"model"' not in raw:
                    continue
                try:
                    row = json.loads(raw)
                except ValueError:
                    continue
                if not isinstance(row, dict) or row.get("type") != "assistant":
                    continue
                message = row.get("message")
                model = message.get("model") if isinstance(message, dict) else None
                if isinstance(model, str) and model and not model.startswith("<"):
                    return model
    return None


def session_model(session_id: str, vault_path: "Path | str | None" = None) -> str | None:
    """The recorded version of a session; for an unrecorded one, read once from its transcript.

    The transcript covers sessions this process never built: forks and recovery copies of
    an older conversation, or a session a reply brings back.
    """
    found = _SESSION_MODELS.get(session_id)
    if found or vault_path is None or session_id in _NO_TRANSCRIPT_MODEL:
        return found
    try:
        from obs_agent.context_jsonl import find_session_jsonl
        from obs_agent.fork_model import jsonl_model

        path = find_session_jsonl(session_id=session_id, cwd=Path(vault_path))
        found = (jsonl_model(path) or _deep_transcript_model(path)) if path is not None else None
    except Exception:
        logger.debug("transcript model lookup failed session=%s", session_id, exc_info=True)
        found = None
    if found:
        record_session_model(session_id, found)
    else:
        _NO_TRANSCRIPT_MODEL.add(session_id)
    return found


class SessionConnectStopped(Exception):
    """A stop arrived while this turn waited for a CLI slot or its CLI was starting (vault-twd7d.3)."""


class SessionManager:
    """Manages agent session lifecycle via ClaudeSDKClient.

    Owns a single ClaudeSDKClient instance that is reused across turns
    within the cache window. When the cache window expires, the client
    is disconnected and a fresh one is created.
    """

    def __init__(self, *, config: OBSConfig, hook_state: HookState | None = None) -> None:
        self.config = config
        self.hook_state = hook_state if hook_state is not None else HookState()
        # vault-s40i5: set by the Telegram runtime; awaited before a new CLI starts and
        # returns a release callable. Holds the start while the live-process cap is full.
        self.client_slot_acquirer = None
        # vault-twd7d.3: the client whose CLI is starting (spawned, not yet connected);
        # a stop kills it through its own process handle so the start ends and its
        # CLI-cap reservation is released.
        self._connecting_client: ClaudeSDKClient | None = None
        self._session_id: str | None = None
        # The model the last client was built with; recorded for the session id the CLI reports.
        self._built_model: str | None = None
        self._turn_priority_key = secrets.token_hex(16)
        self._spark_route_key = secrets.token_hex(16)
        # P0 2026-12-03: a turn for a direct human message never waits on the live-CLI cap.
        self.turn_direct_human = False
        self.last_activity: float | None = None
        self._client: ClaudeSDKClient | None = None
        self._connected: bool = False
        self._lock = asyncio.Lock()
        self._sdk_env_overrides: dict[str, str] = {}
        self._entry_file_context_pending: bool = False
        # Per-session model override.  When set, takes precedence over
        # ``self.config.model`` in ``_build_options``.  Used by AgentTask to
        # give child sessions a different model without mutating the shared
        # OBSConfig instance.
        self.model_override: str | None = None
        self.effort_override: str | None = None
        # Per-session user hooks.  Mapping of hook event name to
        # ``"file_path::function_name"`` spec.  Threaded to
        # ``create_hook_matchers`` at session creation time.
        self.user_hooks: dict[str, str] | None = None
        # Explicit per-session env overrides supplied at launch (AgentTask
        # ``env`` plus launch-derived keys such as temperature), kept apart from
        # the team-identity keys so daemon restore and task resume can re-apply
        # them after rebuilding the team env (vault-u3b.20).
        self.explicit_env_overrides: dict[str, str] | None = None
        # Set when an OBS_COMPACT_POLICY=handoff PreCompact interception fired
        # for the current session id: every later CLI process for this session
        # runs with auto-compaction disabled so the handoff turn (and any later
        # turn) cannot be compacted. Cleared when the session id changes.
        self._compaction_handoff_session_id: str | None = None
        # CLI runtime chosen by the last build (obs-22 canary, see cli_runtime);
        # recorded against the session id once the CLI reports it.
        self._pending_cli_runtime: Any = None
        self.core: str | None = None  # the binary, if this run is on the new core (core_runner.core_of)
        self.core_assignment: str | None = None
        self.core_compare = False
        self.cli_runtime: str | None = None
        from obs_agent import cli_runtime as _cli_runtime

        _cli_runtime.register_state_db_path(config.telegram_state_db_path)

    @property
    def compaction_handoff_active(self) -> bool:
        return (
            self._compaction_handoff_session_id is not None
            and self._compaction_handoff_session_id == self._session_id
        )

    def activate_compaction_handoff(self) -> None:
        """Disable auto-compaction for every later CLI process of this session."""
        self._compaction_handoff_session_id = self._session_id

    @property
    def session_id(self) -> str | None:
        return self._session_id

    def pin_session_model(self, session_id: str | None, model: str | None) -> None:
        """Record the version a session runs on (it keeps it while that conversation lasts)."""
        record_session_model(session_id, model, replace=True)

    def set_session_id(self, session_id: str) -> None:
        """Store the session ID from SDK init and record activity."""
        if self._built_model:
            # A new or re-keyed session keeps the model its client was built with.
            record_session_model(session_id, self._built_model)
            if _SESSION_EFFORT_SAVER is not None and session_id:
                try:
                    _SESSION_EFFORT_SAVER(session_id, self.effective_effort)
                except Exception:
                    logger.warning("could not persist session effort session=%s", session_id, exc_info=True)
        self._session_id = session_id
        self.last_activity = time.time()
        pending, self._pending_cli_runtime = self._pending_cli_runtime, None
        if pending is not None and pending.record:
            from obs_agent import cli_runtime

            cli_runtime.put_selection(
                cli_runtime.runtime_db_path(self.config.telegram_state_db_path),
                session_id,
                pending,
            )

    def touch(self) -> None:
        """Update last_activity to current time."""
        self.last_activity = time.time()

    def promote_local_turn(self) -> bool:
        from obs_agent.config import resolve_model_context
        from obs_agent.spark import is_spark_model
        from obs_agent.turn_priority import set_manual
        if not is_spark_model(resolve_model_context(self.effective_model).model):
            return False
        self._manual_priority = set_manual(self._turn_priority_key, True)
        return self._manual_priority

    def clear_local_promotion(self) -> None:
        if getattr(self, "_manual_priority", False):
            from obs_agent.turn_priority import set_manual
            set_manual(self._turn_priority_key, False)
            self._manual_priority = False

    def set_turn_foreground(self, foreground: bool) -> None:
        self.turn_direct_human = bool(foreground)
        from obs_agent.config import resolve_model_context
        from obs_agent.spark import is_spark_model
        from obs_agent.turn_priority import set_foreground
        if is_spark_model(resolve_model_context(self.effective_model).model):
            set_foreground(self._turn_priority_key, foreground)

    def set_spark_route_role(self, role: str | None) -> None:
        from obs_agent.config import resolve_model_context
        from obs_agent.spark import is_spark_model
        from obs_agent.turn_priority import set_spark_route_role

        if role is None or is_spark_model(resolve_model_context(self.effective_model).model):
            set_spark_route_role(self._spark_route_key, role)

    def set_sdk_env_overrides(self, env: dict[str, str] | None) -> None:
        """Set per-session SDK env overrides for newly created clients.

        Existing connected clients are not reconfigured in-place; callers that
        need immediate effect should reconnect/reset the session.
        """
        self._sdk_env_overrides = {
            str(key): str(value)
            for key, value in (env or {}).items()
            if str(key).strip() and str(value).strip()
        }
        self.hook_state.sdk_env_overrides = dict(self._sdk_env_overrides)
        self.hook_state.vault_path = self.config.vault_path

    @property
    def sdk_env_overrides(self) -> dict[str, str]:
        """Expose the current per-session SDK env override map."""
        return self._sdk_env_overrides

    @property
    def requested_model(self) -> str:
        """The stored choice: an alias (follows the newest version) or a pinned id, with any budget.

        Copy this, not effective_model, when another route inherits the choice.
        """
        if self.model_override:
            return self.model_override
        default = getattr(self.config, "default_model", None)
        if default:
            from obs_agent.config import model_request, resolve_model

            try:
                if resolve_model(default) == self.config.model:
                    return model_request(default)
            except ValueError:
                pass
        return self.config.model

    @property
    def effective_model(self) -> str:
        """The resolved OBS model/budget for this session, before CLI capacity translation.

        An alias resolves to the newest version when a session starts, and a running
        session keeps the version it began on (Daniel 2026-12-12, trunk 2026-12-23: a
        model change mid-conversation re-bills its whole cache), until /clear, a reset
        or a checkpoint starts a new session.
        """
        from obs_agent.config import is_floating_alias, model_line, resolve_model, split_context_suffix

        requested = self.requested_model
        try:
            resolved = resolve_model(requested)
        except ValueError:
            return requested
        if not self._session_id or not is_floating_alias(requested):
            return resolved
        recorded = session_model(self._session_id, self.config.vault_path)
        clean, _ctx = split_context_suffix(resolved)
        if not recorded or recorded == clean or model_line(recorded) != model_line(clean):
            return resolved
        return recorded + resolved[len(clean):]

    @property
    def effective_effort(self) -> str:
        from obs_agent.effort import resolve_effort

        return resolve_effort(
            self.effective_model,
            override=self.effort_override,
            configured=self.config.effort_level,
            model_defaults=self.config.model_effort_levels,
            environ=os.environ,
            session_env=self._sdk_env_overrides,
        )

    async def set_effort(self, effort: str) -> str:
        """Reconfigure an idle session without clearing its conversation ID.

        The transport must serialize this with turn admission and reject active
        or queued work. Reconnection is lazy, on the next message.
        """
        from obs_agent.effort import build_effort_env, normalize_effort, resolve_effort

        selection = normalize_effort(effort)
        effective = resolve_effort(
            self.effective_model, override=selection,
            model_defaults=self.config.model_effort_levels,
        )
        build_effort_env(
            self.effective_model, effective, {**os.environ, **self._sdk_env_overrides}
        )  # Validate the merged body before disconnecting or changing state.
        await self.disconnect()
        if self.session_id and effective != self.effective_effort:
            # Effort is part of the core's immutable first row. Do not promise
            # a change merely by reconnecting with a different environment.
            from obs_agent import core_runner
            await asyncio.to_thread(core_runner.change_effort, self, effective)
        self.effort_override = selection
        return effective

    def _jsonl_has_entry_file_context(self, session_id: str | None) -> bool:
        if not session_id:
            return False
        try:
            from obs_agent.context_jsonl import find_session_jsonl

            path = find_session_jsonl(session_id=session_id, cwd=self.config.vault_path)
            if path is None:
                return False
            from obs_agent.context_jsonl import committed_lines
            with path.open("rb") as handle:
                for line in committed_lines(handle):
                    if ENTRY_FILE_SENTINEL.encode() not in line:
                        continue
                    try:
                        obj = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if obj.get("type") != "user":
                        continue
                    message = obj.get("message")
                    if isinstance(message, dict) and ENTRY_FILE_SENTINEL in json.dumps(
                        message.get("content", ""),
                        ensure_ascii=False,
                    ):
                        return True
        except Exception:
            logger.debug(
                "Unable to inspect JSONL for entry-file context session_id=%s",
                session_id,
                exc_info=True,
            )
        return False

    def _should_inject_entry_file_context(self, resume_session_id: str | None) -> bool:
        if resume_session_id is None:
            return True
        return not self._jsonl_has_entry_file_context(resume_session_id)

    def latest_jsonl_api_error_text(self) -> str | None:
        """Return the latest synthetic API-error text from the current JSONL tail."""
        if not self._session_id:
            return None
        try:
            from obs_agent.context_jsonl import find_session_jsonl

            path = find_session_jsonl(
                session_id=self._session_id,
                cwd=self.config.vault_path,
            )
            if path is None:
                return None
            from obs_agent.context_jsonl import committed_lines
            with path.open("rb") as handle:
                lines = list(committed_lines(handle))
            for line in reversed(lines):
                if b"isApiErrorMessage" not in line and b'"error"' not in line:
                    continue
                try:
                    obj = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if obj.get("type") != "assistant":
                    continue
                # An error object served as a 200 body is persisted by the CLI as
                # an "assistant message" of type error with no content (Spark
                # proxy before 2026-10-18); surface it instead of a silent turn.
                raw_message = obj.get("message")
                if (
                    isinstance(raw_message, dict)
                    and raw_message.get("type") == "error"
                    and isinstance(raw_message.get("error"), dict)
                ):
                    err = raw_message["error"]
                    return (
                        f"API Error: {err.get('type') or 'error'}: "
                        f"{err.get('message') or 'upstream returned an error'}"
                    )
                if not obj.get("isApiErrorMessage") and not obj.get("error"):
                    continue
                message = obj.get("message")
                if not isinstance(message, dict):
                    continue
                content = message.get("content")
                if isinstance(content, str) and content.strip():
                    return content.strip()
                if isinstance(content, list):
                    texts: list[str] = []
                    for block in content:
                        if (
                            isinstance(block, dict)
                            and block.get("type") == "text"
                            and isinstance(block.get("text"), str)
                        ):
                            text = block["text"].strip()
                            if text:
                                texts.append(text)
                    if texts:
                        return "\n".join(texts)
                error = obj.get("error") or message.get("error")
                if isinstance(error, str) and error.strip():
                    return error.strip()
        except Exception:
            logger.debug(
                "Unable to inspect JSONL API error tail session_id=%s",
                self._session_id,
                exc_info=True,
            )
        return None

    def prepare_user_message(self, message: str) -> str:
        """Prepend persisted entry-file context once for the current JSONL.

        Claude Code's own project-context reminder is request-only and is
        stripped by the cache proxy.  OBS injects the same project context into
        the first user turn so it is stored in JSONL and inherited verbatim by
        forks.
        """
        if not self._entry_file_context_pending:
            return message
        self._entry_file_context_pending = False
        if ENTRY_FILE_SENTINEL in message:
            return message
        return f"{build_entry_file_context_message(self.config)}\n\n{message}"

    def should_resume(self) -> bool:
        """Decide whether to resume the existing session.

        Returns True only if we have a session_id AND last activity
        is strictly within the cache window. Conservative: exactly at
        the boundary returns False.
        """
        if self._session_id is None or self.last_activity is None:
            return False

        elapsed = time.time() - self.last_activity
        return elapsed < self.config.cache_window_seconds

    def _build_options(self, *, only_looks: bool = False) -> ClaudeAgentOptions:
        """Build the options, then apply the per-route CLI runtime selection. ``only_looks``: no process
        is started from them, so nobody is told about a build."""
        session = self._session_id
        options = self._build_base_options()
        before = options.cli_path
        if self.core and getattr(self, 'core_assignment', None):
            # This run already owns messages in the door. Never draw twice or
            # substitute an SDK-only executable after the admission decision.
            from obs_agent import cli_runtime, core_rollout

            options.cli_path = self.core
            self.cli_runtime = cli_runtime.runtime_id_for_path(self.core)
            core_rollout.configure(self, options)
        else:
            try:
                self._apply_cli_runtime(options, only_looks=only_looks)
            except Exception as exc:  # never let the canary break a session build
                if self.core:
                    raise
                from obs_agent import cli_runtime

                options.cli_path = before
                self._pending_cli_runtime = None
                self.cli_runtime = cli_runtime.BUNDLED_RUNTIME
                cli_runtime.warn_fallback(exc)
        from obs_agent.core_door import is_core_binary

        if session and is_core_binary(options.cli_path):
            # The core knows an agent by its session, also before there's a word in its file (obs-137.8).
            self._session_id = options.resume = session
        if _event_tap.enabled() and not only_looks:
            from obs_agent.config import is_claude_model, resolve_model_context

            # Observation only; retain the selected path when stop tears the client down.
            self._e2e_cli_path = options.cli_path
            _event_tap.emit_session_build(
                options, env_overrides=self._sdk_env_overrides,
                session_id=options.resume or self._session_id, model=options.model,
                claude_route=is_claude_model(resolve_model_context(self.effective_model).model),
            )
        return options

    def _apply_cli_runtime(self, options: ClaudeAgentOptions, *, only_looks: bool = False) -> None:
        """Choose bundled 2.1.59 or the canary obs-cli for this build (obs-22 inc12).

        CACHE-PREFIX WARNING: a different CLI sends different request bytes; see
        cli_runtime and docs/cache-proxy-safety.md. With no canary file this does
        nothing but read it.
        """
        import dataclasses

        from obs_agent import cli_runtime
        from obs_agent.config import is_claude_model, resolve_model_context
        from obs_agent.core_door import is_core_binary

        state_db = self.config.telegram_state_db_path
        self._pending_cli_runtime = None
        canary = cli_runtime.load_canary(cli_runtime.canary_path(state_db))
        if canary.state == "absent" and not self.core:
            self.cli_runtime = None
            logger.debug("no obs-cli canary file; bundled CLI")
            return
        clean_model = resolve_model_context(self.effective_model).model
        base_url = (options.env or {}).get("ANTHROPIC_BASE_URL", "")
        model_lower = clean_model.lower()
        route = "local" if model_lower.startswith("local-") else (
            "claude" if is_claude_model(clean_model) else "gpt" if model_lower.startswith("gpt-") else ""
        )
        proxy_url = _is_cache_proxy_url(base_url, self.config.cache_proxy_port) or (
            model_lower.startswith("local-sparks-") and _is_cache_proxy_url(base_url, 28931)
        )
        eligible = route in canary.routes and proxy_url
        if route == "local":
            canary = dataclasses.replace(canary, new_sessions_only=True)
        env = self._sdk_env_overrides
        transcript_path = None
        if options.resume and canary.existing_when_cold and route != "local":
            # Local prefix-cache eviction has no verified cold threshold.
            from obs_agent.context_jsonl import find_session_jsonl

            transcript_path = find_session_jsonl(session_id=options.resume, cwd=Path(self.config.vault_path))
        selection = cli_runtime.select_runtime(
            canary=canary,
            agent_name=env.get("CLAUDE_CODE_AGENT_NAME", "").strip() or None,
            team_name=env.get("CLAUDE_CODE_TEAM_NAME", "").strip() or None,
            eligible=eligible,
            resume_session_id=options.resume,
            db_path=cli_runtime.runtime_db_path(state_db),
            # The percentage draw needs the model; a session whose explicit environment hands the
            # CLI another credential (obs-cli reads this key, OBS does not strip it) is never drawn.
            model=None if "CLAUDE_CODE_OAUTH_TOKEN_FILE_DESCRIPTOR" in env else clean_model,
            transcript_path=transcript_path,
        )
        if not only_looks and (self.core or is_core_binary(selection.cli_path)) and selection.cli_path != self.core:
            # What was chosen when the run began holds, because each kind of binary has its own runner (obs-137.8).
            selection = dataclasses.replace(
                selection, cli_path=self.core, record=bool(self.core), reason="as when the run began",
                runtime=cli_runtime.runtime_id_for_path(self.core, db_path=cli_runtime.runtime_db_path(state_db))
                if self.core else cli_runtime.BUNDLED_RUNTIME)
        if selection.cli_path and not cli_runtime.mark_used(selection.cli_path, state_db):
            # Fail closed: a canary whose path cannot be persisted would be invisible to a restarted
            # reaper, so this build stays on the bundled CLI (obs-90.9.4 review).
            selection = dataclasses.replace(selection, runtime=cli_runtime.BUNDLED_RUNTIME, cli_path=None,
                                            reason="canary path not persisted; bundled")
        runtime = selection.runtime
        if selection.cli_path:
            options.cli_path = selection.cli_path
        elif options.cli_path:  # a lane-wide OBS_CLI_PATH stays in force
            runtime = cli_runtime.runtime_id_for_path(str(options.cli_path), db_path=cli_runtime.runtime_db_path(state_db))
        self.cli_runtime = runtime
        logger.info(
            "CLI runtime runtime=%s reason=%s model=%s resume=%s agent=%s team=%s",
            runtime,
            selection.reason,
            clean_model,
            options.resume,
            env.get("CLAUDE_CODE_AGENT_NAME"),
            env.get("CLAUDE_CODE_TEAM_NAME"),
        )
        if selection.record:
            recorded = dataclasses.replace(
                selection,
                runtime=runtime,
                cli_path=str(options.cli_path) if options.cli_path else None,
                agent_name=env.get("CLAUDE_CODE_AGENT_NAME", "").strip() or None,
                team_name=env.get("CLAUDE_CODE_TEAM_NAME", "").strip() or None,
            )
            if options.resume:
                cli_runtime.put_selection(cli_runtime.runtime_db_path(state_db), options.resume, recorded)
            # Fresh sessions learn their id from the CLI's init message; a
            # resumed one may be re-keyed there too.
            self._pending_cli_runtime = recorded

    def _session_keeps_model_window(self, default_budget: int) -> bool:
        """Whether this session must keep the model's own window (obs-115)."""
        from obs_agent.claude_context import default_compaction_threshold
        from obs_agent.context_default import cutover_timestamp, keeps_model_window

        db_path = getattr(self.config, "telegram_state_db_path", None)
        state_dir = Path(db_path).parent if db_path else None
        try:
            if state_dir is not None and state_dir.is_dir():
                cutover_timestamp(state_dir)  # recorded on the first plan of any session
            # The checkpoint hook warns at 85% of the compaction target.
            line = int(default_compaction_threshold(default_budget) * 0.85)
            return keeps_model_window(
                session_id=self._session_id, cwd=Path(self.config.vault_path),
                state_dir=state_dir, line_tokens=line,
            )
        except Exception:  # never block a launch; a resumed session keeps its window
            logger.warning("context default cutover check failed", exc_info=True)
            return bool(self._session_id)

    def _build_base_options(self) -> ClaudeAgentOptions:
        """Build ClaudeAgentOptions with hooks, MCP tools, and resume."""
        from obs_agent.cache_proxy_lifecycle import should_use_proxy
        from obs_agent.claude_context import (
            COMPACTION_DISABLE_KEYS,
            CONTEXT_PLAN_ENV_KEYS,
            apply_explicit_context_overrides,
            build_claude_context_plan,
            explicit_compaction_disabled,
            validation_environment,
        )
        import dataclasses

        from obs_agent.config import is_claude_model, model_window_tokens, resolve_model_context
        from obs_agent.hooks import COMPACT_POLICY_HANDOFF, effective_compact_policy
        from obs_agent.spark import is_spark_model, spark_backend_env, spark_provider_window

        resolved_model = resolve_model_context(self.effective_model)
        if (
            not resolved_model.explicit_context
            and resolved_model.context_tokens < model_window_tokens(resolved_model.model)
            and self._session_keeps_model_window(resolved_model.context_tokens)
        ):
            # obs-115: a session begun before the 500K default, or already holding
            # more than the new line, keeps the model's own window until its next
            # checkpoint, compaction or reset.
            # CACHE-PREFIX WARNING: only the compaction percentage differs; the
            # [1m]/[200k] selector is the same for every budget above 200K.
            resolved_model = dataclasses.replace(
                resolved_model, context_tokens=model_window_tokens(resolved_model.model)
            )
        clean_model = resolved_model.model
        self._built_model = clean_model
        context_tokens = resolved_model.context_tokens
        requested_model = resolved_model.model_with_context
        is_local_provider = clean_model.lower().startswith("local-")
        explicit_env = self._sdk_env_overrides
        effective_env = {
            **_DEFAULT_SDK_ENV,
            **explicit_env,
        }
        # CLI file-path extraction and other utility calls otherwise default to
        # Haiku even in a GPT session. Keep that work on its selected provider;
        # explicit per-session utility choices and Claude sessions stay unchanged.
        if clean_model.startswith("gpt-"):
            for key in ("ANTHROPIC_DEFAULT_HAIKU_MODEL", "ANTHROPIC_SMALL_FAST_MODEL"):
                effective_env.setdefault(key, clean_model)
        # This is a uniform OBS tool policy, not a per-route override: allowing
        # a child to re-enable these schemas would silently invalidate all
        # shared parent/fork cache entries before the first conversation turn.
        effective_env["ENABLE_CLAUDEAI_MCP_SERVERS"] = "false"
        proxy_in_use = should_use_proxy(cache_proxy_enabled=self.config.cache_proxy_enabled)

        # DGX Sparks: the backend follows the MODEL NAME (children and forks
        # inherit names, not env overrides). Explicit env still wins; a session
        # launched the old env-only way is unchanged. Injected before the 3090
        # branch below so the 3090 gate credential never reaches the Sparks.
        spark_env: dict[str, str] = {}
        if is_spark_model(clean_model):
            spark_env = spark_backend_env(clean_model, effective_env)
            effective_env.update(spark_env)
            from obs_agent.effort import parse_extra_body
            from obs_agent.turn_priority import HEADER, SPARK_ROUTE_HEADER
            headers = effective_env.get("ANTHROPIC_CUSTOM_HEADERS", os.environ.get("ANTHROPIC_CUSTOM_HEADERS", ""))
            lines = [line for line in headers.splitlines()
                     if line.partition(":")[0].strip().lower() not in (HEADER, SPARK_ROUTE_HEADER)]
            # Never pass these capabilities to a direct/custom Spark URL.
            if _is_cache_proxy_url(effective_env.get("ANTHROPIC_BASE_URL", ""), 28931):
                lines.extend((f"{HEADER}: {self._turn_priority_key}",
                              f"{SPARK_ROUTE_HEADER}: {self._spark_route_key}"))
            else:
                extra = parse_extra_body(effective_env.get("CLAUDE_CODE_EXTRA_BODY", os.environ.get("CLAUDE_CODE_EXTRA_BODY")))
                extra["priority"] = "background"
                effective_env["CLAUDE_CODE_EXTRA_BODY"] = json.dumps(extra)
            effective_env["ANTHROPIC_CUSTOM_HEADERS"] = "\n".join(lines)

        # Local models whose requests reach the upstream gate directly (proxy
        # disabled, or an explicit per-session ANTHROPIC_BASE_URL): the gate
        # routes on the model id literally. Claude Code 2.1.59 itself strips a
        # trailing [1m] before sending (wire model = bare id, plus the
        # context-1m beta header, which the gate accepts), but sends [200k]
        # verbatim. So the window-derived [1m] plan is safe on the direct path;
        # only a [200k] selector is replaced by the bare id, whose CLI capacity
        # is the same 200K, so the plan's percentage still holds.
        explicit_base_url = explicit_env.get("ANTHROPIC_BASE_URL")
        if explicit_base_url is None:
            explicit_base_url = spark_env.get("ANTHROPIC_BASE_URL")
        if explicit_base_url is not None:
            local_direct = is_local_provider and not _is_cache_proxy_url(
                explicit_base_url, self.config.cache_proxy_port
            )
        else:
            local_direct = is_local_provider and not proxy_in_use

        if is_local_provider:
            local_base_url = os.environ.get("OBS_LOCAL_LLM_BASE_URL", "").strip()
            local_auth_token = os.environ.get("OBS_LOCAL_LLM_AUTH_TOKEN", "").strip()
            local_api_key = os.environ.get("OBS_LOCAL_LLM_API_KEY", "").strip()
            # Local traffic goes through the cache proxy like everything else;
            # the proxy routes local-* on to this same gate. Pointing the session
            # straight at the gate here would pre-empt the proxy branch below and
            # cost local sessions every cache normalization. Keep the direct path
            # as the fallback for when the proxy is disabled or unhealthy.
            if (
                local_base_url
                and "ANTHROPIC_BASE_URL" not in effective_env
                and not proxy_in_use
            ):
                effective_env["ANTHROPIC_BASE_URL"] = local_base_url
            if not any(key in effective_env for key in _ANTHROPIC_AUTH_ENV_KEYS):
                if local_auth_token:
                    effective_env["ANTHROPIC_AUTH_TOKEN"] = local_auth_token
                elif local_api_key:
                    effective_env["ANTHROPIC_API_KEY"] = local_api_key

        # One window-derived policy for every model, local included (see
        # docs/context-compaction.md "Local models" and "Provider input ceiling").
        # target = min(budget - 33K, provider window - CLI max_output - 13K):
        # the provider window comes from MODEL_CONTEXT_WINDOWS/default for the
        # clean model, the budget from the suffix; no per-model constants.
        #
        # vault-u3b.64 root cause B: an explicit DISABLE_AUTO_COMPACT together
        # with OBS_COMPACT_POLICY=handoff means "never summarize, hand off
        # instead". Disabling native compaction outright left sessions without
        # a context guard (tiers, assessment forks) running into the provider's
        # hard limit. So in that combination OBS keeps native compaction armed
        # at the end of the usable window ("wall") and lets the PreCompact
        # handoff intercept it: still no summary, but a handoff instead of an
        # HTTP 500. An explicit disable without the handoff policy is honoured.
        # The handoff policy is explicit-only: native compaction is the
        # default for every agent, local included (Daniel, 2026-09-30).
        handoff_policy = (
            effective_compact_policy(explicit_env) == COMPACT_POLICY_HANDOFF
        )
        explicit_disable = explicit_compaction_disabled(explicit_env)
        wall = explicit_disable and handoff_policy and not self.compaction_handoff_active
        auto_compact_disabled = (
            (explicit_disable and not wall) or self.compaction_handoff_active
        )
        provider_window = model_window_tokens(clean_model)
        if is_spark_model(clean_model):
            provider_window = spark_provider_window(provider_window, context_tokens)
        context_plan = build_claude_context_plan(
            model=clean_model,
            context_tokens=context_tokens,
            auto_compact_window_tokens=self.config.auto_compact_window_tokens,
            environ=validation_environment(os.environ, effective_env, explicit_env),
            provider_window_tokens=provider_window,
            wall=wall,
        )
        context_env = dict(context_plan.environment)
        # OBS metadata always carries the real requested budget.
        context_env["OBS_CONTEXT_WINDOW_ESTIMATE_TOKENS"] = str(context_tokens)
        context_env = apply_explicit_context_overrides(
            context_env,
            explicit_env,
            auto_compact_disabled=auto_compact_disabled,
        )
        if wall:
            # Explicit env reaches the CLI through effective_env; neutralize the
            # disable keys at both layers so native compaction stays armed.
            for name in COMPACTION_DISABLE_KEYS:
                if name in explicit_env:
                    context_env[name] = "0"
        effective_env.update(context_env)
        cli_model = context_plan.cli_model
        if local_direct and not cli_model.lower().endswith("[1m]"):
            cli_model = clean_model
        logger.info(
            "Claude context policy model=%s cli_model=%s context=%s "
            "compact_window=%s target=%s output_reserve=%s auto_compact_disabled=%s "
            "explicit_keys=%s provider_window=%s max_output=%s handoff_wall=%s",
            requested_model,
            cli_model,
            context_tokens,
            context_plan.cli_compact_window_tokens,
            context_plan.threshold_tokens,
            context_plan.output_reserve_tokens,
            auto_compact_disabled,
            sorted(
                k for k in explicit_env
                if k in CONTEXT_PLAN_ENV_KEYS or k in COMPACTION_DISABLE_KEYS
            ),
            context_plan.provider_window_tokens,
            context_plan.max_output_tokens,
            wall,
        )

        from obs_agent.effort import build_effort_env

        effort_env = build_effort_env(
            clean_model, self.effective_effort, {**os.environ, **effective_env}
        )
        effective_env.update(effort_env)

        hook_matchers = create_hook_matchers(
            self.config,
            self.hook_state,
            user_hooks=self.user_hooks,
        )

        # Create MCP tool server with session_id getter closure and hook_state
        # for background fork result delivery
        tool_server = create_obs_tools(
            self.config,
            lambda: self._session_id,
            hook_state=self.hook_state,
        )

        # Persist/report the requested OBS budget, NOT the CLI capacity selector.
        # Otherwise [400k] would become [1m] when this session spawns children.
        self.hook_state.effective_model = requested_model
        self.hook_state.sdk_env_overrides = dict(self._sdk_env_overrides)
        self.hook_state.vault_path = self.config.vault_path

        # For non-Claude hosted models, set the API key to the CLI proxy key by
        # default. Explicit per-session and local-provider credentials take precedence.
        if is_claude_model(clean_model):
            for key in _ANTHROPIC_AUTH_ENV_KEYS:
                effective_env.pop(key, None)
        elif (
            not is_local_provider
            and not any(key in effective_env for key in _ANTHROPIC_AUTH_ENV_KEYS)
        ):
            effective_env["ANTHROPIC_API_KEY"] = self.config.cli_proxy_api_key

        # Route ALL CC API traffic through the cache-normalizing proxy by
        # default, including local-* models; the proxy then forwards each
        # request to the upstream its model selects. An explicit per-session
        # ANTHROPIC_BASE_URL still takes precedence, so one child can select
        # its provider without changing the parent.
        from obs_agent.cache_proxy_lifecycle import should_use_proxy
        if (
            should_use_proxy(cache_proxy_enabled=self.config.cache_proxy_enabled)
            and "ANTHROPIC_BASE_URL" not in effective_env
        ):
            effective_env["ANTHROPIC_BASE_URL"] = (
                f"http://127.0.0.1:{self.config.cache_proxy_port}"
            )

        options = ClaudeAgentOptions(
            model=cli_model,
            hooks=hook_matchers,
            mcp_servers={"obs-agent": tool_server},
            cwd=str(self.config.vault_path),
            permission_mode="bypassPermissions",
            # Bypass mode still asks about protected paths such as .claude/;
            # allow skill edits, deny the rest (skill_edit_permission).
            can_use_tool=make_can_use_tool(self.config.vault_path),
            setting_sources=["project"],
            # Project settings can also contain env overrides. Supply the budget
            # controls at the CLI-settings boundary without replacing unrelated
            # project settings or changing the persisted OBS model identity.
            settings=json.dumps({"env": {**context_env, **effort_env}}),
            env=effective_env,
            max_buffer_size=self.config.max_buffer_size,
            stderr=_on_cli_stderr,
            system_prompt={
                "type": "preset",
                "preset": "claude_code",
            },
        )

        # Resume if within cache window, otherwise fresh
        if self.should_resume() and not self._session_is_unborn():
            options.resume = self._session_id
        else:
            options.resume = None

        return options

    def _session_is_unborn(self) -> bool:
        """True when the session's JSONL exists but holds no conversation yet (vault-1i53).

        The id is known from the CLI's ``system/init`` message before the CLI
        writes the turn's first rows, so a turn cut off in that window (a
        restart, crash or CLI kill before the first reply was written) leaves
        an id that ``--resume`` rejects with "No conversation found". Start a
        fresh session instead; its own init then reports the new id. A missing
        JSONL keeps the old behaviour (resume), since nothing proves the session
        unborn.
        """
        session_id = self._session_id
        if not session_id:
            return False
        from obs_agent.context_jsonl import session_jsonl_has_conversation

        try:
            has_conversation = session_jsonl_has_conversation(
                session_id=session_id, cwd=self.config.vault_path
            )
        except Exception:
            logger.debug("Unable to inspect JSONL before resume session_id=%s", session_id, exc_info=True)
            return False
        if has_conversation is not False:
            return False
        logger.warning(
            "[session_resume] session_id=%s has no conversation rows yet (cut off before its first "
            "reply was written); starting a fresh session instead of --resume",
            session_id,
        )
        self._session_id = None
        return True

    # CACHE-PREFIX WARNING: every reconnect/wake resumes from JSONL (prepare_session_replay
    # may append parent overlays). Replayed bytes must equal the live history.
    # A break is silent: no error, the API just re-bills the whole conversation.
    # Live check: scripts/cache_regression.py resume_new_proc ws_resume parallel_resume (docs/cache-proxy-safety.md).
    async def _connect_client_with_retry(
        self,
        *,
        options: ClaudeAgentOptions,
    ) -> ClaudeSDKClient:
        """Create and connect a new SDK client with bounded retries."""
        from obs_agent.config import is_claude_model

        from obs_agent.core_door import is_core_binary

        # Only the legacy reader needs parent overlays. The core owns its
        # replay and must open the file first to recover a fenced write.
        if options.resume and not is_core_binary(options.cli_path):
            from obs_agent.jsonl_health import analyze_session_jsonl
            from obs_agent.jsonl_replay import prepare_session_replay

            health = analyze_session_jsonl(session_id=options.resume, cwd=self.config.vault_path)
            if health is not None and not health.needs_recovery:
                receipt = prepare_session_replay(session_id=options.resume, cwd=self.config.vault_path)
                if receipt:
                    logger.info("Prepared complete replay session=%s overlays=%s manifest=%s session_source=%s loaded=%s",
                                options.resume, receipt["overlay_count"], receipt.get("manifest_path"),
                                LOADED_SOURCE_SHA256, receipt["loaded_sources"])
        scrub_auth_env = is_claude_model(options.model)
        # vault-twd7d.3: only a stop that arrives during this start ends it; a latched
        # stop already set when the turn began keeps its existing behaviour.
        entry_stop = self.hook_state.stop_requested_at

        def stopped() -> bool:
            stamp = self.hook_state.stop_requested_at
            return stamp is not None and stamp != entry_stop

        release_slot = await self.client_slot_acquirer() if self.client_slot_acquirer else None
        try:
            if stopped():
                raise SessionConnectStopped()
            return await self._connect_client_attempts(
                options=options, scrub_auth_env=scrub_auth_env, stopped=stopped,
            )
        finally:
            # Reached after a failed or stopped start has killed its CLI and waited up
            # to _CONNECT_ABORT_WAIT_SECONDS for it (_abort_connecting_client); only a
            # CLI stuck past that (e.g. uninterruptible sleep) can outlive its slot.
            if release_slot is not None:
                release_slot()

    def abort_connect_for_stop(self) -> bool:
        """Kill the CLI of a start still connecting, through its own process handle.

        The SDK's ``connect`` then fails and ``_connect_client_attempts`` reaps it.
        Returns True when a live starting CLI was signalled (vault-twd7d.3).
        """
        client = self._connecting_client
        if client is None:
            return False
        return self._kill_connecting_process(client)

    @staticmethod
    def _kill_connecting_process(client: ClaudeSDKClient) -> bool:
        process = getattr(getattr(client, "_transport", None), "_process", None)
        if process is None or getattr(process, "returncode", None) is not None:
            return False
        pid = getattr(process, "pid", None)
        # The handle is not yet reaped, so its pid cannot have been reused: the tree
        # read from it now belongs to this CLI (its MCP servers included).
        if isinstance(pid, int) and not isinstance(pid, bool) and pid > 1:
            try:
                from obs_agent import maintenance_restart as _maint

                _maint.kill_process_identities(_maint.capture_process_tree(pid))
            except (OSError, ValueError):
                logger.debug("[connect_abort] no process tree for pid=%s", pid, exc_info=True)
        try:
            process.kill()
        except ProcessLookupError:
            pass
        except Exception:
            logger.debug("[connect_abort] kill failed", exc_info=True)
            return False
        return True

    async def _abort_connecting_client(self, client: ClaudeSDKClient) -> None:
        """Bounded teardown of a start that failed or was stopped (vault-twd7d.3).

        ``client.disconnect()`` alone sends SIGTERM and waits without a limit, so a
        hung or stopped CLI kept the start, and its CLI-cap reservation, forever.
        """
        process = getattr(getattr(client, "_transport", None), "_process", None)
        if self._kill_connecting_process(client) and process is not None:
            try:
                await asyncio.wait_for(process.wait(), timeout=_CONNECT_ABORT_WAIT_SECONDS)
            except Exception:
                logger.warning("[connect_abort] starting CLI did not exit within %.0fs", _CONNECT_ABORT_WAIT_SECONDS)
        try:
            await asyncio.wait_for(client.disconnect(), timeout=_CONNECT_ABORT_WAIT_SECONDS)
        except Exception:
            logger.debug("Error during failed client cleanup", exc_info=True)

    async def _connect_client_attempts(
        self, *, options: ClaudeAgentOptions, scrub_auth_env: bool, stopped=lambda: False,
    ) -> ClaudeSDKClient:
        last_error: Exception | None = None
        for attempt in range(1, _CLIENT_CONNECT_MAX_ATTEMPTS + 1):
            if stopped():
                raise SessionConnectStopped()
            client = ClaudeSDKClient(options)
            try:
                async with _CLIENT_CONNECT_ENV_LOCK:
                    if stopped():
                        raise SessionConnectStopped()
                    self._connecting_client = client
                    if scrub_auth_env:
                        with _scrub_process_env(_ANTHROPIC_AUTH_ENV_KEYS):
                            await asyncio.create_task(client.connect())
                    else:
                        await asyncio.create_task(client.connect())
            except SessionConnectStopped:
                raise
            except asyncio.CancelledError:
                await self._abort_connecting_client(client)
                raise
            except Exception as exc:
                last_error = exc
                await self._abort_connecting_client(client)
                if stopped():
                    raise SessionConnectStopped() from exc
                if attempt >= _CLIENT_CONNECT_MAX_ATTEMPTS:
                    break
                logger.warning(
                    "ClaudeSDKClient.connect failed attempt=%s/%s; retrying",
                    attempt,
                    _CLIENT_CONNECT_MAX_ATTEMPTS,
                    exc_info=True,
                )
                await asyncio.sleep(_CLIENT_CONNECT_RETRY_DELAY_SECONDS)
                continue
            finally:
                if self._connecting_client is client:
                    self._connecting_client = None
            if stopped():
                # The stop came as connect returned: this CLI never serves the turn.
                await self._abort_connecting_client(client)
                raise SessionConnectStopped()
            self._client = client
            self._connected = True
            _raise_cli_oom_score(client)
            # A PreToolUse denial waits for this CLI's command hooks (vault-1935).
            self.hook_state.cli_pid = getattr(
                getattr(getattr(client, "_transport", None), "_process", None), "pid", None)
            # The PreCompact handoff policy (hooks._make_pre_compact_callback)
            # interrupts the CLI process that is about to compact.
            self.hook_state.client_interrupter = client.interrupt
            self._entry_file_context_pending = self._should_inject_entry_file_context(
                options.resume
            )
            return client

        self._client = None
        self._connected = False
        assert last_error is not None
        raise last_error

    # Keep public alias for backward compatibility (used by tests)
    def create_options(self) -> ClaudeAgentOptions:
        """Build ClaudeAgentOptions with hooks, project settings, and resume."""
        return self._build_options()

    async def get_client(self) -> ClaudeSDKClient:
        """Get or create a connected ClaudeSDKClient.

        Handles reconnect when cache window expires. Serializes access
        via asyncio.Lock to prevent concurrent client creation.

        IMPORTANT: connect() is run in a detached asyncio.Task so that the
        SDK's internal anyio task group (which runs the background message
        reader) is NOT nested inside the HTTP request handler's task scope.
        Without this, Starlette cancels the reader when the request completes,
        breaking multi-turn conversations.
        """
        async with self._lock:
            # If client exists and connected and within cache window, reuse
            if self._client is not None and self._connected:
                if self.should_resume() or self._session_id is None:
                    return self._client
                # Cache expired — disconnect and create fresh
                logger.info("Cache window expired, reconnecting")
                await self._disconnect_unlocked()

            # Gemini 4 runs over Antigravity's ACP server with its own tools, resuming
            # its own conversation by id (ops-826.4). Never replay a Claude JSONL as
            # Antigravity history.
            from obs_agent.acp_client import AcpAgyClient, is_acp_model, workspace_for
            from obs_agent.agy_client import AgyClient, AgyError, is_agy_model

            if is_acp_model(self.effective_model):
                if self.user_hooks or self.explicit_env_overrides:
                    raise AgyError("Antigravity does not yet support OBS user hooks or env overrides")
                team = (self._sdk_env_overrides.get("CLAUDE_CODE_TEAM_NAME") or "").strip()
                agent = (self._sdk_env_overrides.get("CLAUDE_CODE_AGENT_NAME") or "").strip()
                obs_tools = None
                if team and agent:
                    # A fresh secret per connect: the bot hands OBS tools only to this process.
                    self.hook_state.acp_tool_token = secrets.token_hex(24)
                    obs_tools = {"team": team, "agent": agent, "token": self.hook_state.acp_tool_token}
                client = AcpAgyClient(
                    self.effective_model, self.effective_effort, vault=self.config.vault_path,
                    workspace=workspace_for(agent or None),
                    env=self._sdk_env_overrides, resume_session_id=self._session_id, obs_tools=obs_tools,
                )
                try:
                    await client.connect()
                except Exception as exc:
                    raise AgyError(f"Antigravity connection failed: {exc}") from exc
                self._client = client
                self._connected = True
                # So the session keeps this model when the "gemini" alias moves (vault-077ki).
                self._built_model = client.model
                self.pin_session_model(client.session_id, client.model)
                self.hook_state.client_interrupter = client.interrupt
                self._entry_file_context_pending = self._session_id is None
                return client

            # Gemini 3.8 Flash's headless CLI route stays fresh and reasoning-only.
            if is_agy_model(self.effective_model):
                if self._session_id is not None:
                    raise AgyError("Antigravity session resume is not yet supported by OBS")
                if self.user_hooks or self.explicit_env_overrides:
                    raise AgyError("Antigravity does not yet support OBS user hooks or env overrides")
                client = AgyClient(self.effective_model, self.config.vault_path, self._sdk_env_overrides)
                if self.effective_effort not in ("auto", client.model.rsplit("-", 1)[-1]):
                    raise AgyError("Gemini effort must match the selected model slug's low, medium or high tier")
                try:
                    await client.connect()
                except Exception as exc:
                    raise AgyError(f"Antigravity connection failed: {exc}") from exc
                self._client = client
                self._connected = True
                self.hook_state.client_interrupter = client.interrupt
                self._entry_file_context_pending = True
                return client

            # Create fresh client
            options = self._build_options()
            return await self._connect_client_with_retry(options=options)

    def has_connected_client(self) -> bool:
        """Return whether this manager currently owns a connected SDK client."""
        return self._client is not None and self._connected

    async def disconnect_idle_client(self, *, direct_kill: bool = False) -> bool:
        """Disconnect an idle client while preserving session resume state.

        Returns True when a connected client reference existed and was cleared.
        """
        async with self._lock:
            had_client = self._client is not None and self._connected
            if direct_kill:
                await self._direct_kill_client_process_unlocked()
            else:
                await self._disconnect_unlocked()
            return had_client

    async def disconnect(self) -> None:
        """Disconnect current client (for daemon shutdown or reconnect)."""
        async with self._lock:
            await self._disconnect_unlocked()

    async def _direct_kill_client_process_unlocked(self) -> None:
        """Best-effort direct teardown of the owned Claude CLI subprocess."""
        client = self._client
        self.hook_state.client_interrupter = None
        process = getattr(getattr(client, "_transport", None), "_process", None)
        direct_kill_attempted = False
        if process is not None and getattr(process, "returncode", None) is None:
            direct_kill_attempted = True
            try:
                process.kill()
                wait = getattr(process, "wait", None)
                if wait is not None:
                    await asyncio.wait_for(wait(), timeout=2.0)
            except Exception:
                logger.debug("Error during direct Claude process kill", exc_info=True)

        if direct_kill_attempted and client is not None:
            try:
                await asyncio.wait_for(client.disconnect(), timeout=2.0)
            except Exception:
                logger.debug("Error during post-kill client disconnect", exc_info=True)
            self._connected = False
            self._client = None
            return

        await self._disconnect_unlocked()

    async def _disconnect_unlocked(self) -> None:
        """Disconnect without acquiring lock (called from within locked context)."""
        self.hook_state.client_interrupter = None
        self.hook_state.acp_tool_token = None  # ops-826.4: OBS tools end with the Antigravity process
        if self._client is not None:
            try:
                await self._client.disconnect()
            except Exception:
                logger.debug("Error during client disconnect", exc_info=True)
            self._connected = False
        self._client = None

    def reset(self) -> None:
        """Reset for a fresh start after memory flush."""
        self._session_id = None
        self._built_model = None
        self.last_activity = None
        # Mark client as stale — next get_client() will create fresh
        self._connected = False
        self._client = None
        self.hook_state.client_interrupter = None

    async def reconnect(self) -> ClaudeSDKClient:
        """Reconnect to an existing session after a mid-stream error.

        Preserves session_id so the CLI subprocess's conversation history
        is retained, but creates a fresh Python-side client with
        ``resume=session_id``.

        Raises ``RuntimeError`` if no session_id exists to reconnect to.
        """
        if self._session_id is None:
            raise RuntimeError("Cannot reconnect: no session_id")

        async with self._lock:
            await self._disconnect_unlocked()
            # Ensure should_resume() returns True for the new options build.
            self.last_activity = time.time()
            options = self._build_options()
            return await self._connect_client_with_retry(options=options)

    # CACHE-PREFIX WARNING: forks away from a synthetic API-error tail; the new
    # session's first request must still be an append of the last good request.
    # A break is silent: no error, the API just re-bills the whole conversation.
    # Live check: scripts/cache_regression.py poisoned_recovery (docs/cache-proxy-safety.md).
    async def recover_poisoned_session_if_needed(self) -> tuple[str, str, str] | None:
        """Fork away from a synthetic API-error JSONL tail before resuming.

        Returns ``(old_session_id, new_session_id, recovery_uuid)`` when a new
        session was created. The original JSONL is left untouched.
        """
        if not self._session_id:
            return None

        from obs_agent.jsonl_fork import fork_session_jsonl
        from obs_agent.jsonl_health import resolve_safe_jsonl_target

        target = resolve_safe_jsonl_target(
            session_id=self._session_id,
            cwd=self.config.vault_path,
            preferred_uuid=None,
        )
        if target is None or not target.health.needs_recovery or not target.target_uuid:
            return None

        async with self._lock:
            old_session_id = self._session_id
            # The session may have changed while waiting on the lock.
            if not old_session_id:
                return None
            target = resolve_safe_jsonl_target(
                session_id=old_session_id,
                cwd=self.config.vault_path,
                preferred_uuid=None,
            )
            if target is None or not target.health.needs_recovery or not target.target_uuid:
                return None
            await self._disconnect_unlocked()
            import uuid

            new_session_id = fork_session_jsonl(
                session_id=old_session_id,
                target_uuid=target.target_uuid,
                cwd=self.config.vault_path,
                new_session_id=str(uuid.uuid4()),
            )
            logger.warning(
                "Recovered poisoned session JSONL old_session_id=%s new_session_id=%s "
                "recovery_uuid=%s reason=%s first_unsafe=%s first_poison=%s",
                old_session_id,
                new_session_id,
                target.target_uuid,
                target.health.unsafe_tail_reason,
                target.health.first_unsafe_tail_uuid,
                target.health.first_poison_uuid,
            )
            old_model = session_model(old_session_id)
            if old_model:
                record_session_model(new_session_id, old_model, replace=True)  # same conversation, same model
            self._session_id = new_session_id
            self.last_activity = time.time()
            _event_tap.emit("recovery", source="poisoned_session", outcome="forked", old_session_id=old_session_id, session_id=new_session_id, reason=target.health.unsafe_tail_reason, agent_name=self._sdk_env_overrides.get("CLAUDE_CODE_AGENT_NAME"), team=self._sdk_env_overrides.get("CLAUDE_CODE_TEAM_NAME"))
            return old_session_id, new_session_id, target.target_uuid

    async def soft_reset(self) -> None:
        """Disconnect client but preserve session_id for future reconnect.

        Used after recoverable errors where the next user message should
        silently reconnect to the same conversation.
        """
        await self.disconnect()
        # NOTE: session_id and last_activity are intentionally NOT cleared.

    async def async_reset(self) -> None:
        """Async reset that also disconnects the client cleanly."""
        await self.disconnect()
        self._session_id = None
        self._built_model = None
        self.last_activity = None
