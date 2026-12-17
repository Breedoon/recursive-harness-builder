"""Keyed local inbox for the reserved-night PI → Check-ins root delivery.

Telegram sendMessage has no idempotency key. A lost response is never proof of
zero. Persist the claim before crossing that boundary; reconcile an interrupted
claim as ambiguous and disarm, rather than replaying it.
"""
from __future__ import annotations

import asyncio
from contextlib import contextmanager
from datetime import date, datetime, timezone
import json
from pathlib import Path
import re
import secrets
import sqlite3

from obs_agent.inbox_file import write_inbox_atomic
from obs_agent.spark_night import CHECK_INS_ROOT_ROUTE, ENABLE, PROOF, WARSAW, disarm

CHECK_INS = "2026-10-08-15-05-checkins"
HEADER = re.compile(r"morning-update (\d{4}-\d{2}-\d{2}) tag: (yes|no) team: \S+ holder: \S+ runner: \S+")


class NoPublication(Exception):
    """The route did not send, or Telegram positively rejected the first send."""


class PublicationRateLimited(NoPublication):
    """Telegram positively rate-limited the first send on an admitted route."""


class PublicationUncertain(Exception):
    """Telegram delivery is uncertain but the attested root and ledger are intact."""


class MorningInbox:
    def __init__(self, state_dir: Path):
        self.enable = state_dir / ENABLE.name
        self.directory = state_dir / "spark-pi-morning"
        self.db = self.directory / "receipts.sqlite3"
        self.private_inbox = (PROOF.parent / "managed-morning" if state_dir.resolve() == ENABLE.parent
                              else self.directory / "private-fixture")
        self.active: set[str] = set()

    @contextmanager
    def _transaction(self):
        self.directory.mkdir(mode=0o700, exist_ok=True)
        con = sqlite3.connect(self.db, isolation_level=None)
        try:
            con.execute("BEGIN IMMEDIATE")
            con.execute("""CREATE TABLE IF NOT EXISTS inbox (
                day TEXT PRIMARY KEY, key TEXT UNIQUE NOT NULL, chat INTEGER NOT NULL,
                thread INTEGER NOT NULL, state TEXT NOT NULL, wakes INTEGER NOT NULL,
                planned INTEGER NOT NULL DEFAULT 0, ack TEXT NOT NULL DEFAULT '[]',
                reservation_retained INTEGER NOT NULL DEFAULT 0, finished_utc TEXT)""")
            columns = {row[1] for row in con.execute("PRAGMA table_info(inbox)")}
            if "reservation_retained" not in columns:
                con.execute("ALTER TABLE inbox ADD COLUMN reservation_retained INTEGER NOT NULL DEFAULT 0")
            if "finished_utc" not in columns:
                con.execute("ALTER TABLE inbox ADD COLUMN finished_utc TEXT")
            yield con
            con.commit()
        finally:
            con.close()

    def recover_interrupted(self, *, now: datetime | None = None) -> None:
        if not self.db.exists():
            return
        today = (now or datetime.now(timezone.utc)).astimezone(WARSAW).date().isoformat()
        with self._transaction() as db:
            if db.execute(
                "SELECT 1 FROM inbox WHERE state='claimed' OR "
                "(day=? AND reservation_retained=0 AND state IN ('zero','ambiguous','duplicate','refused'))",
                (today,),
            ).fetchone():
                disarm(enable=self.enable)
            db.execute("UPDATE inbox SET state='ambiguous' WHERE state='claimed'")

    def _existing(self, day: str) -> bool:
        if not self.db.exists():
            return False
        with self._transaction() as db:
            return db.execute("SELECT 1 FROM inbox WHERE day=?", (day,)).fetchone() is not None

    @staticmethod
    def _result(key: str | None, state: str, wakes: int = 0, ack: list | None = None,
                *, reservation_retained: bool = False) -> dict:
        return {
            "success": state == "one",
            "outcome": f"pi_handoff_{state}",
            "key": key,
            "wake_claims": wakes,
            "telegram_message_ids": ack or [],
            "recovery_allowed": state == "zero" and wakes == 1,
            "reservation_retained": reservation_retained,
        }

    async def submit(self, content: str, summary: str | None, *, source_attested: bool,
                     wake, now: datetime | None = None) -> dict | None:
        """Return None only for the existing unarmed path. All managed results are metadata.

        ``wake`` is the exact root route's serialized, one-shot recipient; it
        plans expected chunks and acknowledges each from Telegram itself.
        """
        header, _, body = content.partition("\n")
        if not header.startswith("morning-update "):
            return None
        day = header.removeprefix("morning-update ").partition(" ")[0]
        recovery = bool(day) and summary == f"PI morning recovery {day}"
        try:
            day = date.fromisoformat(day).isoformat()
        except ValueError:
            day = ""
        if not (recovery or self.enable.exists() or self._existing(day)):
            return None
        if not source_attested:
            return self._result(None, "refused")
        parsed = HEADER.fullmatch(header)
        today = (now or datetime.now(timezone.utc)).astimezone(WARSAW).date().isoformat()
        route = CHECK_INS_ROOT_ROUTE
        if day != today or not parsed or not body.strip():
            disarm(enable=self.enable)
            with self._transaction() as db:
                db.execute("INSERT OR IGNORE INTO inbox(day,key,chat,thread,state,wakes) VALUES (?,?,?,?,'refused',0)",
                           (day, secrets.token_hex(16), *route))
            return self._result(None, "refused")
        with self._transaction() as db:
            row = db.execute(
                "SELECT key,state,wakes,ack,reservation_retained FROM inbox WHERE day=?", (day,),
            ).fetchone()
            if row:
                key, state, wakes, ack, retained = row
                if state == "claimed":
                    if key in self.active:
                        return self._result(key, "pending", wakes)
                    disarm(enable=self.enable)
                    db.execute("UPDATE inbox SET state='ambiguous' WHERE key=?", (key,))
                    return self._result(key, "ambiguous", wakes, json.loads(ack))
                if state != "zero" or not recovery or wakes != 1:
                    return self._result(key, state, wakes, json.loads(ack), reservation_retained=bool(retained))
                # Explicit recovery consumes the one remaining wake claim. The
                # original local inbox entry is immutable; ignore a new body.
                wakes = 2
                db.execute("UPDATE inbox SET state='claimed',wakes=2,planned=0,reservation_retained=0,"
                           "finished_utc=NULL WHERE key=?", (key,))
            else:
                if recovery:
                    return self._result(None, "refused")
                key, wakes = secrets.token_hex(16), 1
                # Commit a private inbox entry, then make it visible by inserting
                # the key and its only initial wake claim in one DB transaction.
                # No publication can occur from an unreferenced staging file.
                self.private_inbox.mkdir(mode=0o700, exist_ok=True)
                write_inbox_atomic(self.private_inbox / key, [parsed[2] == "yes", body])
                db.execute("INSERT INTO inbox(day,key,chat,thread,state,wakes) VALUES (?,?,?,?,'claimed',1)",
                           (day, key, *route))
        self.active.add(key)
        try:
            private_path = self.private_inbox / key
            try:
                tag, text = json.loads(private_path.read_text())
                await wake(route, private_path, day, text, tag, lambda n: self._plan(key, n),
                           lambda slot, msg_id: self._ack(key, route, slot, msg_id))
            except PublicationRateLimited:
                return self._finish(key, wakes, zero=True, retain=True)
            except PublicationUncertain:
                return self._finish(key, wakes, interrupted=True, retain=True)
            except NoPublication:
                return self._finish(key, wakes, zero=True)
            except asyncio.CancelledError:
                self._finish(key, wakes, interrupted=True)
                raise
            except Exception:
                # An exception may contain the payload. Do not log or return it.
                return self._finish(key, wakes, interrupted=True)
            return self._finish(key, wakes)
        finally:
            self.active.discard(key)

    def _plan(self, key: str, count: int) -> None:
        with self._transaction() as db:
            if count <= 0 or db.execute(
                "UPDATE inbox SET planned=? WHERE key=? AND state='claimed' AND planned=0", (count, key)
            ).rowcount != 1:
                raise RuntimeError("invalid publication plan")

    def _ack(self, key: str, route: tuple[int, int], slot: int, message_id: int) -> None:
        if type(message_id) is not int or message_id <= 0:
            raise RuntimeError("unconfirmed Telegram message")
        with self._transaction() as db:
            state, planned, raw = db.execute(
                "SELECT state,planned,ack FROM inbox WHERE key=? AND chat=? AND thread=?", (key, *route)
            ).fetchone()
            ack = json.loads(raw)
            if state != "duplicate" and 0 <= slot < len(ack) and ack[slot] == message_id:
                return
            if state == "claimed" and slot == len(ack) and slot < planned and message_id not in ack:
                ack.append(message_id)
                db.execute("UPDATE inbox SET ack=? WHERE key=?", (json.dumps(ack), key))
                return
            disarm(enable=self.enable)
            db.execute("UPDATE inbox SET state='duplicate' WHERE key=?", (key,))
        raise RuntimeError("conflicting Telegram acknowledgement")

    def _finish(self, key: str, wakes: int, *, zero: bool = False, interrupted: bool = False,
                retain: bool = False) -> dict:
        with self._transaction() as db:
            status, planned, raw = db.execute("SELECT state,planned,ack FROM inbox WHERE key=?", (key,)).fetchone()
            ack = json.loads(raw)
            retain = retain and status == "claimed" and planned > 0 and self.enable.exists()
            if status == "claimed":
                if not interrupted and not zero and planned > 0 and planned == len(ack):
                    status = "one"
                elif zero and not ack:
                    status = "zero"
                else:
                    status = "ambiguous"
            if status != "one" and not retain:
                disarm(enable=self.enable)
            db.execute("UPDATE inbox SET state=?,reservation_retained=?,finished_utc=? WHERE key=?",
                       (status, retain, datetime.now(timezone.utc).isoformat(), key))
        if status == "zero" and wakes >= 2 and not retain:
            (self.private_inbox / key).unlink(missing_ok=True)
        return self._result(key, status, wakes, ack, reservation_retained=retain)
