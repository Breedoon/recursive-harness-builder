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

from obs_agent.context_jsonl import _projects_root

PATIENCE_SECONDS = 30
# Why something is over after damage, as in the core's base.rs.
DAMAGED = "the door was damaged"
UNKNOWN = "the door doesn't know it"
_IDS = uuid.UUID("0b5c0de0-137d-4000-8000-000000000001")


class DoorClosed(RuntimeError):
    """The database is being filled again after damage, or nobody can open it."""


def is_core_file(path: Path) -> bool:
    try:
        with path.open("rb") as stream:
            return stream.readline(65536).startswith(b'{"type":"obs-start"')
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


def _in_use(file: Path) -> bool:
    """Whether a process has this conversation open."""
    try:
        with file.open("rb") as stream:
            fcntl.flock(stream, fcntl.LOCK_SH | fcntl.LOCK_NB)
            return False
    except BlockingIOError:
        return True
    except OSError:
        return False


def _full(exc: BaseException) -> bool:
    return getattr(exc, "sqlite_errorcode", None) == sqlite3.SQLITE_FULL or (
        isinstance(exc, OSError) and exc.errno in (errno.ENOSPC, errno.EDQUOT))


class Refused(RuntimeError):
    """The turn that wants to launch this agent was stopped."""


_FIND = "SELECT id FROM agent WHERE path = ?1 OR id = ?2 ORDER BY path = ?1 DESC"


class Door:
    def __init__(self, home: Path | None = None) -> None:
        self.home = home or _projects_root(None)
        self._db: sqlite3.Connection | None = None
        self._inode = 0
        self._made = 0
        self._lock = threading.RLock()

    def exists(self) -> bool:
        """Whether the core has made its tables. OBS keeps Telegram's updates in the same file, core or not."""
        path = self.home / "door.db"
        try:
            inode = os.stat(path).st_ino
        except OSError:
            return False
        if inode != self._made:
            db = sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True, timeout=PATIENCE_SECONDS)
            try:
                if not db.execute("SELECT 1 FROM sqlite_master WHERE name = 'agent'").fetchone():
                    return False
            except sqlite3.Error as exc:
                raise DoorClosed(f"the door's database: {exc}") from exc
            finally:
                db.close()
            self._made = inode
        return True

    def damaged(self) -> bool:
        return (self.home / "door.damaged").exists()

    def make(self, core: str) -> None:
        """Lets the core make the tables. If the database is damaged, it puts it aside and fills a new one."""
        self.home.mkdir(parents=True, exist_ok=True)
        subprocess.run([core, "door", str(self.home)], check=True, capture_output=True, timeout=60)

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
            db.execute("PRAGMA synchronous=FULL")
            self._db, self._inode = db, inode
        return self._db

    def step(self, work: Callable[[sqlite3.Connection], Any], *, write: bool = True) -> Any:
        """Whole or not at all. Blocks, so call it off the event loop."""
        with self._lock:
            if self.damaged():
                raise DoorClosed("the door's database was damaged and is being filled again")
            db = None
            try:
                db = self._connect()
                db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
                done = work(db)
                db.execute("COMMIT")
                return done
            except BaseException as exc:
                if db is not None and db.in_transaction:
                    try:
                        db.execute("ROLLBACK")
                    except sqlite3.Error:
                        pass
                if write and _full(exc) and self._makes_room():
                    return self.step(work)
                if isinstance(exc, (sqlite3.Error, FileNotFoundError)):
                    self.close()
                    raise DoorClosed(f"the door's database: {exc}") from exc
                raise

    def _makes_room(self) -> bool:
        """The disk is full: gives back the space that the core has set aside, 64 MB for each folder."""
        for reserve in self.home.glob("*/.obs-reserve"):
            try:
                reserve.unlink()
                return True
            except OSError:
                pass
        return False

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
        """The agent whose conversation this is, or whose first one it was."""
        row = self.step(lambda db: db.execute(_FIND, (path, Path(path).stem)).fetchone(), write=False)
        return row["id"] if row else None

    def turn(self, agent: str) -> str | None:
        """One of the messages the turn is for that runs now. ``None`` if none runs, or it's being stopped."""
        row = self.step(lambda db: db.execute(
            "SELECT id, max(stop IS NOT NULL) AS stopped FROM message WHERE agent = ? AND state = 'open' "
            "AND goes <> 'work'", (agent,)).fetchone(), write=False)
        return None if row["stopped"] else row["id"]

    def refused(self, agent: str, turn: str | None) -> bool:
        """Whether what this agent's turn wants to launch now is refused, because the turn was stopped. The
        same as ``refused`` in the core's base.rs."""
        return self.step(lambda db: self._refused(db, agent, turn), write=False)

    @staticmethod
    def _refused(db: sqlite3.Connection, agent: str, turn: str | None) -> bool:
        if turn is not None:
            there = db.execute("SELECT stop, how, why FROM message WHERE agent = ? AND id = ?", (agent, turn)).fetchone()
            if there is None or there["how"] == "failed" and there["why"] in (DAMAGED, UNKNOWN):
                return True  # after damage nobody knows whether it was stopped
            return there["stop"] is not None and there["how"] != "failed"
        # Nobody says which turn it is: is the last thing that happened there a stop?
        last = db.execute("SELECT how, stop FROM message WHERE agent = ? AND goes <> 'work' AND state <> 'waiting' "
                          "ORDER BY state = 'open' DESC, ended DESC, n DESC LIMIT 1", (agent,)).fetchone()
        return last is not None and last["stop"] is not None and last["how"] in (None, "stopped")

    def ensure(self, path: str, turn: tuple[str, str | None] | None = None) -> str:
        """The agent of this conversation, started and shown by OBS from now on. What its file says
        already isn't shown again: it's a copy, or a conversation from before. ``turn``: the parent that
        launches it, and one of the messages that turn is for. If it was stopped meanwhile, there's no child."""
        session, file = Path(path).stem, self.home / path

        def work(db: sqlite3.Connection) -> str:
            row = db.execute(_FIND, (path, session)).fetchone()
            agent = row["id"] if row else session
            if row is None:
                if turn is not None and self._refused(db, *turn):
                    raise Refused("the turn that launched it was stopped")
                db.execute("INSERT INTO agent(id, path, parent) VALUES(?, ?, ?)",
                           (session, path, turn and turn[0]))
            db.execute("UPDATE agent SET by = 'obs' WHERE id = ? AND by <> 'obs'", (agent,))
            if file.exists() and not db.execute("SELECT 1 FROM message WHERE agent = ?", (agent,)).fetchone():
                db.execute("UPDATE agent SET shown_in = path, shown_to = ? WHERE id = ? AND shown_in IS NULL",
                           (file.stat().st_size, agent))
            return agent

        return self.step(work)

    # --- what goes in

    def put(self, agent: str, messages: list[Message],
            also: Callable[[sqlite3.Connection], None] | None = None) -> None:
        """Leaves messages, all in one step. One that's there already isn't put again.
        ``also`` belongs to the same step, such as Telegram's updates that are dealt with now."""
        self._list(agent, messages)
        self.step(lambda db: self._put(db, agent, messages, also))

    @staticmethod
    def _put(db: sqlite3.Connection, agent: str, messages: list[Message],
             also: Callable[[sqlite3.Connection], None] | None = None) -> None:
        if messages and not db.execute("SELECT 1 FROM agent WHERE id = ?", (agent,)).fetchone():
            raise DoorClosed(f"{agent}: the door doesn't know this agent any more")
        for m in messages:
            db.execute(
                # The same as `put` in the core's base.rs: one that only came back after damage waits again.
                "INSERT INTO message(id, agent, sender, goes, content, first, came) VALUES(?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(agent, id) DO UPDATE SET state = 'waiting', how = NULL, why = NULL, ended = NULL, "
                "shown = 0 WHERE state = 'over' AND read = 0 AND why = 'the door was damaged'",
                (m.id, agent, json.dumps(m.sender), m.goes, json.dumps(m.text),
                 json.dumps([{"type": "text", "text": m.first}]) if m.first else None, now()),
            )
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
        while True:
            out = os.open(self.home / "door.txt", os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
            try:
                if os.write(out, lines.encode()) < len(lines.encode()):
                    raise OSError(errno.ENOSPC, "only a part was written")
                os.fdatasync(out)
                return
            except OSError as exc:
                if not (_full(exc) and self._makes_room()):
                    raise DoorClosed(f"door.txt: {exc}") from exc
            finally:
                os.close(out)

    def stop(self, agents: list[str], by: dict[str, str], first: dict[str, list[Message]] | None = None,
             also: Callable[[sqlite3.Connection], None] | None = None) -> None:
        """Stops agents, a whole tree in one step. ``first``: messages OBS still had for them, which came
        before the stop. ``also`` as in ``put``."""
        first = first or {}
        for agent, messages in first.items():
            self._list(agent, messages)

        def work(db: sqlite3.Connection) -> None:
            who, at = json.dumps(by), now()
            for agent in agents:
                a = db.execute("SELECT path, running, began FROM agent WHERE id = ?", (agent,)).fetchone()
                if a is None or not process_runs(a["running"], a["began"]) and _in_use(self.home / a["path"]):
                    raise DoorClosed(f"{agent} runs, and isn't in the new database after damage yet")
            for agent in agents:
                self._put(db, agent, first.get(agent, []))
                # The same as `stop` in the core's base.rs.
                turn = db.execute("SELECT 1 FROM message WHERE agent = ? AND state = 'open' AND goes <> 'work'",
                                  (agent,)).fetchone() is not None
                db.execute("UPDATE message SET stop = ? WHERE agent = ? AND state = 'open' AND stop IS NULL",
                           (who, agent))
                db.execute("UPDATE message SET state = 'over', how = 'stopped', stop = ?, ended = ? "
                           "WHERE agent = ? AND state = 'waiting' "
                           "AND (NOT ? OR json_extract(sender, '$.person') IS NULL)", (who, at, agent, turn))
                db.execute("UPDATE agent SET wake = NULL, go_on = NULL WHERE id = ?", (agent,))
            if also is not None:
                also(db)

        self.step(work)

    def give_up(self, agent: str) -> list[str]:
        """The agent goes back to today's binary: its rows are taken away, unless something is still open or
        waiting. Gives back what it never read, such as messages from before a stop."""
        def work(db: sqlite3.Connection) -> list[str]:
            row = db.execute("SELECT running, began FROM agent WHERE id = ?", (agent,)).fetchone()
            if row is None:
                raise DoorClosed(f"{agent}: the door doesn't know this agent")
            if process_runs(row["running"], row["began"]) or db.execute(
                    "SELECT 1 FROM message WHERE agent = ? AND (state <> 'over' OR (shown = 0 AND read = 1))",
                    (agent,)).fetchone():
                raise DoorClosed(f"{agent} still has something to do; stop it or let it finish first")
            unread = [r["content"] for r in db.execute(
                "SELECT content FROM message WHERE agent = ? AND read = 0 AND goes <> 'work' ORDER BY n", (agent,))]
            db.execute("DELETE FROM message WHERE agent = ?", (agent,))
            db.execute("DELETE FROM agent WHERE id = ?", (agent,))
            return unread

        return self.step(work)

    def has_messages(self, agent: str) -> bool:
        return self.step(lambda db: db.execute("SELECT 1 FROM message WHERE agent = ?", (agent,)).fetchone(),
                         write=False) is not None

    def stop_old(self, seconds: float | None, keep: set[str | None]) -> list[str]:
        """After a crash: turns of OBS's agents in which nothing happened for this long are stopped
        instead of started again. ``None``: all of them, because nothing is to be resumed."""
        def work(db: sqlite3.Connection) -> list[str]:
            old = []
            for row in db.execute("SELECT id, path, running, began FROM agent WHERE by = 'obs' AND id IN "
                                  "(SELECT agent FROM message WHERE state <> 'over')").fetchall():
                if Path(row["path"]).stem in keep:
                    continue
                if seconds is None:
                    old.append(row["id"])
                    continue
                newest = db.execute("SELECT max(came) FROM message WHERE agent = ?", (row["id"],)).fetchone()[0]
                at = datetime.fromisoformat(newest.replace("Z", "+00:00")).timestamp()
                try:
                    at = max(at, os.stat(self.home / row["path"]).st_mtime)
                except OSError:
                    pass
                if time.time() - at > seconds and not process_runs(row["running"], row["began"]):
                    old.append(row["id"])
            return old

        old = self.step(work, write=False)
        if old:
            self.stop(old, {"obs": "nothing is resumed after this restart" if seconds is None else
                             "nothing happened for too long before the restart"})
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
        """What OBS has to do for its agents, by the session each is in: ``turn`` if there's something to
        answer or to show, ``run`` if one only has to be started."""
        if not self.exists() or self.damaged():
            return {}
        rows = self.step(lambda db: db.execute(
            "SELECT a.path, a.running, a.began, "
            "EXISTS(SELECT 1 FROM message m WHERE m.agent = a.id AND m.goes <> 'work' "
            "       AND (m.state <> 'over' OR (m.shown = 0 AND m.read = 1))) AS turn, "
            "(EXISTS(SELECT 1 FROM message m WHERE m.agent = a.id AND m.goes = 'work' AND m.state <> 'over') "
            " OR a.go_on IS NOT NULL OR a.wake <= ?) AS run "
            "FROM agent a WHERE a.by = 'obs'", (now(),)).fetchall(), write=False)
        out = {}
        for row in rows:
            if row["turn"]:
                out[Path(row["path"]).stem] = "turn"
            elif row["run"] and not process_runs(row["running"], row["began"]):
                out[Path(row["path"]).stem] = "run"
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
    while True:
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
