"""obs-145: the table ``telegram``, one row for each update Telegram handed over.

getUpdates results are written here before the library sees them, so before it
can confirm them. A row is ``new`` until the turn that took its message ended
(``done``) or a /stop came after it (``stopped``). After a hard crash every
``new`` and ``stopped`` row goes through the library's queue again: an agent
rather gets a message twice than not at all.

The table is the one the new binary creates in ``door.db`` (obs-cli
crates/core/src/base.rs), so it can take over without moving data. OBS creates
it here and leaves ``user_version`` alone, so the binary still adds its own
tables. ``message`` is the update's own message number. A part of a split text or
album also has, inside ``raw``, ``obs_lead``: the number of the message it
became part of, which is what queued input and restart snapshots carry. Design: vault "CLI Runtime/The new binary/Turns and the door",
section "Telegram's messages". Nothing here logs message content.
"""

from __future__ import annotations

import fcntl
import json
import logging
import os
import sqlite3
import time
from collections.abc import Iterable
from datetime import datetime, timezone
from pathlib import Path

logger = logging.getLogger("obs_agent.update_table")

ANY_TOPIC = object()
STOP_COMMANDS = ("stop", "stop_branch", "stop_tree")
MAX_TRIES = 3
_DONE_KEEP_SECONDS = 14 * 24 * 3600  # Telegram keeps an update for one day

# Word for word from obs-cli base.rs; tests/test_update_table.py compares them.
SCHEMA = """
CREATE TABLE IF NOT EXISTS telegram(
    bot TEXT NOT NULL, id INTEGER NOT NULL,
    chat INTEGER, topic INTEGER, message INTEGER,
    came TEXT NOT NULL, raw TEXT,
    state TEXT NOT NULL DEFAULT 'new',      -- 'new', 'stopped', 'done'
    tries INTEGER NOT NULL DEFAULT 0, why TEXT,
    PRIMARY KEY(bot, id)
);
CREATE INDEX IF NOT EXISTS undone ON telegram(bot) WHERE state <> 'done';
"""
# The message a row belongs to: itself, or the one it was joined to.
_LEAD = "COALESCE(json_extract(raw, '$.obs_lead'), message)"


def door_path() -> Path:
    """Where the new binary keeps it: in the folder ``projects`` of the conversations."""
    config = os.environ.get("CLAUDE_CONFIG_DIR") or str(Path.home() / ".claude")
    return Path(config) / "projects" / "door.db"


def _stamp(at: float) -> str:
    return datetime.fromtimestamp(at, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def command_of(message: dict) -> str | None:
    """The command a raw message starts with (as PTB's COMMAND filter sees it), without @bot."""
    text = message.get("text")
    entities = message.get("entities") or []
    if not text or not entities:
        return None
    first = entities[0]
    if first.get("type") != "bot_command" or first.get("offset") != 0:
        return None
    return text[1 : int(first.get("length") or 0)].split("@", 1)[0].lower()


def _topic_of(message: dict) -> int | None:
    """The topic TelegramBot._route_for_message would give this message."""
    thread = message.get("message_thread_id")
    if not isinstance(thread, int):
        thread = (message.get("reply_to_message") or {}).get("message_thread_id")
    return thread if isinstance(thread, int) else None


def mark_done(conn: sqlite3.Connection, bot: str, chat: int, leads: Iterable, why: str) -> None:
    """Set every update of these messages to ``done``. Never commits: the caller's step decides.

    ``leads`` are what ``QueuedMessage.telegram_message_id`` carries; None and repeats are ignored.
    """
    leads = [lead for lead in set(leads) if isinstance(lead, int)]
    for start in range(0, len(leads), 500):
        chunk = leads[start : start + 500]
        conn.execute(
            "UPDATE telegram SET state='done', raw=NULL, why=? WHERE bot=? AND chat=? AND state!='done' "
            f"AND {_LEAD} IN ({','.join('?' * len(chunk))})",
            (why, bot, chat, *chunk),
        )


class UpdateTable:
    def __init__(self, path: Path, bot_id: str) -> None:
        self._path = Path(path)
        self._bot = bot_id
        self._path.parent.mkdir(parents=True, exist_ok=True)
        try:
            self._conn = self._open()
        except sqlite3.OperationalError:
            raise  # busy, full, unreadable: not damage
        except sqlite3.DatabaseError as exc:
            self._put_aside(exc)
            self._conn = self._open()

    def _open(self) -> sqlite3.Connection:
        os.close(os.open(self._path, os.O_CREAT | os.O_WRONLY, 0o600))  # it holds what people said
        conn = sqlite3.connect(self._path, timeout=5, isolation_level=None)
        conn.row_factory = sqlite3.Row
        # As the binary opens it (not WAL). Telegram forgets an update once we
        # confirm it, so it must be on disk first.
        conn.execute("PRAGMA journal_mode=TRUNCATE")
        conn.execute("PRAGMA synchronous=FULL")
        conn.executescript(SCHEMA)
        conn.execute(
            "DELETE FROM telegram WHERE state = 'done' AND came < ?", (_stamp(time.time() - _DONE_KEEP_SECONDS),)
        )
        return conn

    def _put_aside(self, why: Exception) -> None:
        """As the binary does it: rename under door.lock and leave door.damaged, which it mends from."""
        home = self._path.parent
        with (home / "door.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            name = f"{self._path.name}.damaged-{_stamp(time.time()).replace(':', '')}"
            self._path.replace(home / name)
            journal = home / f"{self._path.name}-journal"
            if journal.exists():
                journal.replace(home / f"{name}-journal")
            (home / "door.damaged").write_text(f"{name}\n{why}\n")
        logger.error("[update_table] damaged; put aside as %s, starting empty", name)

    def close(self) -> None:
        self._conn.close()

    def put(self, updates: list[dict]) -> set[int]:
        """Write all updates in one step; returns the ids that were there already. Raises on failure."""
        repeats: set[int] = set()
        now = _stamp(time.time())
        self._conn.execute("BEGIN IMMEDIATE")
        try:
            for update in updates:
                update_id = update["update_id"]
                message = update.get("message")
                if message:
                    chat = (message.get("chat") or {}).get("id")
                    number = message.get("message_id")
                    values = (chat, _topic_of(message), number, now,
                              json.dumps(update, ensure_ascii=False), "new", None)
                else:
                    # Edits and everything that is not a message are dealt with at once.
                    values = (None, None, None, now, None, "done", "not_a_message")
                cursor = self._conn.execute(
                    "INSERT OR IGNORE INTO telegram(bot,id,chat,topic,message,came,raw,state,why) "
                    "VALUES(?,?,?,?,?,?,?,?,?)",
                    (self._bot, update_id, *values),
                )
                if cursor.rowcount == 0:
                    repeats.add(update_id)
            self._conn.execute("COMMIT")
        except BaseException:
            if self._conn.in_transaction:
                self._conn.execute("ROLLBACK")
            raise
        return repeats

    def _write(self, sql: str, args: Iterable) -> None:
        """A later bookkeeping write. Failing only means a message may come twice."""
        try:
            self._conn.execute(sql, tuple(args))
        except sqlite3.Error:
            logger.warning("[update_table] write failed", exc_info=True)

    def done_update(self, update_id: int, why: str) -> None:
        self._write(
            "UPDATE telegram SET state='done', raw=NULL, why=? WHERE bot=? AND id=? AND state!='done'",
            (why, self._bot, update_id),
        )

    def done_messages(self, chat: int, leads: Iterable, why: str) -> None:
        try:
            mark_done(self._conn, self._bot, chat, leads, why)
        except sqlite3.Error:
            logger.warning("[update_table] write failed", exc_info=True)

    def done_topic(self, chat: int, topic: int | None, why: str) -> None:
        self._write(
            "UPDATE telegram SET state='done', raw=NULL, why=? "
            "WHERE bot=? AND chat=? AND topic IS ? AND state!='done'",
            (why, self._bot, chat, topic),
        )

    def group(self, chat: int, lead: int, messages: Iterable[int]) -> None:
        """These messages became one, known from here on by ``lead``."""
        for number in messages:
            if number != lead:
                self._write(
                    "UPDATE telegram SET raw=json_set(raw, '$.obs_lead', ?) "
                    "WHERE bot=? AND chat=? AND message=? AND raw IS NOT NULL",
                    (lead, self._bot, chat, number),
                )

    def stop(self, *, chat: int | None, topic: object, before: int) -> None:
        """A /stop: the earlier updates of its scope that are still new wait for the next message."""
        sql = "UPDATE telegram SET state='stopped' WHERE bot=? AND state='new' AND id<?"
        args: list = [self._bot, before]
        if chat is not None:
            sql += " AND chat=?"
            args.append(chat)
            if topic is not ANY_TOPIC:
                sql += " AND topic IS ?"
                args.append(topic)
        self._write(sql, args)

    def facts(self, chat: int, lead: int) -> tuple[bool, float | None, int]:
        """(a /stop came after it, when its last part came, how often it was sent again)."""
        row = self._conn.execute(
            "SELECT MAX(state='stopped'), MAX(came), MAX(tries) FROM telegram "
            f"WHERE bot=? AND chat=? AND ({_LEAD}=? OR message=?)",
            (self._bot, chat, lead, lead),
        ).fetchone()
        came = datetime.fromisoformat(row[1]).timestamp() if row[1] else None
        return bool(row[0]), came, int(row[2] or 0)

    def stopped_leads(self) -> set[tuple[int, int]]:
        return {
            (row[0], row[1])
            for row in self._conn.execute(
                f"SELECT chat, {_LEAD} FROM telegram WHERE bot=? AND state='stopped'", (self._bot,)
            )
        }

    def open_rows(self) -> list[sqlite3.Row]:
        """Every new or stopped update, in the order Telegram gave them."""
        return self._conn.execute(
            f"SELECT *, {_LEAD} AS lead FROM telegram WHERE bot=? AND state!='done' ORDER BY id", (self._bot,)
        ).fetchall()

    def count_try(self, update_id: int) -> None:
        """Committed before the update is sent again, so a crash it causes is counted."""
        self._conn.execute("UPDATE telegram SET tries=tries+1 WHERE bot=? AND id=?", (self._bot, update_id))
