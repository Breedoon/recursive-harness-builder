"""OBS's side of the door of the new core's agents (obs-137.8).

The door is one small SQLite database for all agents, ``door.db`` in the folder ``projects``. Whoever has
a message or a stop for an agent leaves it there in one step, and the core says there what became of it.
The core makes the tables (``obs-core door FOLDER``) and explains them in ``crates/core/src/base.rs``;
the design is ``Turns and the door.md`` in the vault. Nothing here asks a model, Telegram or the network
while a step is open.
"""

from __future__ import annotations

import errno
import fcntl
import json
import os
import re
import sqlite3
import subprocess
import threading
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from obs_agent.context_jsonl import _projects_root, committed_lines, core_framed

PATIENCE_SECONDS = 30
# What the database itself says to whatever names a turn that was stopped (the triggers in the core's base.rs).
STOPPED = "its turn was stopped, so nothing new begins from there"
_IDS = uuid.UUID("0b5c0de0-137d-4000-8000-000000000001")


class Superseded(RuntimeError):
    """Another dispatcher took the input and owns the route's session."""


class Withdrawn(RuntimeError):
    """The previous program now owns the session. Re-route the uncommitted batch."""


class DoorClosed(RuntimeError):
    """The database is damaged and waits for somebody to mend it, or nobody can open it."""


class ShellPending(DoorClosed):
    """Only the core may reconcile an abandoned foreground command."""


def is_core_file(path: Path) -> bool:
    try:
        with path.open("rb") as stream:
            return core_framed(stream)
    except OSError:
        return False


def is_core_binary(cli_path: Any) -> bool:
    """OBS only takes releases called ``<commit>/obs-cli``; the core's folder begins with ``core-``."""
    path = Path(str(cli_path or ""))
    return path.name == "obs-core" or path.parent.name.startswith("core-")


def message_id(*source: object) -> str:
    """The same message always gets the same id, so that it's never there twice."""
    return str(uuid.uuid5(_IDS, ":".join(map(str, source))))


def now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


@dataclass
class Message:
    id: str
    text: str
    sender: dict[str, str]
    first: str | None = None  # text it shares with other agents' first messages
    goes: str = "next call"


@dataclass
class Standing:
    """How an agent stands, read in one step."""

    path: str
    shown_in: str | None
    shown_to: int
    runs: bool
    held: str | None
    open: int  # messages that wait or are open, without the work after an answer
    work: int
    ended: list[dict] = field(default_factory=list)  # over, and OBS hasn't said so yet


def process_runs(pid: int, began: int | None) -> bool:
    """Whether this process still runs, and is the one that was meant: numbers are used again."""
    try:
        with open(f"/proc/{pid}/stat") as stat:
            fields = stat.read().rsplit(")", 1)[1].split()
            # Z: it has ended, and nobody has collected it yet.
            return bool(pid) and began is not None and fields[0] not in "ZX" and int(fields[19]) == began
    except (OSError, ValueError, IndexError):
        return False


def note_damage(home: Path, exc: BaseException) -> None:
    code = (getattr(exc, "sqlite_errorcode", 0) or 0) & 0xFF
    if code not in (sqlite3.SQLITE_CORRUPT, sqlite3.SQLITE_NOTADB) and not str(exc).startswith(
            ("no such table:", "Could not decode to UTF-8", "malformed JSON", "unsupported file format")):
        return
    try:
        with (home / "door.damaged").open("x") as marker:
            marker.write(f"{now()} SQLite error {code} reading the door\n")
            marker.flush()
            os.fsync(marker.fileno())
        fd = os.open(home, os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    except FileExistsError:
        pass
    except OSError as err:
        raise DoorClosed("cannot record damage to the door") from err


def _full(exc: BaseException) -> bool:
    return getattr(exc, "sqlite_errorcode", None) == sqlite3.SQLITE_FULL or (
        isinstance(exc, OSError) and exc.errno in (errno.ENOSPC, errno.EDQUOT))


def reclaim_reserve(home: Path, exc: BaseException) -> bool:
    """On a full disk, give back one 64 MB reserve set aside by the core."""
    if _full(exc):
        for reserve in home.glob("*/.obs-reserve"):
            try:
                reserve.unlink()
                return True
            except OSError:
                pass
    return False


class Refused(RuntimeError):
    """The turn that wants to launch this agent was stopped."""


_FIND = "SELECT id FROM agent WHERE path = ?1 OR id = ?2 ORDER BY path = ?1 DESC"
ROUTES = ('CREATE TABLE IF NOT EXISTS obs_route(bot TEXT, chat INTEGER, topic INTEGER, agent TEXT, '
          'PRIMARY KEY(bot,chat,topic))')
STARTS = ('CREATE TABLE IF NOT EXISTS obs_start(id TEXT PRIMARY KEY, bot TEXT, chat INTEGER, topic INTEGER, '
          'cut INTEGER DEFAULT 0)')


class Door:
    def __init__(self, home: Path | None = None) -> None:
        self.home = home or _projects_root(None)
        self._db: sqlite3.Connection | None = None
        self._inode = 0
        self._made = 0
        self._lock = threading.RLock()
        self._checking = threading.Lock()
        self.checked = float("-inf")
        self._older: dict[str, list[str]] = {}

    def exists(self) -> bool:
        """Version zero is Telegram alone; no binary is needed then."""
        try:
            inode = (self.home / "door.db").stat().st_ino
        except FileNotFoundError:
            inode = 0
        if not inode or inode != self._made:
            if not inode or not self.step(lambda db: db.execute("PRAGMA user_version").fetchone()[0], write=False):
                if any((self.home / name).is_file() for name in ("door.txt", "door.txt.old")):
                    note_damage(self.home, sqlite3.DatabaseError("no such table: agent"))
                    raise DoorClosed("the database is missing or empty")
                return False
            self._made = inode
            self.checked = float("-inf")
        return True

    def damaged(self) -> bool:
        return (self.home / "door.damaged").exists()

    def make(self, core: str, action: str = "door") -> None:
        try:
            done = subprocess.run([core, action, str(self.home)], capture_output=True, text=True, timeout=60)
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise DoorClosed(f"cannot run {action}: {exc}") from exc
        if done.returncode:
            raise DoorClosed(f"the door's database: {done.stderr.strip()[-300:]}")

    def check(self, core: str, interval: float = 0) -> None:
        # Don't hold the writer lock while inspecting a snapshot.
        with self._checking:
            if time.monotonic() - self.checked >= interval:
                if self.step(lambda db: db.execute("PRAGMA user_version").fetchone()[0], write=False) == 1:
                    self.make(core)
                self.make(core, "check")
                self.checked = time.monotonic()

    def _connect(self) -> sqlite3.Connection:
        path = self.home / "door.db"
        # Somebody may have put a damaged one aside.
        inode = os.stat(path).st_ino
        if self._db is None or inode != self._inode:
            self.close()
            db = sqlite3.connect(
                f"{path.as_uri()}?mode=rw", uri=True, timeout=PATIENCE_SECONDS,
                isolation_level=None, check_same_thread=False,
            )
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA journal_mode=TRUNCATE")
            db.execute("PRAGMA synchronous=FULL")
            # A handback removes the executable rows, not their receipts or
            # the distinction between a completed turn and a stopped one.
            db.execute(ROUTES)
            db.execute(STARTS)
            db.execute('CREATE TABLE IF NOT EXISTS withdrawn(session TEXT PRIMARY KEY)')
            db.execute('CREATE TABLE IF NOT EXISTS retired(id TEXT, agent TEXT, how TEXT, cut INTEGER, '
                       'PRIMARY KEY(id,agent))')
            if db.execute('PRAGMA user_version').fetchone()[0]:
                db.execute('CREATE INDEX IF NOT EXISTS by_source ON message(id)')
            self._db, self._inode = db, inode
        return self._db

    def step(self, work: Callable[[sqlite3.Connection], Any], *, write: bool = True, caller=None) -> Any:
        """Whole or not at all. Blocks, so call it off the event loop."""
        with self._lock:
            if self.damaged():
                raise DoorClosed("the door's database is damaged; nothing goes on until somebody mends it")
            db = None
            try:
                db = self._connect()
                db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
                if caller and not db.execute(
                    'SELECT 1 FROM turn WHERE agent=? AND id=? UNION ALL '
                    'SELECT 1 FROM retired WHERE agent=? AND id=? AND cut=0', (*caller, *caller)
                ).fetchone():
                    raise Refused(STOPPED)
                done = work(db)
                db.execute("COMMIT")
                return done
            except BaseException as exc:
                if db is not None and db.in_transaction:
                    try:
                        db.execute("ROLLBACK")
                    except sqlite3.Error:
                        pass
                if write and reclaim_reserve(self.home, exc):
                    return self.step(work, caller=caller)
                if isinstance(exc, (sqlite3.Error, OSError)):
                    self.close()
                    note_damage(self.home, exc)
                    raise DoorClosed("the door is damaged" if self.damaged() else f"the door's database: {exc}") from exc
                raise

    def close(self) -> None:
        with self._lock:
            if self._db is not None:
                self._db.close()
                self._db = None

    # --- agents

    @staticmethod
    def path_of(cwd: Path, session: str) -> str:
        # A dash for each character, as the binary does it. ``_encode_project_path`` makes one of several.
        folder = re.sub(r"[^A-Za-z0-9]", "-", str(cwd.expanduser().resolve(strict=False)))
        return f"{folder}/{session}.jsonl"

    def agent(self, path: str) -> str | None:
        """The agent whose conversation this is or was. One in the middle says in its first row whose it is."""
        return self.step(lambda db: self.owner(db, path), write=False)

    def owner(self, db: sqlite3.Connection, path: str) -> str | None:
        own = self._start(path).get("agent") or Path(path).stem
        row = db.execute(_FIND, (path, own)).fetchone()
        return row["id"] if row else None

    def _start(self, path: str) -> dict:
        """The first row of a conversation. Nothing if it isn't there, or is a copy under another name."""
        try:
            with open(self.home / path, "rb") as file:
                start = json.loads(file.readline())
            return start if start.get("session") == Path(path).stem else {}
        except (OSError, ValueError, AttributeError):
            return {}

    def _sessions(self, agent: str, path: str) -> list[str]:
        """The session an agent is in, and those before it. OBS names an older one until it has shown the new one."""
        if path not in self._older:
            out = [Path(path).stem]
            while out[-1] != agent:
                before = (self._start(str(Path(path).with_name(f"{out[-1]}.jsonl"))).get("from") or {}).get("session")
                if not before or before in out:
                    return [*out, agent]
                out.append(before)
            self._older[path] = out  # a first row never changes
        return self._older[path]

    def turn(self, agent: str) -> str | None:
        """One of the messages of the turn that runs now, or of the last one if none runs."""
        row = self.step(lambda db: db.execute(
            "SELECT id FROM message WHERE agent = ? AND state <> 'waiting' AND goes <> 'work' "
            "ORDER BY state = 'open' DESC, ended DESC, n DESC LIMIT 1", (agent,)).fetchone(), write=False)
        return row["id"] if row else None

    def put(self, agent: str, messages: list[Message], also=None, path=None, turn=None, *, telegram=None,
            route: tuple[str, int, int] | None = None, owner: str | None = None, switch: bool = False) -> set[str]:
        """A new agent, its first messages and the receipts all commit together. Copies start after the copied rows."""
        def work(db):
            orders, stopped, stale = {}, set(), set()
            for mid, source in (telegram or {}).items():
                row = db.execute("SELECT rowid,topic,state,json_extract(raw,'$.obs_owner') AS owner "
                                 "FROM telegram WHERE bot=? AND chat=? AND message=?", source).fetchone()
                if row is None:
                    if owner:
                        stale.add(mid)
                    continue
                if row['state'] == 'done' or (owner and row['owner'] != owner):
                    stale.add(mid)
                    continue
                orders[mid] = row['rowid']
                if row['state'] == 'stopped':
                    stopped.add(mid)
            if orders:
                # No later writer can commit across a hole in the topic, even
                # if it finished preflight first or selected a different agent.
                bot, chat, _ = telegram[next(iter(orders))]
                leads = {telegram[mid][2] for mid in orders}
                prior = db.execute("SELECT coalesce(json_extract(raw,'$.obs_lead'),message) FROM telegram "
                                   "WHERE bot=? AND chat=? AND topic IS (SELECT topic FROM telegram WHERE rowid=?) "
                                   "AND state!='done' AND why IN ('normalizing','transcribing','routed') AND rowid<?",
                                   (bot, chat, max(orders.values()), max(orders.values())))
                if any(r[0] not in leads for r in prior):
                    raise DoorClosed('an earlier input has not transferred yet')
            if owner and route:
                current = db.execute('SELECT a.id,a.path FROM obs_route r JOIN agent a ON a.id=r.agent '
                                     'WHERE r.bot=? AND r.chat=? AND r.topic=?', route).fetchone()
                # A timer or task can race another first launch, even onto a
                # different session. Receipt identity belongs to its source.
                for m in messages:
                    if m.id not in (telegram or {}) and db.execute(
                        'SELECT 1 FROM message WHERE id=? AND agent<>? UNION ALL SELECT 1 FROM retired WHERE id=?',
                        (m.id, agent, m.id)).fetchone():
                        stale.add(m.id)
                if messages and (all(m.id in stale for m in messages) or
                                 (current and current[0] != agent and not switch)):
                    raise Superseded(Path(current[1]).stem if current else None, stale)
            if messages and all(m.id in stale for m in messages):
                return set()
            if path is not None:
                if db.execute('SELECT 1 FROM withdrawn WHERE session IN (?,?)', (agent, Path(path).stem)).fetchone():
                    raise Withdrawn(path)
                parent, _ = turn or (None, None)
                db.execute("INSERT INTO agent(id,path,by,parent) VALUES(?,?,'obs',?) "
                           "ON CONFLICT(id) DO UPDATE SET by='obs' WHERE by<>'obs'", (agent, path, parent))
                file = self.home / path
                if file.exists() and not db.execute("SELECT 1 FROM message WHERE agent=?", (agent,)).fetchone():
                    db.execute("UPDATE agent SET shown_in=path, shown_to=? WHERE id=? AND shown_in IS NULL",
                               (file.stat().st_size, agent))
            ordered = iter(sorted((m for m in messages if m.id in orders), key=lambda m: orders[m.id]))
            batch = [next(ordered) if m.id in orders else m for m in messages if m.id not in stale]
            for m in batch:
                start = db.execute('DELETE FROM obs_start WHERE id=? RETURNING cut', (m.id,)).fetchone()
                if start and start[0]:
                    stopped.add(m.id)
            self._put(db, agent, batch, also, stopped=stopped)
            if orders:
                from obs_agent.update_table import mark_done
                mark_done(db, bot, chat, leads, 'in_door', owner=owner)
            if route is not None:
                db.execute('INSERT OR REPLACE INTO obs_route VALUES(?,?,?,?)', (*route, agent))
            self._list(agent, batch)
            return {m.id for m in batch}

        return self.step(work, caller=turn)

    @staticmethod
    def _put(db: sqlite3.Connection, agent: str, messages: list[Message],
             also: Callable[[sqlite3.Connection], None] | None = None, *, stopped=()) -> None:
        if not db.execute("SELECT 1 FROM agent WHERE id = ?", (agent,)).fetchone():
            raise DoorClosed(f"{agent}: the door doesn't know this agent any more")
        for m in messages:
            inserted = db.execute(
                # The same as `put` in the core's base.rs: one that only came back after damage waits again.
                "INSERT INTO message(id, agent, sender, goes, content, first, came) VALUES(?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(agent, id) DO UPDATE SET state = 'waiting', how = NULL, why = NULL, ended = NULL, "
                "shown = 0, cut = 0 WHERE state = 'over' AND read = 0 AND why = 'the door was damaged'",
                (m.id, agent, json.dumps(m.sender), m.goes, json.dumps(m.text),
                 json.dumps([{"type": "text", "text": m.first}]) if m.first else None, now()),
            )
            if inserted.rowcount and m.id in stopped:
                # Already stopped before it had a session. Carry that disposition
                # forward, not another agent-wide stop that could hit later work.
                db.execute("UPDATE message SET state='over',how='stopped',cut=1,stop=?,ended=? "
                           "WHERE agent=? AND id=?", (json.dumps({'person': 'Telegram'}), now(), agent, m.id))
        if also is not None:
            also(db)

    def _list(self, agent: str, messages: list[Message]) -> None:
        """A line for each in a plain file first, in case the database is damaged one day."""
        # A line that a full disk or a power cut left half written doesn't take the next one with it.
        lines = "".join(
            "\n" + json.dumps({"id": m.id, "agent": agent, "sender": m.sender, "goes": m.goes, "content": m.text,
                        "came": now(), **({"first": [{"type": "text", "text": m.first}]} if m.first else {})}) + "\n"
            for m in messages
        )
        if not lines:
            return
        with open(self.home / "door.txt", "ab", opener=lambda p, f: os.open(p, f, 0o600)) as out:
            out.write(lines.encode())
            out.flush()
            os.fdatasync(out.fileno())

    @staticmethod
    def cut(db, agent: str, who: str, at: str) -> None:
        db.execute('INSERT INTO stopping VALUES(?,?,?,NULL)', (agent, who, at))
        # The generic trigger spares a waiting person while a turn is open.
        # Telegram's ordered stop also holds those earlier inputs until the next one.
        db.execute("UPDATE message SET state='over',how='stopped',cut=1,stop=?,ended=? "
                   "WHERE agent=? AND state='waiting' AND json_extract(sender,'$.person') IS NOT NULL",
                   (who, at, agent))

    def stop(self, agents: list[str], by: dict[str, str], first: dict[str, list[Message]] | None = None,
             also: Callable[[sqlite3.Connection], None] | None = None,
             *, once: Callable[[sqlite3.Connection], bool] | None = None) -> bool:
        """Stops agents in one step. ``first`` is earlier OBS input; ``once`` claims a saved command."""
        def work(db: sqlite3.Connection) -> bool:
            if once is not None and not once(db):
                return False
            who, at = json.dumps(by), now()
            for agent in agents:
                messages = (first or {}).get(agent, [])
                self._put(db, agent, messages)
                self._list(agent, messages)
                self.cut(db, agent, who, at)
            if also is not None:
                also(db)
            return True

        return self.step(work)

    def withdrawn(self, session: str) -> bool:
        return self.step(lambda db: db.execute('SELECT 1 FROM withdrawn WHERE session=?', (session,)).fetchone(),
                         write=False) is not None

    def receipts(self, ids: list[str]) -> dict[str, str]:
        """The door owns accepted input, even if OBS crashed before dropping its source."""
        if not ids or not self.exists():
            return {}

        def work(db):
            result = {}
            for mid in ids:
                row = db.execute("SELECT coalesce(how,state) FROM message WHERE id=? "
                                 "AND why IS NOT 'the door was damaged' UNION ALL "
                                 "SELECT how FROM retired WHERE id=?", (mid, mid)).fetchone()
                if row:
                    result[mid] = row[0]
            return result
        return self.step(work, write=False)

    def give_up(self, agent: str | None, *, drained: bool = False, path: str | None = None) -> list[str]:
        """The agent goes back to today's binary: its rows are taken away, unless something is still open or
        waiting. Gives back what it never read, such as messages from before a stop."""
        expected = agent
        if path is None:
            if not agent:
                raise DoorClosed('no conversation to withdraw')
            path = self.standing(agent).path
        leaf = self.home / path

        def revision(stat):
            return stat.st_dev, stat.st_ino, stat.st_size, stat.st_ctime_ns

        def work(db: sqlite3.Connection) -> list[str]:
            try:
                current = revision(leaf.stat())
            except FileNotFoundError:
                current = None
            if current != checked:
                raise DoorClosed('the conversation changed during withdrawal')
            owner = self.owner(db, path)
            if not owner and drained and not expected:
                # Even a fork without its first message may have a writer in preflight.
                db.execute('INSERT OR IGNORE INTO withdrawn VALUES(?)', (Path(path).stem,))
                return []
            row = db.execute("SELECT running, began, path FROM agent WHERE id = ?", (owner,)).fetchone()
            if row is None or (expected and expected != owner):
                raise DoorClosed(f"{expected}: the door doesn't know this agent")
            agent = owner
            if path is not None and row['path'] != path:
                raise DoorClosed('a newer session owns the door; follow it before withdrawing')
            if process_runs(row["running"], row["began"]) or db.execute(
                    "SELECT 1 FROM message WHERE agent = ? AND (state <> 'over' OR (shown = 0 AND read = 1))",
                    (agent,)).fetchone():
                raise DoorClosed(f"{agent} still has something to do; stop it or let it finish first")
            unread = [r["content"] for r in db.execute(
                "SELECT content FROM message WHERE agent = ? AND read = 0 AND goes <> 'work' ORDER BY n", (agent,))]
            # A stopped, unread message belongs to the next turn. Never export it to
            # a console or discard it in an automatic switch. Test under the writer lock.
            if drained and (unread or db.execute(
                    'SELECT 1 FROM agent WHERE id=? AND (held IS NOT NULL OR go_on IS NOT NULL OR wake IS NOT NULL)',
                    (agent,)).fetchone()):
                raise DoorClosed(f'{agent} has unread input, a hold or scheduled work')
            db.executemany('INSERT OR IGNORE INTO withdrawn VALUES(?)',
                           [(sid,) for sid in self._sessions(agent, row['path'])])
            db.execute("INSERT OR REPLACE INTO retired SELECT id,agent,how,cut FROM message WHERE agent=? AND goes<>'work'",
                       (agent,))
            db.execute('DELETE FROM obs_route WHERE agent=?', (agent,))
            db.execute("DELETE FROM message WHERE agent = ?", (agent,))
            db.execute("DELETE FROM agent WHERE id = ?", (agent,))
            return unread

        # Legacy appends without File::open's recovery. A quiet door alone
        # doesn't rule out a dead writer's half-line or fenced multi-row batch.
        # Scan outside the shared DB transaction; keep the core's file lock
        # through commit and recheck the named leaf under the writer lock.
        try:
            try:
                stream = leaf.open('rb')
            except FileNotFoundError:
                checked = None  # before the first turn
                return self.step(work)
            with stream:
                fcntl.flock(stream, fcntl.LOCK_SH | fcntl.LOCK_NB)
                info = os.fstat(stream.fileno())
                checked = revision(info)
                if sum(map(len, committed_lines(stream, core=True))) != info.st_size:
                    raise DoorClosed('unfinished conversation write; let the core recover it first')
                # A dead writer releases the file before its Bash watchdog has
                # necessarily reaped its children. Match shell_guard::place.
                owner = self._start(path).get('agent') or leaf.stem
                key = owner.encode().hex()
                guard = self.home.joinpath('.obs-shell', *(key[i:i+80] for i in range(0, len(key), 80)))
                try:
                    lifetime = (guard / 'lifetime').open('rb')
                except FileNotFoundError:
                    if guard.is_dir() and any(p.name == 'lifetime.failure' or p.name.startswith('pending-') for p in guard.iterdir()):
                        raise ShellPending('shell cleanup needed before withdrawal')
                    return self.step(work)
                with lifetime:
                    fcntl.flock(lifetime, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    if (guard / 'lifetime.failure').exists() or any(p.name.startswith('pending-') for p in guard.iterdir()):
                        raise ShellPending('shell cleanup needed before withdrawal')
                    return self.step(work)
        except OSError as exc:
            raise DoorClosed('cannot verify the conversation before withdrawal') from exc

    def has_messages(self, agent: str) -> bool:
        return self.step(lambda db: db.execute("SELECT 1 FROM message WHERE agent = ?", (agent,)).fetchone(),
                         write=False) is not None

    def stop_old(self, seconds: float | None, keep: set[str | None]) -> list[str]:
        """After a crash: turns of OBS's agents in which nothing happened for this long are stopped
        instead of started again. ``None``: all of them, because nothing is to be resumed."""
        old: list[str] = []

        def select(db: sqlite3.Connection) -> bool:
            # Called inside stop's BEGIN IMMEDIATE. Even the decision to stop
            # nobody must follow a writer that just submitted fresh input.
            old.clear()
            for row in db.execute("SELECT id, path, running, began FROM agent WHERE by = 'obs' AND id IN "
                                  "(SELECT agent FROM message WHERE state <> 'over')").fetchall():
                if not keep.isdisjoint(self._sessions(row["id"], row["path"])):
                    continue
                if seconds is None:
                    old.append(row["id"])
                    continue
                newest = db.execute(
                    "SELECT max(came) FROM (SELECT max(came) AS came FROM message WHERE agent=? UNION ALL "
                    "SELECT t.came FROM obs_route r JOIN telegram t ON t.bot=r.bot AND t.chat=r.chat "
                    "AND coalesce(t.topic,0)=r.topic WHERE r.agent=? AND t.state='new' "
                    "AND t.why IN ('transcribing','normalizing','routed'))", (row['id'], row['id'])).fetchone()[0]
                at = datetime.fromisoformat(newest.replace("Z", "+00:00")).timestamp()
                try:
                    at = max(at, os.stat(self.home / row["path"]).st_mtime)
                except OSError:
                    pass
                if time.time() - at > seconds and not process_runs(row["running"], row["began"]):
                    old.append(row["id"])
            return bool(old)

        self.stop(old, {"obs": "nothing is resumed after this restart" if seconds is None else
                        "nothing happened for too long before the restart"}, once=select)
        return old

    # --- what comes out

    def standing(self, agent: str) -> Standing:
        def work(db: sqlite3.Connection) -> Standing:
            a = db.execute("SELECT * FROM agent WHERE id = ?", (agent,)).fetchone()
            if a is None:
                raise DoorClosed(f"{agent}: the door doesn't know this agent any more")
            turns, after = db.execute(
                "SELECT count(*) FILTER (WHERE goes <> 'work'), count(*) FILTER (WHERE goes = 'work') "
                "FROM message WHERE agent = ? AND state <> 'over'", (agent,)).fetchone()
            ended = db.execute("SELECT id, how, why, answer, read, goes FROM message "
                               "WHERE agent = ? AND state = 'over' AND shown = 0 ORDER BY n", (agent,)).fetchall()
            return Standing(a["path"], a["shown_in"], a["shown_to"] or 0, process_runs(a["running"], a["began"]), a["held"], turns, after,
                            [dict(row) for row in ended])

        return self.step(work, write=False)

    def senders(self, agent: str, ids: list[str]) -> tuple[tuple[str, str], ...]:
        def read(db):
            origins = []
            for mid in ids:
                row = db.execute('SELECT sender FROM message WHERE agent=? AND id=?', (agent, mid)).fetchone()
                value = json.loads(row['sender']) if row else None
                if isinstance(value, dict):
                    value = value.get('launcher') or value
                if isinstance(value, dict) and value.get('team') and value.get('agent'):
                    origins.append((value['team'], value['agent']))
            return tuple(dict.fromkeys(origins))
        return self.step(read, write=False)

    def last_answer(self, agent: str) -> str | None:
        row = self.step(lambda db: db.execute(
            "SELECT answer FROM message WHERE agent = ? AND state = 'over' AND goes <> 'work' ORDER BY ended DESC "
            "LIMIT 1", (agent,)).fetchone(), write=False)
        return row["answer"] if row else None

    def shown(self, agent: str, at: str, to: int, ids: list[str]) -> None:
        """OBS's outbox has everything up to here, on disk."""
        def work(db: sqlite3.Connection) -> None:
            db.execute("UPDATE agent SET shown_in = ?, shown_to = ? WHERE id = ?", (at, to, agent))
            db.executemany("UPDATE message SET shown = 1 WHERE agent = ? AND id = ?", [(agent, i) for i in ids])

        self.step(work)

    def due(self) -> dict[str, str]:
        """What OBS has to do for its agents, by any session each is or was in: ``turn`` if there's
        something to answer or to show, ``run`` if one only has to be started."""
        if not self.exists() or self.damaged():
            return {}
        rows = self.step(lambda db: db.execute(
            "SELECT a.id, a.path, a.running, a.began, "
            "EXISTS(SELECT 1 FROM message m WHERE m.agent = a.id AND m.goes <> 'work' "
            "       AND (m.state <> 'over' OR (m.shown = 0 AND m.read = 1))) AS turn, "
            "(EXISTS(SELECT 1 FROM message m WHERE m.agent = a.id AND m.goes = 'work' AND m.state <> 'over') "
            " OR a.go_on IS NOT NULL OR a.wake <= ?) AS run "
            "FROM agent a WHERE a.by = 'obs'", (now(),)).fetchall(), write=False)
        out = {}
        for row in rows:
            if row["turn"] or row["run"] and not process_runs(row["running"], row["began"]):
                out.update(dict.fromkeys(self._sessions(row["id"], row["path"]), "turn" if row["turn"] else "run"))
        return out


@dataclass
class Rows:
    """Rows of a conversation from a place on, across new sessions."""

    rows: list[tuple[str, int, dict]]  # the file, where the row begins, the row
    at: str
    to: int


def read_rows(home: Path, at: str, to: int) -> Rows:
    """What's written since. The files are on disk when this returns, so that a place noted after it
    can't be further than the file after a power cut."""
    out: list[tuple[str, int, dict]] = []
    visited = set()
    while True:
        if at in visited:
            raise DoorClosed('cycle in conversation continuations; repair the file')
        visited.add(at)
        try:
            stream = open(home / at, "rb")
        except FileNotFoundError:
            return Rows(out, at, to)
        with stream:
            stream.seek(to)
            whole = []
            for line in stream.read().split(b"\n")[:-1]:
                # Rows that belong together get their first brace last.
                if not line.startswith(b"{"):
                    break
                whole.append(line)
            if whole:
                os.fdatasync(stream.fileno())
        on, skip = None, 0
        for line in whole:
            row, start = json.loads(line), to
            to += len(line) + 1
            if row.get("type") == "obs-start":
                # A new session begins with what was said and shown in the old one.
                skip = int(row.get("copied") or 0)
                continue
            if skip:
                skip -= 1
                continue
            if row.get("type") == "obs-state":
                on = row.get("in") or on
            out.append((at, start, row))
        if not on:
            return Rows(out, at, to)
        at, to = str(Path(at).with_name(f"{on}.jsonl")), 0
