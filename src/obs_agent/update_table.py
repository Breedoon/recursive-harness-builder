"""obs-145: the table ``telegram``, one row for each update Telegram handed over.

In delivery mode, getUpdates results are written before the library can
confirm them. In watch, a bounded, best-effort worker observes them instead;
it must not delay polling. A row is ``new`` until a turn begins with it
(``done``), or ``stopped`` when a /stop came first. A
begun turn belongs to OBS's resume. At a start every ``new`` and ``stopped`` row goes through the library's queue again: an agent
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

import asyncio
import fcntl
import json
import logging
import os
import queue
import sqlite3
import threading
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
# A single torn payload must not prevent acknowledging other messages in the chat.
_LEAD = "COALESCE(CASE WHEN json_valid(raw) THEN json_extract(raw, '$.obs_lead') END, message)"


def door_path() -> Path:
    """Where the new binary keeps it: in the folder ``projects`` of the conversations."""
    config = os.environ.get("CLAUDE_CONFIG_DIR") or str(Path.home() / ".claude")
    return Path(config) / "projects" / "door.db"


def _stamp(at: float) -> str:
    return datetime.fromtimestamp(at, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def mode() -> str:
    """Watch by default. Explicit off at startup opens no database or worker."""
    path = os.environ.get("OBS_UPDATE_TABLE_MODE_FILE") or "/workspace/runtime/state/obs-update-table-mode"
    try:
        value = Path(path).read_text().strip()
    except (OSError, UnicodeDecodeError):
        return "watch"
    return value if value in {"on", "off"} else "watch"


def delivering() -> bool:
    return mode() == "on"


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


class WatchWriter:
    """One SQLite owner, FIFO ordering, no poller waits (including at shutdown)."""

    def __init__(self, path: Path, bot_id: str, on_trouble) -> None:
        self._loop = asyncio.get_running_loop()
        self._alarm = on_trouble
        self._jobs = queue.Queue(maxsize=256)
        self._closing = False
        self._overflow = False
        threading.Thread(target=self._run, args=(path, bot_id), name="telegram-watch", daemon=True).start()

    @property
    def idle(self) -> bool:
        return self._jobs.unfinished_tasks == 0

    def _notify(self, what: str) -> None:
        if not self._closing and not self._loop.is_closed():
            self._loop.call_soon_threadsafe(self._alarm, what)

    def submit(self, step) -> None:
        try:
            self._jobs.put_nowait(step)
            self._overflow = False
        except queue.Full:
            if not self._overflow:
                self._overflow = True
                logger.error("[update_table] watch backlog full; observation missed")
                self._notify("watch backlog full; observations missed")

    def close(self) -> None:
        self._closing = True
        try:
            self._jobs.put_nowait(None)
        except queue.Full:
            pass  # The worker exits when it drains the existing backlog.

    def _run(self, path: Path, bot_id: str) -> None:
        table = UpdateTable(path, bot_id, self._notify)
        logger.info("[update_table] start mode=watch available=%s", table.available)
        try:
            while not (self._closing and self._jobs.empty()):
                step = self._jobs.get()
                try:
                    if step is None:
                        break
                    step(table)
                except Exception as exc:
                    self._notify(f"watch operation failed ({type(exc).__name__})")
                finally:
                    self._jobs.task_done()
                    del step
        finally:
            table.close()


class UpdateTable:
    """A net under message handling, never a gate: no method here raises.

    OBS must never behave worse than without the table. A write or read that
    fails returns "nothing known", calls ``on_trouble`` and lets OBS go on.
    """

    def __init__(self, path: Path, bot_id: str, on_trouble=None) -> None:
        self._path = Path(path)
        self._bot = bot_id
        self._on_trouble = on_trouble
        self._conn: sqlite3.Connection | None = None
        self._inode: tuple[int, int] | None = None
        self._run("open", lambda conn: None, None)

    @property
    def available(self) -> bool:
        return self._conn is not None

    def _current(self) -> tuple[int, int] | None:
        try:
            found = os.stat(self._path)
        except OSError:
            return None
        return found.st_dev, found.st_ino

    def _connection(self) -> sqlite3.Connection:
        """The open table; opened again when the file was deleted or replaced."""
        if self._conn is not None:
            if self._current() == self._inode:
                return self._conn
            self.close()
            self._trouble("the file was deleted or replaced; opened the one that is there now")
        self._path.parent.mkdir(parents=True, exist_ok=True)
        os.close(os.open(self._path, os.O_CREAT | os.O_WRONLY, 0o600))  # it holds what people said
        # The poller and every handler use this connection on the event loop.
        # Never sleep there for SQLite's busy timeout, even when reopening.
        conn = sqlite3.connect(self._path, timeout=0, isolation_level=None)
        try:
            conn.row_factory = sqlite3.Row
            # As the binary opens it (not WAL). Telegram forgets an update once we
            # confirm it, so it must be on disk first.
            conn.execute("PRAGMA journal_mode=TRUNCATE")
            conn.execute("PRAGMA synchronous=FULL")
            conn.executescript(SCHEMA)
        except BaseException:
            conn.close()
            raise
        self._conn, self._inode = conn, self._current()
        try:
            conn.execute(
                "DELETE FROM telegram WHERE state = 'done' AND came < ?", (_stamp(time.time() - _DONE_KEEP_SECONDS),)
            )
        except sqlite3.Error:
            logger.warning("[update_table] could not drop old rows", exc_info=True)
        return conn

    def _damaged(self) -> bool:
        """Only SQLite's own integrity check says so; a lock or a timeout never does."""
        if not self._path.is_file():
            return False
        try:
            conn = sqlite3.connect(f"{self._path.resolve().as_uri()}?mode=rw", uri=True, timeout=0)
            try:
                return conn.execute("PRAGMA integrity_check").fetchone()[0] != "ok"
            finally:
                conn.close()
        except sqlite3.OperationalError:
            return False  # busy, full, unreadable
        except sqlite3.DatabaseError:
            return True

    def _put_aside(self, why: Exception) -> None:
        """As the binary does it: rename under door.lock and leave door.damaged, which it mends from."""
        home = self._path.parent
        with (home / "door.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)  # held: try again at the next write
            if not self._damaged():
                return  # the binary was here first
            name = f"{self._path.name}.damaged-{_stamp(time.time()).replace(':', '')}"
            # The marker first: a crash between the two must not leave an empty database unannounced.
            (home / "door.damaged").write_text(f"{name}\n{why}\n")
            self._path.replace(home / name)
            journal = home / f"{self._path.name}-journal"
            if journal.exists():
                journal.replace(home / f"{name}-journal")
        self._trouble(f"damaged; put aside as {name}, starting empty")

    def _trouble(self, what: str) -> None:
        logger.error("[update_table] %s", what)
        if self._on_trouble is not None:
            try:
                self._on_trouble(what)
            except Exception:
                logger.warning("[update_table] could not raise the alarm", exc_info=True)

    def _run(self, what: str, step, default):
        for attempt in (1, 2):
            try:
                return step(self._connection())
            except Exception as exc:
                try:
                    if self._conn is not None and self._conn.in_transaction:
                        self._conn.execute("ROLLBACK")
                    broken = isinstance(exc, sqlite3.DatabaseError) and not isinstance(exc, sqlite3.OperationalError)
                    if attempt == 1 and broken and self._damaged():
                        self.close()
                        self._put_aside(exc)
                        continue
                    if attempt == 1 and "no such table" in str(exc):
                        self.close()  # opening again makes it
                        continue
                except Exception:
                    logger.warning("[update_table] recovery failed", exc_info=True)
                self.close()
                self._trouble(f"{what} failed ({type(exc).__name__}); OBS goes on without it")
                return default
        return default

    def close(self) -> None:
        conn, self._conn = self._conn, None
        if conn is not None:
            try:
                conn.close()
            except sqlite3.Error:
                logger.warning("[update_table] close failed", exc_info=True)

    def put(self, updates: list[dict]) -> set[int]:
        """Write all updates in one step; returns the ids that were there already."""
        return self._run("saving updates", lambda conn: self._put(conn, updates), set())

    def _put(self, conn: sqlite3.Connection, updates: list[dict]) -> set[int]:
        repeats: set[int] = set()
        now = _stamp(time.time())
        conn.execute("BEGIN IMMEDIATE")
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
            cursor = conn.execute(
                "INSERT OR IGNORE INTO telegram(bot,id,chat,topic,message,came,raw,state,why) "
                "VALUES(?,?,?,?,?,?,?,?,?)",
                (self._bot, update_id, *values),
            )
            if cursor.rowcount == 0:
                repeats.add(update_id)
        conn.execute("COMMIT")
        return repeats

    def _write(self, sql: str, args: Iterable) -> bool:
        args = tuple(args)
        return self._run("a write", lambda conn: conn.execute(sql, args) is not None, False)

    def _read(self, sql: str, args: Iterable) -> list:
        args = tuple(args)
        return self._run("a read", lambda conn: conn.execute(sql, args).fetchall(), [])

    def is_done(self, update_id: int) -> bool:
        return bool(self._read(
            "SELECT 1 FROM telegram WHERE bot=? AND id=? AND state='done'", (self._bot, update_id)
        ))

    def done_update(self, update_id: int, why: str) -> None:
        self._write(
            "UPDATE telegram SET state='done', raw=NULL, why=? WHERE bot=? AND id=? AND state!='done'",
            (why, self._bot, update_id),
        )

    def done_messages(self, chat: int, leads: Iterable, why: str) -> bool:
        leads = list(leads)

        def finish(conn: sqlite3.Connection) -> bool:
            mark_done(conn, self._bot, chat, leads, why)
            return True

        return self._run("a write", finish, False)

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
        rows = self._read(
            "SELECT MAX(state='stopped'), MAX(came), MAX(tries) FROM telegram "
            f"WHERE bot=? AND chat=? AND ({_LEAD}=? OR message=?)",
            (self._bot, chat, lead, lead),
        )
        row = rows[0] if rows else (None, None, None)
        try:
            came = datetime.fromisoformat(row[1]).timestamp() if row[1] else None
            return bool(row[0]), came, int(row[2] or 0)
        except (TypeError, ValueError, OverflowError, OSError):
            self._trouble("invalid message history; handling without its timestamp or retry count")
            return bool(row[0]), None, 0

    def stopped_leads(self) -> set[tuple[int, int]]:
        rows = self._read(f"SELECT chat, {_LEAD} FROM telegram WHERE bot=? AND state='stopped'", (self._bot,))
        return {(row[0], row[1]) for row in rows}

    def open_rows(self) -> list[sqlite3.Row]:
        """Every new or stopped update, in the order Telegram gave them."""
        return self._read(
            f"SELECT *, {_LEAD} AS lead FROM telegram WHERE bot=? AND state!='done' ORDER BY id", (self._bot,)
        )

    def pending_raw(self, chat: int, message: int) -> str | None:
        rows = self._read(
            "SELECT raw FROM telegram WHERE bot=? AND chat=? AND message=? AND state!='done' LIMIT 1",
            (self._bot, chat, message),
        )
        return rows[0][0] if rows else None

    def count_try(self, update_id: int) -> bool:
        """Committed before the update is sent again, so a crash it causes is counted."""
        return self._write("UPDATE telegram SET tries=tries+1 WHERE bot=? AND id=?", (self._bot, update_id))
