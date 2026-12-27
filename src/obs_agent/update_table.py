"""obs-145: the table ``telegram``, one row for each update Telegram handed over.

getUpdates results are written here before the library sees them, so before it
can confirm them. A row is ``new`` until the turn that took its message ended
(``done``) once a turn began with it, or ``stopped`` when a /stop came first. A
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

import json
import logging
import os
import sqlite3
import time
from collections.abc import Iterable
from datetime import datetime, timezone
from pathlib import Path

from obs_agent.core_door import ROUTES, STARTS, Door, DoorClosed, note_damage, reclaim_reserve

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


def configured() -> bool:
    """Admission requires an explicit on, even if an existing route forces custody."""
    path = os.environ.get("OBS_UPDATE_TABLE_MODE_FILE") or "/workspace/runtime/state/obs-update-table-mode"
    try:
        return Path(path).read_text().strip() == "on"
    except (OSError, UnicodeDecodeError):
        return False


def delivering() -> bool:
    """The poll offset is shared. Never revert to watch and discard a core route's pending input."""
    if configured():
        return True
    path = door_path()
    if not path.exists():
        return False
    try:
        from contextlib import closing
        with closing(sqlite3.connect(path.resolve().as_uri() + '?mode=ro', uri=True, timeout=0)) as db:
            if not db.execute("SELECT 1 FROM sqlite_master WHERE name='obs_route'").fetchone():
                return False
            return bool(db.execute('SELECT 1 FROM obs_route LIMIT 1').fetchone() or db.execute(
                "SELECT 1 FROM telegram WHERE state!='done' AND why IN "
                "('routed','normalizing','transcribing','core_stop') LIMIT 1").fetchone())
    except (OSError, sqlite3.Error):
        # On an unavailable door, don't acknowledge updates on the assumption it is empty.
        return True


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


def mark_done(conn: sqlite3.Connection, bot: str, chat: int, leads: Iterable, why: str, *, owner=None) -> None:
    """Set every update of these messages to ``done``. Never commits: the caller's step decides.

    ``leads`` are what ``QueuedMessage.telegram_message_id`` carries; None and repeats are ignored.
    """
    leads = [lead for lead in set(leads) if isinstance(lead, int)]
    for start in range(0, len(leads), 500):
        chunk = leads[start : start + 500]
        conn.execute(
            "UPDATE telegram SET state='done', raw=NULL, why=? WHERE bot=? AND chat=? AND state!='done' "
            f"AND {_LEAD} IN ({','.join('?' * len(chunk))}) "
            "AND (? IS NULL OR json_extract(raw,'$.obs_owner') IS NULL OR json_extract(raw,'$.obs_owner')=?)",
            (why, bot, chat, *chunk, owner, owner),
        )


class UpdateTable:
    """On transient failures keep today's fallback. On damage, never confirm another batch."""

    def __init__(self, path: Path, bot_id: str, on_trouble=None) -> None:
        self._path = Path(path)
        self._bot = bot_id
        self.owner = os.urandom(16).hex()
        if Path('/proc/self/stat').exists():
            birth = Path('/proc/self/stat').read_text().rsplit(')', 1)[1].split()[19]
            self.owner = f'{os.getpid()}:{birth}:{self.owner}'
        self._on_trouble = on_trouble
        self._conn: sqlite3.Connection | None = None
        self._inode: tuple[int, int] | None = None
        self._run("open", lambda conn: None, None)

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
        self._path.parent.mkdir(parents=True, exist_ok=True)
        if not self._path.exists():
            if any((self._path.parent / name).exists() for name in ("door.txt", "door.txt.old")):
                raise sqlite3.DatabaseError("no such table: telegram")
            try:
                os.close(os.open(self._path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
            except FileExistsError:
                pass
        conn = sqlite3.connect(self._path, timeout=0.5, isolation_level=None)
        try:
            conn.row_factory = sqlite3.Row
            # As the binary opens it (not WAL). Telegram forgets an update once we
            # confirm it, so it must be on disk first.
            conn.execute("PRAGMA journal_mode=TRUNCATE")
            conn.execute("PRAGMA synchronous=FULL")
            if not conn.execute("PRAGMA user_version").fetchone()[0]:
                conn.executescript(SCHEMA)
            conn.execute(ROUTES)
            conn.execute(STARTS)
            conn.execute('CREATE INDEX IF NOT EXISTS by_telegram_message ON telegram(bot,chat,message)')
        except BaseException:
            conn.close()
            raise
        self._conn, self._inode = conn, self._current()
        conn.execute("DELETE FROM telegram WHERE state = 'done' AND came < ?", (_stamp(time.time() - _DONE_KEEP_SECONDS),))
        return conn

    def _trouble(self, what: str) -> None:
        logger.error("[update_table] %s", what)
        if self._on_trouble is not None:
            try:
                self._on_trouble(what)
            except Exception:
                logger.warning("[update_table] could not raise the alarm", exc_info=True)

    def _run(self, what: str, step, default, *, intake=False):
        home = self._path.parent
        if not (home / "door.damaged").exists():
            try:
                return step(self._connection())
            except Exception as exc:
                self.close()  # rolls back too
                note_damage(home, exc)
                if not (home / "door.damaged").exists():
                    problem = f"{what} failed ({type(exc).__name__})"
                    if intake and delivering():
                        if reclaim_reserve(home, exc):
                            return self._run(what, step, default, intake=True)
                        self._trouble(f"{problem}; Telegram updates will be retried without confirming them")
                        raise DoorClosed(problem) from exc
                    self._trouble(f"{problem}; OBS goes on without it")
                    return default
        if intake:
            raise DoorClosed("Telegram updates wait for repair")
        return default

    def close(self) -> None:
        conn, self._conn = self._conn, None
        if conn is not None:
            try:
                conn.close()
            except sqlite3.Error:
                logger.warning("[update_table] close failed", exc_info=True)

    def put(self, updates: list[dict], *, admission=None) -> set[int]:
        """Record each update and apply its ordering effects before confirming the batch."""
        return self._run("saving updates", lambda conn: self._put(conn, updates, admission or {}), set(), intake=True)

    def _put(self, conn: sqlite3.Connection, updates: list[dict], admission: dict) -> set[int]:
        repeats: set[int] = set()
        now = _stamp(time.time())
        conn.execute("BEGIN IMMEDIATE")
        for update in updates:
            update_id = update["update_id"]
            message = update.get("message")
            reservation = admission.get(update_id)
            if message:
                chat = (message.get("chat") or {}).get("id")
                number = message.get("message_id")
                saved = dict(update, obs_owner=self.owner) if isinstance(reservation, str) else update
                values = (chat, _topic_of(message), number, now,
                          json.dumps(saved, ensure_ascii=False), 'new',
                          'core_stop' if isinstance(reservation, list) else reservation)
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
            elif isinstance(reservation, list):
                targets = set(reservation)
                command = command_of(message)
                if command in ('stop_tree', 'stop_branch') and conn.execute('PRAGMA user_version').fetchone()[0]:
                    # Another dispatcher may have launched a child since OBS
                    # read its team list. Resolve the live tree under this cut.
                    targets.update(conn.execute('''
                        WITH RECURSIVE ancestors(id) AS (
                            SELECT agent FROM obs_route WHERE bot=? AND chat=? AND topic=?
                            UNION SELECT a.parent FROM agent a JOIN ancestors s ON a.id=s.id
                                  WHERE ? AND a.parent IS NOT NULL
                        ), members(id) AS (
                            SELECT id FROM ancestors
                            UNION SELECT a.id FROM agent a JOIN members m ON a.parent=m.id
                        ) SELECT chat,topic FROM obs_route WHERE bot=? AND agent IN members
                    ''', (self._bot, chat, _topic_of(message) or 0, command == 'stop_tree', self._bot)).fetchall())
                for target_chat, target_topic in set(map(tuple, targets)):
                    self.cut(conn, self._bot, target_chat, target_topic or None, update_id, at_poll=True)
        conn.execute("COMMIT")
        return repeats

    def route(self, chat: int, lead: int) -> bool | None:
        """Claim once. False: wait for a predecessor. None: no unclaimed input.

        Telegram may randomize update_id after a quiet week. Only compare
        insertion positions inside a transaction, never cache a rowid.
        The same dispatcher may queue behind its own preflight, not another's.
        """
        def work(db):
            db.execute('BEGIN IMMEDIATE')
            row = db.execute(f"SELECT rowid,topic FROM telegram WHERE bot=? AND chat=? AND message=? "
                             f"AND state!='done' AND why IS NOT 'routed' AND {_LEAD}=? "
                             "AND coalesce(json_extract(raw,'$.obs_owner'),?)=?",
                             (self._bot, chat, lead, lead, self.owner, self.owner)).fetchone()
            claimed = None
            if row is not None:
                busy = db.execute("SELECT 1 FROM telegram WHERE bot=? AND chat=? AND topic IS ? AND rowid<? "
                                  "AND state!='done' AND (why IN ('normalizing','transcribing') OR "
                                  "(why='routed' AND json_extract(raw,'$.obs_owner') IS NOT ?)) LIMIT 1",
                                  (self._bot, chat, row['topic'], row['rowid'], self.owner)).fetchone()
                claimed = not busy
                if claimed:
                    db.execute("UPDATE telegram SET why='routed',raw=json_set(raw,'$.obs_owner',?) "
                               f"WHERE bot=? AND chat=? AND state!='done' AND {_LEAD}=?",
                               (self.owner, self._bot, chat, lead))
            db.execute('COMMIT')
            return claimed
        return self._run('routing input', work, False)

    def orphan_before(self, chat: int, lead: int, bot):
        """A second dispatcher may predate the first one's last poll. Recover
        a whole group only after its owning process has demonstrably ended."""
        from telegram import Update
        from obs_agent.core_door import process_runs

        def recover(db):
            with db:
                db.execute('BEGIN IMMEDIATE')
                row = db.execute(f'''SELECT {_LEAD},json_extract(raw,'$.obs_owner') FROM telegram
                    WHERE bot=? AND chat=? AND state!='done' AND why IN ('normalizing','transcribing','routed')
                      AND topic IS (SELECT topic FROM telegram WHERE bot=? AND chat=? AND message=?)
                      AND rowid < (SELECT rowid FROM telegram WHERE bot=? AND chat=? AND message=?)
                    ORDER BY rowid LIMIT 1''', (self._bot, chat, self._bot, chat, lead, self._bot, chat, lead)).fetchone()
                if not row or not row[1] or row[1] == self.owner:
                    return []
                parts = row[1].split(':')
                if len(parts) != 3 or process_runs(int(parts[0]), int(parts[1])):
                    return []
                group = db.execute(f'''SELECT id,raw FROM telegram WHERE bot=? AND chat=?
                    AND state!='done' AND {_LEAD}=? ORDER BY rowid''', (self._bot, chat, row[0])).fetchall()
                raw = [json.loads(part[1]) for part in group]
                if not all(item.get('obs_owner') == row[1] for item in raw):
                    return []
                updates = [Update.de_json(item, bot) for item in raw]
                db.executemany("UPDATE telegram SET why='normalizing',raw=json_set(raw,'$.obs_owner',?) WHERE bot=? AND id=?",
                               [(self.owner, self._bot, part[0]) for part in group])
                return updates
        return self._run('recovering predecessor', recover, [])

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

    def claim_core_stop(self, update_id: int):
        """Record the stop in its door transaction without dropping the raw command yet."""
        def claim(db: sqlite3.Connection) -> bool:
            return db.execute(
                "UPDATE telegram SET why='core_stop' WHERE bot=? AND id=? AND state!='done' AND why IS NOT 'core_stop'",
                (self._bot, update_id),
            ).rowcount != 0
        return claim

    def done_messages(self, chat: int, leads: Iterable, why: str) -> None:
        leads = list(leads)
        self._run("a write", lambda conn: mark_done(conn, self._bot, chat, leads, why, owner=self.owner), None)

    def done_topic(self, chat: int, topic: int | None, why: str) -> None:
        self._write(
            "UPDATE telegram SET state='done', raw=NULL, why=? "
            "WHERE bot=? AND chat=? AND topic IS ? AND state!='done'",
            (why, self._bot, chat, topic),
        )

    def replay(self, carried: set[tuple[int, int]]) -> list[sqlite3.Row]:
        """Re-reserve raw inputs in poll order. A joined group always replays intact."""
        def work(db):
            db.execute('BEGIN IMMEDIATE')
            rows = db.execute(f"SELECT *, {_LEAD} AS lead FROM telegram WHERE bot=? AND state!='done' ORDER BY rowid",
                              (self._bot,)).fetchall()
            for row in rows:
                if (row['chat'], row['lead']) in carried:
                    db.execute("UPDATE telegram SET why='routed',raw=json_set(raw,'$.obs_owner',?) WHERE bot=? AND id=?",
                               (self.owner, self._bot, row['id']))
                elif row['why'] in ('routed', 'normalizing', 'transcribing'):
                    # Transfer even unnormalized parts: the former dispatcher
                    # may still be waiting on a group timer in another process.
                    db.execute("UPDATE telegram SET raw=json_set(raw,'$.obs_owner',?), "
                               "why=CASE WHEN json_extract(raw,'$.message.voice') IS NULL THEN 'normalizing' "
                               "ELSE 'transcribing' END WHERE bot=? AND id=?", (self.owner, self._bot, row['id']))
            db.execute('COMMIT')
            return rows
        return self._run('reserving replay', work, [], intake=True)

    def can_join(self, first: int, following: int) -> bool:
        """Never combine across an intervening stop, voice or other sender's message."""
        return bool(self._read(
            "SELECT 1 FROM telegram a JOIN telegram b ON a.bot=b.bot AND a.chat=b.chat AND a.topic IS b.topic "
            "WHERE a.bot=? AND a.id=? AND b.id=? AND a.rowid<b.rowid AND a.state=b.state AND a.state!='done' "
            "AND NOT EXISTS (SELECT 1 FROM telegram t WHERE t.bot=a.bot AND t.chat=a.chat AND t.topic IS a.topic "
            "AND t.rowid>a.rowid AND t.rowid<b.rowid)", (self._bot, first, following),
        ))

    def group(self, chat: int, lead: int, messages: Iterable[int]) -> bool:
        """Only the current normalizer may seal a group; never extend a routed lead."""
        numbers = list(messages)

        def work(db):
            db.execute('BEGIN IMMEDIATE')
            changed = db.executemany(
                "UPDATE telegram SET raw=json_set(raw,'$.obs_lead',?) WHERE bot=? AND chat=? AND message=? "
                "AND state!='done' AND why IS NOT 'routed' AND coalesce(json_extract(raw,'$.obs_owner'),?)=? "
                "AND coalesce(json_extract(raw,'$.obs_lead'),?)=?",
                [(lead, self._bot, chat, n, self.owner, self.owner, lead, lead) for n in numbers])
            members = db.execute(f"SELECT message FROM telegram WHERE bot=? AND chat=? AND state!='done' "
                                 f"AND {_LEAD}=? ORDER BY rowid", (self._bot, chat, lead))
            if changed.rowcount != len(numbers) or [r[0] for r in members] != numbers:
                db.execute('ROLLBACK')
                return False
            db.execute('COMMIT')
            return True
        return self._run('grouping input', work, False, intake=True)

    @staticmethod
    def cut(db, bot: str, chat: int | None, topic: object, before: int, *, at_poll=False) -> None:
        """Cut untransferred rows and the current owners in the very same poll step."""
        scope = 'bot=?'
        args: list = [bot]
        if chat is not None:
            scope += ' AND chat=?'
            args.append(chat)
            if topic is not ANY_TOPIC:
                scope += ' AND coalesce(topic,0)=?'
                args.append(topic or 0)
        position = db.execute('SELECT rowid FROM telegram WHERE bot=? AND id=?', (bot, before)).fetchone()
        # Only legacy callers can supply a cutoff without a persisted command.
        earlier = 'rowid<?' if position else 'id<?'
        db.execute("UPDATE telegram SET state='stopped' WHERE state='new' AND why IS NOT 'core_stop' AND "
                   + earlier + ' AND ' + scope, (position[0] if position else before, *args))
        if at_poll:
            db.execute('UPDATE obs_start SET cut=1 WHERE ' + scope, args)
            at = _stamp(time.time())
            for row in db.execute('SELECT agent FROM obs_route WHERE ' + scope, args).fetchall():
                Door.cut(db, row[0], json.dumps({'person': 'Telegram'}), at)

    def reserve(self, chat: int, topic: int | None, mid: str) -> None:
        """An OBS source gets a place in the same writer order as Telegram's stops."""
        self._run('reserving input', lambda db: db.execute(
            'INSERT OR IGNORE INTO obs_start(id,bot,chat,topic) VALUES(?,?,?,?)',
            (mid, self._bot, chat, topic or 0)), None, intake=True)

    def current_session(self, chat: int, topic: int | None) -> tuple[str, str] | None:
        def current(db):
            if db.execute('PRAGMA user_version').fetchone()[0]:
                row = db.execute('SELECT a.id,a.path FROM obs_route r JOIN agent a ON a.id=r.agent '
                                 'WHERE r.bot=? AND r.chat=? AND r.topic=?', (self._bot, chat, topic or 0)).fetchone()
                if row:
                    return row[0], Path(row[1]).stem
        return self._run('reading session', current, None, intake=True)

    def reset_route(self, chat: int, topic: int | None) -> None:
        self._run('resetting session', lambda db: db.execute(
            'DELETE FROM obs_route WHERE bot=? AND chat=? AND topic=?', (self._bot, chat, topic or 0)),
            None, intake=True)

    def release(self, mid: str) -> None:
        self._write('DELETE FROM obs_start WHERE id=?', (mid,))

    def stop(self, *, chat: int | None, topic: object, before: int) -> None:
        self._run('stopping', lambda db: self.cut(db, self._bot, chat, topic, before), None)

    def facts(self, chat: int, lead: int) -> tuple[bool, float | None, int]:
        """(a /stop came after it, when its last part came, how often it was sent again)."""
        rows = self._read(
            "SELECT MAX(state='stopped'), MAX(came), MAX(tries) FROM telegram "
            f"WHERE bot=? AND chat=? AND ({_LEAD}=? OR message=?)",
            (self._bot, chat, lead, lead),
        )
        row = rows[0] if rows else (None, None, None)
        came = datetime.fromisoformat(row[1]).timestamp() if row[1] else None
        return bool(row[0]), came, int(row[2] or 0)

    def stopped_leads(self) -> set[tuple[int, int]]:
        rows = self._read(f"SELECT chat, {_LEAD} FROM telegram WHERE bot=? AND state='stopped'", (self._bot,))
        return {(row[0], row[1]) for row in rows}

    def open_rows(self) -> list[sqlite3.Row]:
        """Every new or stopped update, in the order Telegram gave them."""
        return self._read(
            f"SELECT *, {_LEAD} AS lead FROM telegram WHERE bot=? AND state!='done' ORDER BY rowid", (self._bot,)
        )

    def count_try(self, update_id: int) -> bool:
        """Committed before the update is sent again, so a crash it causes is counted."""
        return self._write("UPDATE telegram SET tries=tries+1 WHERE bot=? AND id=?", (self._bot, update_id))
