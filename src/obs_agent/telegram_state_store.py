"""SQLite-backed persistence for Telegram runtime route/session/message state."""

from __future__ import annotations

import json
import logging
import os
import sqlite3
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Iterator
from pathlib import Path


def _route_key(chat_id: int, thread_id: int | None) -> str:
    thread_token = "none" if thread_id is None else str(thread_id)
    return f"{chat_id}:{thread_token}"


logger = logging.getLogger("obs_agent.telegram_state_store")

@dataclass(frozen=True)
class PersistedRouteState:
    chat_id: int
    thread_id: int | None
    session_id: str | None
    topic_title: str | None
    topic_icon_custom_emoji_id: str | None
    child_fork_count: int
    child_fork_base_title: str | None
    notify_on_completion: bool
    last_inbound_message_id: int | None
    agent_lineage: tuple[str, ...] | None = None
    pending_obs_bootstrap: str | None = None
    model_override: str | None = None
    user_hooks_json: str | None = None
    effort_override: str | None = None
    explicit_env_json: str | None = None
    spark_night_pi: bool = False
    idle_reset_pending: bool = False
    # The stored choice as given (an alias follows the newest version at each new
    # session); model_override keeps the resolved id the session runs on, which
    # scripts outside OBS read.
    model_request: str | None = None
    # The model_override value written together with model_request (rollback detection).
    model_request_for: str | None = None


@dataclass(frozen=True)
class PersistedMessageBinding:
    chat_id: int
    message_id: int
    session_id: str
    jsonl_uuid: str
    role: str
    route_chat_id: int
    route_thread_id: int | None


@dataclass(frozen=True)
class PersistedSystemMessage:
    chat_id: int
    message_id: int
    route_chat_id: int
    route_thread_id: int | None


@dataclass(frozen=True)
class PersistedTeamWorkerState:
    team_name: str
    agent_name: str
    task_id: str
    child_chat_id: int
    child_thread_id: int | None
    child_session_id: str
    description: str | None
    status: str
    idle_ready: bool


@dataclass(frozen=True)
class PersistedTaskHandleState:
    task_id: str
    parent_chat_id: int
    parent_thread_id: int | None
    parent_session_id_at_launch: str | None
    parent_source_uuid: str | None
    child_chat_id: int
    child_thread_id: int | None
    child_session_id: str
    description: str | None
    status: str
    is_fork: bool
    launch_tool_name: str
    team_name: str | None
    agent_name: str | None
    idle_ready: bool
    terminal_request: str | None
    result_text: str | None
    error: str | None
    timeout_ms: int | None
    max_turns: int | None
    launch_parent_message_id: int | None
    launch_child_message_id: int | None
    child_completion_message_id: int | None
    parent_callback_message_id: int | None
    created_at: float
    completed_at: float | None
    notify_parent_on_completion: bool = True
    hold_parent_notice: bool = False
    parent_callback_discarded: bool = False


@dataclass(frozen=True)
class PersistedTopicSchedule:
    schedule_id: str
    chat_id: int
    thread_id: int | None
    description: str | None
    schedule_mode: str
    cron_expr: str | None
    trigger_kind: str
    interval_seconds: int | None
    prompt: str
    run_mode: str
    recurring: bool
    enabled: bool
    run_count: int
    max_runs: int | None
    from_ts: float | None
    until_ts: float | None
    inherit_mode: str
    next_run_at: float | None
    last_run_at: float | None
    last_success_at: float | None
    last_error: str | None
    max_retry_attempts: int
    retry_delay_seconds: int
    retry_attempt_count: int
    prompt_file: str | None = None
    generation: str = ''


@dataclass(frozen=True)
class TelegramStateSnapshot:
    route_states: list[PersistedRouteState] = field(default_factory=list)
    message_bindings: list[PersistedMessageBinding] = field(default_factory=list)
    system_messages: list[PersistedSystemMessage] = field(default_factory=list)
    session_heads: dict[str, str] = field(default_factory=dict)
    team_worker_states: list[PersistedTeamWorkerState] = field(default_factory=list)
    task_handle_states: list[PersistedTaskHandleState] = field(default_factory=list)
    topic_schedules: list[PersistedTopicSchedule] = field(default_factory=list)


class TelegramStateStore:
    """Minimal write-through persistence for Telegram runtime mapping state."""

    def __init__(self, db_path: Path) -> None:
        self._db_path = Path(db_path)
        self._conn: sqlite3.Connection | None = None

    def initialize(self) -> None:
        if self._conn is not None:
            return
        configured_wal = os.environ.get("OBS_TELEGRAM_STATE_WAL_PATH")
        if configured_wal:
            expected_wal = Path(f"{self._db_path}-wal")
            if Path(configured_wal) != expected_wal:
                raise ValueError(
                    "OBS_TELEGRAM_STATE_WAL_PATH must equal the SQLite-derived <db>-wal path"
                )
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(self._db_path, timeout=30, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        self._conn = conn
        self._create_schema()

    def close(self) -> None:
        if self._conn is None:
            return
        self._conn.close()
        self._conn = None

    def _require_conn(self) -> sqlite3.Connection:
        if self._conn is None:
            raise RuntimeError("TelegramStateStore is not initialized")
        return self._conn

    @contextmanager
    def transaction(self, *, on_disk: bool = False) -> Iterator[None]:
        """Group writes into one commit (ops-1028.3: restore wrote ~50k rows one
        autocommit at a time). Nested use joins the outer transaction.
        ``on_disk``: it outlives a power cut too when this returns (obs-137.8)."""
        conn = self._require_conn()
        if conn.in_transaction:
            yield
            return
        if on_disk:
            conn.execute("PRAGMA synchronous=FULL")
        try:
            conn.execute("BEGIN")
            yield
            conn.execute("COMMIT")
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        finally:
            if on_disk:
                conn.execute("PRAGMA synchronous=NORMAL")

    @staticmethod
    def _decode_lineage_json(raw: object) -> tuple[str, ...] | None:
        if raw is None:
            return None
        try:
            loaded = json.loads(str(raw))
        except Exception:
            return None
        if not isinstance(loaded, list):
            return None
        lineage = tuple(str(item).strip() for item in loaded if str(item).strip())
        return lineage or None

    def _create_schema(self) -> None:
        conn = self._require_conn()
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS route_state (
                route_key TEXT PRIMARY KEY,
                chat_id INTEGER NOT NULL,
                thread_id INTEGER,
                session_id TEXT,
                topic_title TEXT,
                topic_icon_custom_emoji_id TEXT,
                child_fork_count INTEGER NOT NULL DEFAULT 0,
                child_fork_base_title TEXT,
                notify_on_completion INTEGER NOT NULL DEFAULT 1,
                last_inbound_message_id INTEGER,
                agent_lineage_json TEXT,
                pending_obs_bootstrap TEXT,
                model_override TEXT,
                user_hooks_json TEXT,
                effort_override TEXT,
                updated_at REAL NOT NULL
            );

            CREATE TABLE IF NOT EXISTS message_binding (
                chat_id INTEGER NOT NULL,
                message_id INTEGER NOT NULL,
                session_id TEXT NOT NULL,
                jsonl_uuid TEXT NOT NULL,
                role TEXT NOT NULL,
                route_key TEXT NOT NULL,
                route_chat_id INTEGER NOT NULL,
                route_thread_id INTEGER,
                updated_at REAL NOT NULL,
                PRIMARY KEY (chat_id, message_id)
            );
            CREATE INDEX IF NOT EXISTS idx_message_binding_route_key
                ON message_binding(route_key);
            CREATE INDEX IF NOT EXISTS idx_message_binding_session_uuid
                ON message_binding(session_id, jsonl_uuid);

            CREATE TABLE IF NOT EXISTS session_head (
                session_id TEXT PRIMARY KEY,
                jsonl_uuid TEXT NOT NULL,
                updated_at REAL NOT NULL
            );

            CREATE TABLE IF NOT EXISTS system_message (
                chat_id INTEGER NOT NULL,
                message_id INTEGER NOT NULL,
                route_key TEXT NOT NULL,
                route_chat_id INTEGER NOT NULL,
                route_thread_id INTEGER,
                updated_at REAL NOT NULL,
                PRIMARY KEY (chat_id, message_id)
            );
            CREATE INDEX IF NOT EXISTS idx_system_message_route_key
                ON system_message(route_key);

            CREATE TABLE IF NOT EXISTS team_worker_state (
                team_name TEXT NOT NULL,
                agent_name TEXT NOT NULL,
                task_id TEXT NOT NULL,
                child_chat_id INTEGER NOT NULL,
                child_thread_id INTEGER,
                child_session_id TEXT NOT NULL,
                description TEXT,
                status TEXT NOT NULL,
                idle_ready INTEGER NOT NULL DEFAULT 0,
                updated_at REAL NOT NULL,
                PRIMARY KEY (team_name, agent_name)
            );
            CREATE UNIQUE INDEX IF NOT EXISTS idx_team_worker_state_task_id
                ON team_worker_state(task_id);
            CREATE INDEX IF NOT EXISTS idx_team_worker_state_route
                ON team_worker_state(child_chat_id, child_thread_id);

            CREATE TABLE IF NOT EXISTS task_handle_state (
                task_id TEXT PRIMARY KEY,
                parent_chat_id INTEGER NOT NULL,
                parent_thread_id INTEGER,
                parent_session_id_at_launch TEXT,
                parent_source_uuid TEXT,
                child_chat_id INTEGER NOT NULL,
                child_thread_id INTEGER,
                child_session_id TEXT NOT NULL,
                description TEXT,
                status TEXT NOT NULL,
                is_fork INTEGER NOT NULL DEFAULT 1,
                launch_tool_name TEXT NOT NULL DEFAULT 'ForkTask',
                team_name TEXT,
                agent_name TEXT,
                idle_ready INTEGER NOT NULL DEFAULT 0,
                terminal_request TEXT,
                result_text TEXT,
                error TEXT,
                timeout_ms INTEGER,
                max_turns INTEGER,
                launch_parent_message_id INTEGER,
                launch_child_message_id INTEGER,
                child_completion_message_id INTEGER,
                parent_callback_message_id INTEGER,
                created_at REAL NOT NULL,
                completed_at REAL,
                updated_at REAL NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_task_handle_state_child_route
                ON task_handle_state(child_chat_id, child_thread_id);
            CREATE INDEX IF NOT EXISTS idx_task_handle_state_parent_route
                ON task_handle_state(parent_chat_id, parent_thread_id);

            -- vault-6dmhk.1: one row per admitted launch call (AgentTask new or resume, or an
            -- external launch), keyed by the exact identifier the admission hook logged
            -- (the CLI tool_use_id, or the control request's idempotency key). A handle can
            -- have several attempts (resumes); a restart restores a handle without a new attempt.
            CREATE TABLE IF NOT EXISTS launch_attempt (
                attempt_key TEXT NOT NULL,
                key_kind TEXT NOT NULL,
                task_id TEXT NOT NULL,
                launch_kind TEXT NOT NULL,
                parent_session_id TEXT,
                display_name TEXT,
                requested_model TEXT,
                effective_model TEXT,
                recorded_at REAL NOT NULL,
                PRIMARY KEY (attempt_key, key_kind)
            );
            CREATE INDEX IF NOT EXISTS idx_launch_attempt_task_id
                ON launch_attempt(task_id);
            CREATE INDEX IF NOT EXISTS idx_launch_attempt_recorded_at
                ON launch_attempt(recorded_at);
            -- vault-6dmhk.1: each time a restart restored a handle from task_handle_state.
            CREATE TABLE IF NOT EXISTS task_handle_restore (
                task_id TEXT NOT NULL,
                restored_at REAL NOT NULL,
                PRIMARY KEY (task_id, restored_at)
            );

            CREATE TABLE IF NOT EXISTS topic_schedule (
                schedule_id TEXT PRIMARY KEY,
                route_key TEXT NOT NULL,
                chat_id INTEGER NOT NULL,
                thread_id INTEGER,
                description TEXT,
                schedule_mode TEXT NOT NULL DEFAULT 'interval',
                cron_expr TEXT,
                trigger_kind TEXT NOT NULL,
                interval_seconds INTEGER,
                prompt TEXT NOT NULL,
                run_mode TEXT NOT NULL,
                recurring INTEGER NOT NULL DEFAULT 1,
                enabled INTEGER NOT NULL DEFAULT 1,
                run_count INTEGER NOT NULL DEFAULT 0,
                max_runs INTEGER,
                from_ts REAL,
                until_ts REAL,
                inherit_mode TEXT NOT NULL DEFAULT 'none',
                next_run_at REAL,
                last_run_at REAL,
                last_success_at REAL,
                last_error TEXT,
                max_retry_attempts INTEGER NOT NULL DEFAULT 0,
                retry_delay_seconds INTEGER NOT NULL DEFAULT 30,
                retry_attempt_count INTEGER NOT NULL DEFAULT 0,
                updated_at REAL NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_topic_schedule_route_key
                ON topic_schedule(route_key);
            CREATE INDEX IF NOT EXISTS idx_topic_schedule_due
                ON topic_schedule(enabled, next_run_at);
            """
        )
        self._ensure_column_exists(
            table="topic_schedule",
            column="schedule_mode",
            declaration="TEXT NOT NULL DEFAULT 'interval'",
        )
        self._ensure_column_exists(
            table="topic_schedule",
            column="from_ts",
            declaration="REAL",
        )
        self._ensure_column_exists(
            table="topic_schedule",
            column="max_retry_attempts",
            declaration="INTEGER NOT NULL DEFAULT 0",
        )
        self._ensure_column_exists(
            table="topic_schedule",
            column="retry_delay_seconds",
            declaration="INTEGER NOT NULL DEFAULT 30",
        )
        self._ensure_column_exists(
            table="topic_schedule",
            column="retry_attempt_count",
            declaration="INTEGER NOT NULL DEFAULT 0",
        )
        self._ensure_column_exists(table='topic_schedule', column='generation', declaration="TEXT NOT NULL DEFAULT ''")
        # vault-wlh: a schedule may carry a prompt file read at every fire.
        self._ensure_column_exists(
            table="topic_schedule",
            column="prompt_file",
            declaration="TEXT",
        )
        self._ensure_column_exists(
            table="route_state",
            column="agent_lineage_json",
            declaration="TEXT",
        )
        self._ensure_column_exists(
            table="route_state",
            column="pending_obs_bootstrap",
            declaration="TEXT",
        )
        self._ensure_column_exists(
            table="route_state",
            column="model_override",
            declaration="TEXT",
        )
        self._ensure_column_exists(
            table="route_state",
            column="model_request",
            declaration="TEXT",
        )
        self._ensure_column_exists(
            table="route_state",
            column="model_request_for",
            declaration="TEXT",
        )
        self._ensure_column_exists(
            table="route_state",
            column="user_hooks_json",
            declaration="TEXT",
        )
        self._ensure_column_exists(
            table="route_state",
            column="effort_override",
            declaration="TEXT",
        )
        self._ensure_column_exists(
            table="route_state",
            column="explicit_env_json",
            declaration="TEXT",
        )
        self._ensure_column_exists(
            table="route_state",
            column="spark_night_pi",
            declaration="INTEGER NOT NULL DEFAULT 0",
        )
        self._ensure_column_exists(
            table="route_state",
            column="idle_reset_pending",
            declaration="INTEGER NOT NULL DEFAULT 0",
        )
        self._ensure_column_exists(
            table="task_handle_state",
            column="notify_parent_on_completion",
            declaration="INTEGER NOT NULL DEFAULT 1",
        )
        self._ensure_column_exists(
            table="task_handle_state",
            column="hold_parent_notice",
            declaration="INTEGER NOT NULL DEFAULT 0",
        )
        self._ensure_column_exists(
            table="task_handle_state",
            column="parent_callback_discarded",
            declaration="INTEGER NOT NULL DEFAULT 0",
        )
        # Completion summaries are now always-on across all topic types.
        conn.execute(
            """
            UPDATE route_state
            SET notify_on_completion = 1
            WHERE notify_on_completion != 1
            """
        )
        conn.execute(
            "CREATE TABLE IF NOT EXISTS session_model (session_id TEXT PRIMARY KEY, model TEXT NOT NULL, recorded_at REAL NOT NULL)"
        )
        conn.execute(
            "CREATE TABLE IF NOT EXISTS session_effort (session_id TEXT PRIMARY KEY, effort TEXT NOT NULL, recorded_at REAL NOT NULL)"
        )
        self._migrate_model_requests_once()

    # Versions that an alias resolved to before 2026-12-23 and the alias that now
    # follows their line. Rows stored with one of these became pinned only because
    # OBS stored the resolved id; the one-time migration below gives them their alias
    # back, so they move to the newest version at their next new session (Daniel
    # 2026-12-12: "I want default to always be latest model"). A running session keeps
    # its version (SessionManager.effective_model). Anything else stays pinned.
    _LEGACY_ALIAS_TARGETS = {
        "claude-opus-5-5": "opus",
        "claude-opus-5-6": "opus",
        "claude-sonnet-5-5": "sonnet",
        "claude-sonnet-5-6": "sonnet",
        "claude-haiku-5-5": "haiku",
        "claude-fable-5-2": "fable",
        "claude-mythos-5-2": "mythos",
        "gpt-6.1-terra": "terra",
        "gpt-6.2-sol": "sol",
        "gpt-6-luna": "luna",
        "gpt-6.3-astra": "astra",
        "gemini-4-hydrogen": "gemini",
        "local-sparks-glm-5.3-flash-uncensored": "glm",
    }

    def _migrate_model_requests_once(self) -> None:
        conn = self._require_conn()
        conn.execute("CREATE TABLE IF NOT EXISTS obs_migration (name TEXT PRIMARY KEY, done_at REAL NOT NULL)")
        name = "model_request_aliases_20261223"
        if conn.execute("SELECT 1 FROM obs_migration WHERE name=?", (name,)).fetchone():
            return
        from obs_agent.config import split_context_suffix

        moved = 0
        conn.execute("BEGIN IMMEDIATE")
        try:
            # A route whose launch named a full id chose that version on purpose: it stays pinned.
            from obs_agent.config import is_floating_alias

            deliberate: set[str] = set()
            for row in conn.execute(
                "SELECT t.child_chat_id, t.child_thread_id, a.requested_model FROM launch_attempt a "
                "JOIN task_handle_state t ON t.task_id = a.task_id WHERE a.requested_model IS NOT NULL"
            ):
                requested = str(row["requested_model"]).strip()
                if requested and requested.lower() not in ("inherit", "source") and not is_floating_alias(requested):
                    deliberate.add(_route_key(int(row["child_chat_id"]), row["child_thread_id"]))
            rows = conn.execute(
                "SELECT route_key, model_override FROM route_state "
                "WHERE model_request IS NULL AND model_override IS NOT NULL"
            ).fetchall()
            for row in rows:
                stored = str(row["model_override"])
                if row["route_key"] in deliberate:
                    continue
                try:
                    clean, _ctx = split_context_suffix(stored)
                except ValueError:
                    continue
                alias = self._LEGACY_ALIAS_TARGETS.get(clean.strip().lower())
                if alias is None:
                    continue
                conn.execute(
                    "UPDATE route_state SET model_request=?, model_request_for=? WHERE route_key=?",
                    (alias + stored.strip()[len(clean.strip()):], stored, row["route_key"]),
                )
                moved += 1
            conn.execute("INSERT INTO obs_migration (name, done_at) VALUES (?, ?)", (name, time.time()))
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
        logger.info("[model_request] one-time alias migration: %d routes follow their alias", moved)

    def _ensure_column_exists(self, *, table: str, column: str, declaration: str) -> None:
        conn = self._require_conn()
        rows = conn.execute(f"PRAGMA table_info({table})").fetchall()
        if any(str(row["name"]) == column for row in rows):
            return
        conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {declaration}")

    def prune(self, *, retention_days: int) -> None:
        conn = self._require_conn()
        days = max(int(retention_days), 0)
        if days <= 0:
            return
        cutoff = time.time() - (days * 24 * 60 * 60)
        for table in (
            "route_state",
            "message_binding",
            "session_head",
            "system_message",
            "team_worker_state",
            "task_handle_state",
            "topic_schedule",
        ):
            conn.execute(f"DELETE FROM {table} WHERE updated_at < ?", (cutoff,))
        conn.execute("DELETE FROM launch_attempt WHERE recorded_at < ?", (cutoff,))
        conn.execute("DELETE FROM task_handle_restore WHERE restored_at < ?", (cutoff,))

    def load_snapshot(self) -> TelegramStateSnapshot:
        conn = self._require_conn()
        route_rows = conn.execute(
            """
            SELECT
                chat_id,
                thread_id,
                session_id,
                topic_title,
                topic_icon_custom_emoji_id,
                child_fork_count,
                child_fork_base_title,
                notify_on_completion,
                last_inbound_message_id,
                agent_lineage_json,
                pending_obs_bootstrap,
                model_override,
                user_hooks_json,
                effort_override,
                explicit_env_json,
                spark_night_pi,
                idle_reset_pending,
                model_request,
                model_request_for
            FROM route_state
            ORDER BY updated_at ASC
            """
        ).fetchall()
        binding_rows = conn.execute(
            """
            SELECT
                chat_id,
                message_id,
                session_id,
                jsonl_uuid,
                role,
                route_chat_id,
                route_thread_id
            FROM message_binding
            ORDER BY updated_at ASC
            """
        ).fetchall()
        system_rows = conn.execute(
            """
            SELECT
                chat_id,
                message_id,
                route_chat_id,
                route_thread_id
            FROM system_message
            ORDER BY updated_at ASC
            """
        ).fetchall()
        head_rows = conn.execute(
            "SELECT session_id, jsonl_uuid FROM session_head"
        ).fetchall()
        team_worker_rows = conn.execute(
            """
            SELECT
                team_name,
                agent_name,
                task_id,
                child_chat_id,
                child_thread_id,
                child_session_id,
                description,
                status,
                idle_ready
            FROM team_worker_state
            ORDER BY updated_at ASC
            """
        ).fetchall()
        task_handle_rows = conn.execute(
            """
            SELECT
                task_id,
                parent_chat_id,
                parent_thread_id,
                parent_session_id_at_launch,
                parent_source_uuid,
                child_chat_id,
                child_thread_id,
                child_session_id,
                description,
                status,
                is_fork,
                launch_tool_name,
                team_name,
                agent_name,
                idle_ready,
                terminal_request,
                result_text,
                error,
                timeout_ms,
                max_turns,
                launch_parent_message_id,
                launch_child_message_id,
                child_completion_message_id,
                parent_callback_message_id,
                created_at,
                completed_at,
                notify_parent_on_completion,
                hold_parent_notice,
                parent_callback_discarded
            FROM task_handle_state
            ORDER BY updated_at ASC
            """
        ).fetchall()
        schedule_rows = conn.execute(
            """
            SELECT
                schedule_id,
                chat_id,
                thread_id,
                description,
                schedule_mode,
                cron_expr,
                trigger_kind,
                interval_seconds,
                prompt,
                run_mode,
                recurring,
                enabled,
                run_count,
                max_runs,
                from_ts,
                until_ts,
                inherit_mode,
                next_run_at,
                last_run_at,
                last_success_at,
                last_error,
                max_retry_attempts,
                retry_delay_seconds,
                retry_attempt_count,
                prompt_file, generation
            FROM topic_schedule
            ORDER BY updated_at ASC
            """
        ).fetchall()

        route_states = [
            PersistedRouteState(
                chat_id=int(row["chat_id"]),
                thread_id=int(row["thread_id"]) if row["thread_id"] is not None else None,
                session_id=str(row["session_id"]) if row["session_id"] else None,
                topic_title=str(row["topic_title"]) if row["topic_title"] else None,
                topic_icon_custom_emoji_id=(
                    str(row["topic_icon_custom_emoji_id"])
                    if row["topic_icon_custom_emoji_id"]
                    else None
                ),
                child_fork_count=max(int(row["child_fork_count"] or 0), 0),
                child_fork_base_title=(
                    str(row["child_fork_base_title"]) if row["child_fork_base_title"] else None
                ),
                notify_on_completion=bool(int(row["notify_on_completion"] or 0)),
                last_inbound_message_id=(
                    int(row["last_inbound_message_id"])
                    if row["last_inbound_message_id"] is not None
                    else None
                ),
                agent_lineage=self._decode_lineage_json(row["agent_lineage_json"]),
                pending_obs_bootstrap=(
                    str(row["pending_obs_bootstrap"])
                    if row["pending_obs_bootstrap"]
                    else None
                ),
                model_override=(
                    str(row["model_override"])
                    if row["model_override"]
                    else None
                ),
                model_request=str(row["model_request"]) if row["model_request"] else None,
                model_request_for=str(row["model_request_for"]) if row["model_request_for"] else None,
                effort_override=str(row["effort_override"]) if row["effort_override"] else None,
                user_hooks_json=(
                    str(row["user_hooks_json"])
                    if row["user_hooks_json"]
                    else None
                ),
                explicit_env_json=(
                    str(row["explicit_env_json"])
                    if row["explicit_env_json"]
                    else None
                ),
                spark_night_pi=row["spark_night_pi"] == 1,
                idle_reset_pending=row["idle_reset_pending"] == 1,
            )
            for row in route_rows
        ]
        message_bindings = [
            PersistedMessageBinding(
                chat_id=int(row["chat_id"]),
                message_id=int(row["message_id"]),
                session_id=str(row["session_id"]),
                jsonl_uuid=str(row["jsonl_uuid"]),
                role=str(row["role"]),
                route_chat_id=int(row["route_chat_id"]),
                route_thread_id=(
                    int(row["route_thread_id"]) if row["route_thread_id"] is not None else None
                ),
            )
            for row in binding_rows
        ]
        system_messages = [
            PersistedSystemMessage(
                chat_id=int(row["chat_id"]),
                message_id=int(row["message_id"]),
                route_chat_id=int(row["route_chat_id"]),
                route_thread_id=(
                    int(row["route_thread_id"]) if row["route_thread_id"] is not None else None
                ),
            )
            for row in system_rows
        ]
        session_heads = {
            str(row["session_id"]): str(row["jsonl_uuid"])
            for row in head_rows
            if row["session_id"] and row["jsonl_uuid"]
        }
        team_worker_states = [
            PersistedTeamWorkerState(
                team_name=str(row["team_name"]),
                agent_name=str(row["agent_name"]),
                task_id=str(row["task_id"]),
                child_chat_id=int(row["child_chat_id"]),
                child_thread_id=(
                    int(row["child_thread_id"]) if row["child_thread_id"] is not None else None
                ),
                child_session_id=str(row["child_session_id"]),
                description=str(row["description"]) if row["description"] else None,
                status=str(row["status"]),
                idle_ready=bool(int(row["idle_ready"] or 0)),
            )
            for row in team_worker_rows
            if row["team_name"] and row["agent_name"] and row["task_id"]
        ]
        task_handle_states = [
            PersistedTaskHandleState(
                task_id=str(row["task_id"]),
                parent_chat_id=int(row["parent_chat_id"]),
                parent_thread_id=(
                    int(row["parent_thread_id"]) if row["parent_thread_id"] is not None else None
                ),
                parent_session_id_at_launch=(
                    str(row["parent_session_id_at_launch"])
                    if row["parent_session_id_at_launch"]
                    else None
                ),
                parent_source_uuid=(
                    str(row["parent_source_uuid"]) if row["parent_source_uuid"] else None
                ),
                child_chat_id=int(row["child_chat_id"]),
                child_thread_id=(
                    int(row["child_thread_id"]) if row["child_thread_id"] is not None else None
                ),
                child_session_id=str(row["child_session_id"]),
                description=str(row["description"]) if row["description"] else None,
                status=str(row["status"] or "completed"),
                is_fork=bool(int(row["is_fork"] or 0)),
                launch_tool_name=str(row["launch_tool_name"] or "ForkTask"),
                team_name=str(row["team_name"]) if row["team_name"] else None,
                agent_name=str(row["agent_name"]) if row["agent_name"] else None,
                idle_ready=bool(int(row["idle_ready"] or 0)),
                terminal_request=str(row["terminal_request"]) if row["terminal_request"] else None,
                result_text=str(row["result_text"]) if row["result_text"] else None,
                error=str(row["error"]) if row["error"] else None,
                timeout_ms=int(row["timeout_ms"]) if row["timeout_ms"] is not None else None,
                max_turns=int(row["max_turns"]) if row["max_turns"] is not None else None,
                launch_parent_message_id=(
                    int(row["launch_parent_message_id"])
                    if row["launch_parent_message_id"] is not None
                    else None
                ),
                launch_child_message_id=(
                    int(row["launch_child_message_id"])
                    if row["launch_child_message_id"] is not None
                    else None
                ),
                child_completion_message_id=(
                    int(row["child_completion_message_id"])
                    if row["child_completion_message_id"] is not None
                    else None
                ),
                parent_callback_message_id=(
                    int(row["parent_callback_message_id"])
                    if row["parent_callback_message_id"] is not None
                    else None
                ),
                created_at=float(row["created_at"] or 0.0),
                completed_at=float(row["completed_at"]) if row["completed_at"] is not None else None,
                notify_parent_on_completion=bool(row["notify_parent_on_completion"]),
                hold_parent_notice=bool(row["hold_parent_notice"]),
                parent_callback_discarded=bool(row["parent_callback_discarded"]),
            )
            for row in task_handle_rows
            if row["task_id"]
        ]
        topic_schedules = [
            PersistedTopicSchedule(
                schedule_id=str(row["schedule_id"]),
                chat_id=int(row["chat_id"]),
                thread_id=(
                    int(row["thread_id"]) if row["thread_id"] is not None else None
                ),
                description=str(row["description"]) if row["description"] else None,
                schedule_mode=str(row["schedule_mode"] or "interval"),
                cron_expr=str(row["cron_expr"]) if row["cron_expr"] else None,
                trigger_kind=str(row["trigger_kind"] or "interval"),
                interval_seconds=(
                    int(row["interval_seconds"])
                    if row["interval_seconds"] is not None
                    else None
                ),
                prompt=str(row["prompt"]),
                run_mode=str(row["run_mode"] or "continue"),
                recurring=bool(int(row["recurring"] or 0)),
                enabled=bool(int(row["enabled"] or 0)),
                run_count=max(int(row["run_count"] or 0), 0),
                max_runs=(
                    int(row["max_runs"])
                    if row["max_runs"] is not None
                    else None
                ),
                from_ts=(
                    float(row["from_ts"])
                    if row["from_ts"] is not None
                    else None
                ),
                until_ts=(
                    float(row["until_ts"])
                    if row["until_ts"] is not None
                    else None
                ),
                inherit_mode=str(row["inherit_mode"] or "none"),
                next_run_at=(
                    float(row["next_run_at"])
                    if row["next_run_at"] is not None
                    else None
                ),
                last_run_at=(
                    float(row["last_run_at"])
                    if row["last_run_at"] is not None
                    else None
                ),
                last_success_at=(
                    float(row["last_success_at"])
                    if row["last_success_at"] is not None
                    else None
                ),
                last_error=str(row["last_error"]) if row["last_error"] else None,
                max_retry_attempts=max(int(row["max_retry_attempts"] or 0), 0),
                retry_delay_seconds=max(int(row["retry_delay_seconds"] or 30), 1),
                retry_attempt_count=max(int(row["retry_attempt_count"] or 0), 0),
                prompt_file=str(row["prompt_file"]) if row["prompt_file"] else None,
                generation=row['generation'],
            )
            for row in schedule_rows
            if row["schedule_id"] and (row["prompt"] or row["prompt_file"])
        ]
        return TelegramStateSnapshot(
            route_states=route_states,
            message_bindings=message_bindings,
            system_messages=system_messages,
            session_heads=session_heads,
            team_worker_states=team_worker_states,
            task_handle_states=task_handle_states,
            topic_schedules=topic_schedules,
        )

    def upsert_route_state(
        self,
        *,
        chat_id: int,
        thread_id: int | None,
        session_id: str | None,
        topic_title: str | None,
        topic_icon_custom_emoji_id: str | None,
        child_fork_count: int,
        child_fork_base_title: str | None,
        notify_on_completion: bool,
        last_inbound_message_id: int | None,
        agent_lineage: tuple[str, ...] | None = None,
        pending_obs_bootstrap: str | None = None,
        model_override: str | None = None,
        user_hooks_json: str | None = None,
        effort_override: str | None = None,
        explicit_env_json: str | None = None,
        spark_night_pi: bool = False,
        idle_reset_pending: bool = False,
        model_request: str | None = None,
    ) -> None:
        conn = self._require_conn()
        now = time.time()
        route_key = _route_key(chat_id, thread_id)
        conn.execute(
            """
            INSERT INTO route_state (
                route_key,
                chat_id,
                thread_id,
                session_id,
                topic_title,
                topic_icon_custom_emoji_id,
                child_fork_count,
                child_fork_base_title,
                notify_on_completion,
                last_inbound_message_id,
                agent_lineage_json,
                pending_obs_bootstrap,
                model_override,
                user_hooks_json,
                effort_override,
                explicit_env_json,
                spark_night_pi,
                idle_reset_pending,
                model_request,
                model_request_for,
                updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(route_key) DO UPDATE SET
                session_id=excluded.session_id,
                topic_title=excluded.topic_title,
                topic_icon_custom_emoji_id=excluded.topic_icon_custom_emoji_id,
                child_fork_count=excluded.child_fork_count,
                child_fork_base_title=excluded.child_fork_base_title,
                notify_on_completion=excluded.notify_on_completion,
                last_inbound_message_id=excluded.last_inbound_message_id,
                agent_lineage_json=excluded.agent_lineage_json,
                pending_obs_bootstrap=excluded.pending_obs_bootstrap,
                model_override=excluded.model_override,
                user_hooks_json=excluded.user_hooks_json,
                effort_override=excluded.effort_override,
                explicit_env_json=excluded.explicit_env_json,
                spark_night_pi=excluded.spark_night_pi,
                idle_reset_pending=excluded.idle_reset_pending,
                model_request=excluded.model_request,
                model_request_for=excluded.model_request_for,
                updated_at=excluded.updated_at
            """,
            (
                route_key,
                chat_id,
                thread_id,
                session_id,
                topic_title,
                topic_icon_custom_emoji_id,
                max(int(child_fork_count), 0),
                child_fork_base_title,
                1 if notify_on_completion else 0,
                last_inbound_message_id,
                (
                    json.dumps(
                        [str(item).strip() for item in agent_lineage if str(item).strip()],
                        ensure_ascii=True,
                    )
                    if agent_lineage
                    else None
                ),
                pending_obs_bootstrap,
                model_override,
                user_hooks_json,
                effort_override,
                explicit_env_json,
                int(spark_night_pi),
                int(idle_reset_pending),
                model_request,
                model_override if model_request else None,
                now,
            ),
        )

    def load_session_effort(self, session_id: str) -> str | None:
        """The effort a session last ran at, also after its topic moved on."""
        row = self._require_conn().execute(
            "SELECT effort FROM session_effort WHERE session_id = ?", (session_id,)
        ).fetchone()
        return str(row["effort"]) if row else None

    def save_session_effort(self, session_id: str, effort: str) -> None:
        self._require_conn().execute(
            "INSERT INTO session_effort (session_id, effort, recorded_at) VALUES (?, ?, ?) "
            "ON CONFLICT(session_id) DO UPDATE SET effort=excluded.effort, recorded_at=excluded.recorded_at",
            (session_id, effort, time.time()),
        )

    def load_session_models(self) -> dict[str, str]:
        """The model each session runs on (SessionManager.effective_model keeps it for that session)."""
        conn = self._require_conn()
        return {str(r["session_id"]): str(r["model"]) for r in conn.execute("SELECT session_id, model FROM session_model")}

    def save_session_models(self, models: dict[str, str]) -> None:
        conn = self._require_conn()
        now = time.time()
        with self.transaction():
            conn.executemany(
                "INSERT INTO session_model (session_id, model, recorded_at) VALUES (?, ?, ?) "
                "ON CONFLICT(session_id) DO NOTHING",
                [(sid, model, now) for sid, model in models.items()],
            )

    def save_session_model(self, session_id: str, model: str) -> None:
        conn = self._require_conn()
        conn.execute(
            "INSERT INTO session_model (session_id, model, recorded_at) VALUES (?, ?, ?) "
            "ON CONFLICT(session_id) DO UPDATE SET model=excluded.model, recorded_at=excluded.recorded_at",
            (session_id, model, time.time()),
        )

    def delete_route_state(self, *, chat_id: int, thread_id: int | None) -> None:
        conn = self._require_conn()
        conn.execute(
            "DELETE FROM route_state WHERE route_key = ?",
            (_route_key(chat_id, thread_id),),
        )

    def upsert_message_binding(
        self,
        *,
        chat_id: int,
        message_id: int,
        session_id: str,
        jsonl_uuid: str,
        role: str,
        route_chat_id: int,
        route_thread_id: int | None,
    ) -> None:
        conn = self._require_conn()
        now = time.time()
        conn.execute(
            """
            INSERT INTO message_binding (
                chat_id,
                message_id,
                session_id,
                jsonl_uuid,
                role,
                route_key,
                route_chat_id,
                route_thread_id,
                updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(chat_id, message_id) DO UPDATE SET
                session_id=excluded.session_id,
                jsonl_uuid=excluded.jsonl_uuid,
                role=excluded.role,
                route_key=excluded.route_key,
                route_chat_id=excluded.route_chat_id,
                route_thread_id=excluded.route_thread_id,
                updated_at=excluded.updated_at
            """,
            (
                chat_id,
                message_id,
                session_id,
                jsonl_uuid,
                role,
                _route_key(route_chat_id, route_thread_id),
                route_chat_id,
                route_thread_id,
                now,
            ),
        )

    def delete_message_bindings_for_route(self, *, chat_id: int, thread_id: int | None) -> None:
        conn = self._require_conn()
        conn.execute(
            "DELETE FROM message_binding WHERE route_key = ?",
            (_route_key(chat_id, thread_id),),
        )

    def upsert_system_message(
        self,
        *,
        chat_id: int,
        message_id: int,
        route_chat_id: int,
        route_thread_id: int | None,
    ) -> None:
        conn = self._require_conn()
        now = time.time()
        conn.execute(
            """
            INSERT INTO system_message (
                chat_id,
                message_id,
                route_key,
                route_chat_id,
                route_thread_id,
                updated_at
            ) VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(chat_id, message_id) DO UPDATE SET
                route_key=excluded.route_key,
                route_chat_id=excluded.route_chat_id,
                route_thread_id=excluded.route_thread_id,
                updated_at=excluded.updated_at
            """,
            (
                chat_id,
                message_id,
                _route_key(route_chat_id, route_thread_id),
                route_chat_id,
                route_thread_id,
                now,
            ),
        )

    def delete_system_messages_for_route(self, *, chat_id: int, thread_id: int | None) -> None:
        conn = self._require_conn()
        conn.execute(
            "DELETE FROM system_message WHERE route_key = ?",
            (_route_key(chat_id, thread_id),),
        )

    # CACHE-PREFIX WARNING: session_head is the JSONL point forks and recoveries copy
    # from (decided in telegram.py, which carries the main warning). A stale or
    # wrong head makes a child start from different history than the parent's last
    # request. A break is silent: no error, the API just re-bills the whole conversation.
    # Live check: scripts/cache_regression.py parallel_fork recovery (docs/cache-proxy-safety.md).
    def upsert_session_head(self, *, session_id: str, jsonl_uuid: str) -> None:
        conn = self._require_conn()
        now = time.time()
        conn.execute(
            """
            INSERT INTO session_head (session_id, jsonl_uuid, updated_at)
            VALUES (?, ?, ?)
            ON CONFLICT(session_id) DO UPDATE SET
                jsonl_uuid=excluded.jsonl_uuid,
                updated_at=excluded.updated_at
            """,
            (session_id, jsonl_uuid, now),
        )

    def delete_session_head(self, *, session_id: str) -> None:
        conn = self._require_conn()
        conn.execute("DELETE FROM session_head WHERE session_id = ?", (session_id,))

    def upsert_team_worker_state(
        self,
        *,
        team_name: str,
        agent_name: str,
        task_id: str,
        child_chat_id: int,
        child_thread_id: int | None,
        child_session_id: str,
        description: str | None,
        status: str,
        idle_ready: bool,
    ) -> None:
        conn = self._require_conn()
        now = time.time()
        conn.execute(
            """
            INSERT INTO team_worker_state (
                team_name,
                agent_name,
                task_id,
                child_chat_id,
                child_thread_id,
                child_session_id,
                description,
                status,
                idle_ready,
                updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(team_name, agent_name) DO UPDATE SET
                task_id=excluded.task_id,
                child_chat_id=excluded.child_chat_id,
                child_thread_id=excluded.child_thread_id,
                child_session_id=excluded.child_session_id,
                description=excluded.description,
                status=excluded.status,
                idle_ready=excluded.idle_ready,
                updated_at=excluded.updated_at
            """,
            (
                team_name,
                agent_name,
                task_id,
                child_chat_id,
                child_thread_id,
                child_session_id,
                description,
                status,
                1 if idle_ready else 0,
                now,
            ),
        )

    def delete_team_worker_state(self, *, team_name: str, agent_name: str) -> None:
        conn = self._require_conn()
        conn.execute(
            "DELETE FROM team_worker_state WHERE team_name = ? AND agent_name = ?",
            (team_name, agent_name),
        )

    def delete_team_worker_state_by_task_id(self, *, task_id: str) -> None:
        conn = self._require_conn()
        conn.execute(
            "DELETE FROM team_worker_state WHERE task_id = ?",
            (task_id,),
        )

    def delete_team_worker_states_for_route(self, *, chat_id: int, thread_id: int | None) -> None:
        conn = self._require_conn()
        conn.execute(
            """
            DELETE FROM team_worker_state
            WHERE child_chat_id = ?
              AND (
                child_thread_id = ?
                OR (child_thread_id IS NULL AND ? IS NULL)
              )
            """,
            (chat_id, thread_id, thread_id),
        )

    def upsert_task_handle_state(
        self,
        *,
        task_id: str,
        parent_chat_id: int,
        parent_thread_id: int | None,
        parent_session_id_at_launch: str | None,
        parent_source_uuid: str | None,
        child_chat_id: int,
        child_thread_id: int | None,
        child_session_id: str,
        description: str | None,
        status: str,
        is_fork: bool,
        launch_tool_name: str,
        team_name: str | None,
        agent_name: str | None,
        idle_ready: bool,
        terminal_request: str | None,
        result_text: str | None,
        error: str | None,
        timeout_ms: int | None,
        max_turns: int | None,
        launch_parent_message_id: int | None,
        launch_child_message_id: int | None,
        child_completion_message_id: int | None,
        parent_callback_message_id: int | None,
        created_at: float,
        completed_at: float | None,
        notify_parent_on_completion: bool = True,
        hold_parent_notice: bool = False,
        parent_callback_discarded: bool = False,
    ) -> None:
        conn = self._require_conn()
        now = time.time()
        conn.execute(
            """
            INSERT INTO task_handle_state (
                task_id,
                parent_chat_id,
                parent_thread_id,
                parent_session_id_at_launch,
                parent_source_uuid,
                child_chat_id,
                child_thread_id,
                child_session_id,
                description,
                status,
                is_fork,
                launch_tool_name,
                team_name,
                agent_name,
                idle_ready,
                terminal_request,
                result_text,
                error,
                timeout_ms,
                max_turns,
                launch_parent_message_id,
                launch_child_message_id,
                child_completion_message_id,
                parent_callback_message_id,
                created_at,
                completed_at,
                updated_at,
                notify_parent_on_completion,
                hold_parent_notice,
                parent_callback_discarded
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(task_id) DO UPDATE SET
                parent_chat_id=excluded.parent_chat_id,
                parent_thread_id=excluded.parent_thread_id,
                parent_session_id_at_launch=excluded.parent_session_id_at_launch,
                parent_source_uuid=excluded.parent_source_uuid,
                child_chat_id=excluded.child_chat_id,
                child_thread_id=excluded.child_thread_id,
                child_session_id=excluded.child_session_id,
                description=excluded.description,
                status=excluded.status,
                is_fork=excluded.is_fork,
                launch_tool_name=excluded.launch_tool_name,
                team_name=excluded.team_name,
                agent_name=excluded.agent_name,
                idle_ready=excluded.idle_ready,
                terminal_request=excluded.terminal_request,
                result_text=excluded.result_text,
                error=excluded.error,
                timeout_ms=excluded.timeout_ms,
                max_turns=excluded.max_turns,
                launch_parent_message_id=excluded.launch_parent_message_id,
                launch_child_message_id=excluded.launch_child_message_id,
                child_completion_message_id=excluded.child_completion_message_id,
                parent_callback_message_id=excluded.parent_callback_message_id,
                created_at=excluded.created_at,
                completed_at=excluded.completed_at,
                updated_at=excluded.updated_at,
                notify_parent_on_completion=excluded.notify_parent_on_completion,
                hold_parent_notice=excluded.hold_parent_notice,
                parent_callback_discarded=excluded.parent_callback_discarded
            """,
            (
                task_id,
                parent_chat_id,
                parent_thread_id,
                parent_session_id_at_launch,
                parent_source_uuid,
                child_chat_id,
                child_thread_id,
                child_session_id,
                description,
                status,
                1 if is_fork else 0,
                launch_tool_name,
                team_name,
                agent_name,
                1 if idle_ready else 0,
                terminal_request,
                result_text,
                error,
                timeout_ms,
                max_turns,
                launch_parent_message_id,
                launch_child_message_id,
                child_completion_message_id,
                parent_callback_message_id,
                float(created_at),
                completed_at,
                now,
                1 if notify_parent_on_completion else 0,
                1 if hold_parent_notice else 0,
                1 if parent_callback_discarded else 0,
            ),
        )

    def record_launch_attempt(
        self,
        *,
        attempt_key: str,
        key_kind: str,
        task_id: str,
        launch_kind: str,
        parent_session_id: str | None = None,
        display_name: str | None = None,
        requested_model: str | None = None,
        effective_model: str | None = None,
    ) -> bool:
        """Persist one admitted launch call under the identifier the admission hook logged.

        Returns False when the key was already recorded (a retried call); the first
        record stays, so a duplicate never rebinds an attempt to another handle.
        """
        key = (attempt_key or "").strip()
        if not key:
            return False
        conn = self._require_conn()
        cur = conn.execute(
            """
            INSERT OR IGNORE INTO launch_attempt (
                attempt_key, key_kind, task_id, launch_kind, parent_session_id,
                display_name, requested_model, effective_model, recorded_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (key, key_kind, task_id, launch_kind, parent_session_id, display_name,
             requested_model, effective_model, time.time()),
        )
        return cur.rowcount > 0

    def record_task_handle_restore(self, *, task_id: str, restored_at: float | None = None) -> None:
        conn = self._require_conn()
        conn.execute(
            "INSERT OR IGNORE INTO task_handle_restore (task_id, restored_at) VALUES (?, ?)",
            (task_id, float(restored_at if restored_at is not None else time.time())),
        )

    def delete_task_handle_state(self, *, task_id: str) -> None:
        conn = self._require_conn()
        conn.execute("DELETE FROM task_handle_state WHERE task_id = ?", (task_id,))

    def delete_task_handle_states_for_route(self, *, chat_id: int, thread_id: int | None) -> list[str]:
        """Delete the handle rows of tasks whose own (child) topic is this route.

        vault-d66u: rows where this route is only the *parent* are kept. A parent's
        reset or topic loss does not end its children, which keep running in their
        own topics; deleting their rows made live children look lost. Returns the
        deleted task ids (logged by the caller).
        """
        conn = self._require_conn()
        where = """
            child_chat_id = ?
            AND (
                child_thread_id = ?
                OR (child_thread_id IS NULL AND ? IS NULL)
            )
        """
        params = (chat_id, thread_id, thread_id)
        task_ids = [row[0] for row in conn.execute(f"SELECT task_id FROM task_handle_state WHERE {where}", params)]
        conn.execute(f"DELETE FROM task_handle_state WHERE {where}", params)
        return task_ids

    def upsert_topic_schedule(
        self,
        *,
        schedule_id: str,
        chat_id: int,
        thread_id: int | None,
        description: str | None,
        schedule_mode: str,
        cron_expr: str | None,
        trigger_kind: str,
        interval_seconds: int | None,
        prompt: str,
        run_mode: str,
        recurring: bool,
        enabled: bool,
        run_count: int,
        max_runs: int | None,
        from_ts: float | None,
        until_ts: float | None,
        inherit_mode: str,
        next_run_at: float | None,
        last_run_at: float | None,
        last_success_at: float | None,
        last_error: str | None,
        max_retry_attempts: int,
        retry_delay_seconds: int,
        retry_attempt_count: int,
        prompt_file: str | None = None,
        generation: str = '',
    ) -> None:
        conn = self._require_conn()
        now = time.time()
        conn.execute(
            """
            INSERT INTO topic_schedule (
                schedule_id,
                route_key,
                chat_id,
                thread_id,
                description,
                schedule_mode,
                cron_expr,
                trigger_kind,
                interval_seconds,
                prompt,
                run_mode,
                recurring,
                enabled,
                run_count,
                max_runs,
                from_ts,
                until_ts,
                inherit_mode,
                next_run_at,
                last_run_at,
                last_success_at,
                last_error,
                max_retry_attempts,
                retry_delay_seconds,
                retry_attempt_count,
                prompt_file, generation,
                updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(schedule_id) DO UPDATE SET
                route_key=excluded.route_key,
                chat_id=excluded.chat_id,
                thread_id=excluded.thread_id,
                description=excluded.description,
                schedule_mode=excluded.schedule_mode,
                cron_expr=excluded.cron_expr,
                trigger_kind=excluded.trigger_kind,
                interval_seconds=excluded.interval_seconds,
                prompt=excluded.prompt,
                run_mode=excluded.run_mode,
                recurring=excluded.recurring,
                enabled=excluded.enabled,
                run_count=excluded.run_count,
                max_runs=excluded.max_runs,
                from_ts=excluded.from_ts,
                until_ts=excluded.until_ts,
                inherit_mode=excluded.inherit_mode,
                next_run_at=excluded.next_run_at,
                last_run_at=excluded.last_run_at,
                last_success_at=excluded.last_success_at,
                last_error=excluded.last_error,
                max_retry_attempts=excluded.max_retry_attempts,
                retry_delay_seconds=excluded.retry_delay_seconds,
                retry_attempt_count=excluded.retry_attempt_count,
                prompt_file=excluded.prompt_file,
                generation=excluded.generation,
                updated_at=excluded.updated_at
            """,
            (
                schedule_id,
                _route_key(chat_id, thread_id),
                chat_id,
                thread_id,
                description,
                schedule_mode,
                cron_expr,
                trigger_kind,
                interval_seconds,
                prompt,
                run_mode,
                1 if recurring else 0,
                1 if enabled else 0,
                max(int(run_count), 0),
                max_runs,
                from_ts,
                until_ts,
                inherit_mode,
                next_run_at,
                last_run_at,
                last_success_at,
                last_error,
                max(int(max_retry_attempts), 0),
                max(int(retry_delay_seconds), 1),
                max(int(retry_attempt_count), 0),
                prompt_file, generation,
                now,
            ),
        )

    def delete_topic_schedule(self, *, schedule_id: str) -> None:
        conn = self._require_conn()
        conn.execute("DELETE FROM topic_schedule WHERE schedule_id = ?", (schedule_id,))

    def delete_topic_schedules_for_route(self, *, chat_id: int, thread_id: int | None) -> None:
        conn = self._require_conn()
        conn.execute(
            "DELETE FROM topic_schedule WHERE route_key = ?",
            (_route_key(chat_id, thread_id),),
        )
