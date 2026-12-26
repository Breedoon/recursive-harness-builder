"""Durable text delivery. One Telegram runtime owns the state DB and its senders."""

from __future__ import annotations

import asyncio
import html
import logging
import re
import sqlite3
import time
from collections import Counter
from contextlib import asynccontextmanager
from dataclasses import dataclass

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, ReplyParameters
from telegram.error import BadRequest, Forbidden, InvalidToken, RetryAfter

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class Ticket:
    # Negative local references are never Telegram ids. They can survive in a
    # task generation or a pending binding until Telegram supplies the real id.
    message_id: int


class WrongTopic(BadRequest):
    """The sender returned a message outside the requested topic."""


class Outbox:
    # A peer can still post to General just after another bot sees a topic
    # disappear. Use the longer deletion recheck interval before handing off.
    MISSING_PEER_GRACE = 10.0
    DEAD_ANCHOR_TTL = 600.0  # a refused anchor is retried after this, even on a live topic
    ALIVE_PROOF = 30.0  # how recent another bot's anchored send must be to allow UNANCHORED
    UNANCHORED = 0  # anchor() result: send without a reply, by the rule in anchor()
    # vault-lvgsp (24 Dec 2026): a deleted topic can live on at Telegram as an
    # empty shell. No bot may reply to its root, nobody is told 'thread not
    # found', its metadata reads open, and a plain post appears in General. A
    # live topic with an unreachable root answers exactly the same, except
    # that its earlier messages still exist. So before a plain post, topic_life
    # asks for those, with a send Telegram always refuses. This many findings
    # that they are all gone, GONE_GAP apart, mean the topic is lost.
    GONE_VOTES = 2
    GONE_GAP = 10.0
    GONE_TTL = 1800.0
    PROOF_TTL = 60.0  # a landing or a surviving message vouches for plain posts this long
    UNSURE_TTL = 30.0  # an 'unknown' answer is reused this long
    LONG_FLOOD = 60.0  # a bot flooded longer than this is not waited for
    KNOWN_MESSAGES = 6  # newest known messages asked for, beside a few of the oldest and of the users'
    # Telegram resolves the reply target first and then refuses the button
    # (callback data over 64 bytes), so this send can never be delivered.
    REFUSED_KEYBOARD = InlineKeyboardMarkup([[InlineKeyboardButton('x', callback_data='x' * 200)]])
    LIVE_AFTER = 120.0  # all refused this long, never 'thread not found': treat as live

    def __init__(self, store, route_type, acknowledge, topic_lost, senders, interval):
        self.store = store
        self.db = store._require_conn()
        self.route_type = route_type
        self.acknowledge = acknowledge
        self.topic_lost = topic_lost
        self.senders = senders
        self.interval = interval
        self.wake = asyncio.Event()
        self.worker = None
        self.active = {}
        self.focus = {}
        self.last_admission = {}
        self.pool_size = {}  # sampling senders just to count them would advance round-robin
        self.foreground_streak = 0
        self.chat_streak = Counter()
        self.receipts = {}  # A known ID whose SQLite write must still be retried.
        self.off_topic = {}  # (route, sender) -> time to reconsider that pairing
        self.busy_author = {}  # route -> deadline only while all author calls are occupied
        self.retracting = set()
        self.unsaved_retractions = {}  # Known IDs during a temporary SQLite write failure.
        self.retraction_worker = None
        self.dispatching = set()  # until the API slot has actually been charged
        self.inflight = Counter()
        self.confirmations = {}
        self.priority_calls = {}  # route -> (generation, head-start deadline)
        # Reply anchors a sender could not address in a forum topic. Memory
        # only: a restart simply tries the topic root again.
        self.dead_anchors = {}  # route -> {sender: {message id: refused at}}
        self.anchor_rounds = Counter()  # route -> consecutive rounds without any anchor
        self.alive = {}  # route -> (time, sender) of the last send with a required reply
        self.missing_seen = {}  # route -> last 'thread not found' from any sender
        self.anchorless_since = {}  # route -> first round in which no sender had an anchor
        self.gone_votes = {}  # route -> times its known messages were all found gone
        self.proof = {}  # route -> last time the topic was seen alive
        self.unsure = {}  # route -> last time topic_life could not tell
        self.next_report = 0
        self.db.executescript('''
            CREATE TABLE IF NOT EXISTS telegram_outbox (
                seq INTEGER PRIMARY KEY AUTOINCREMENT, chat INTEGER NOT NULL, topic INTEGER NOT NULL,
                created REAL NOT NULL, body TEXT, mode TEXT, silent INTEGER, reply INTEGER,
                urgent INTEGER, system INTEGER, session TEXT, uuid TEXT, role TEXT,
                due REAL DEFAULT 0, attempts INTEGER DEFAULT 0, missing INTEGER DEFAULT 0,
                tried TEXT DEFAULT '', confirmed INTEGER, sent INTEGER, failed TEXT
            );
            CREATE INDEX IF NOT EXISTS telegram_ready ON telegram_outbox(chat,topic,seq)
                WHERE sent IS NULL AND failed IS NULL;
            CREATE INDEX IF NOT EXISTS telegram_receipt ON telegram_outbox(chat,topic,sent)
                WHERE sent IS NOT NULL;
            CREATE TABLE IF NOT EXISTS telegram_delivery_focus (
                chat INTEGER, topic INTEGER, rank INTEGER NOT NULL, PRIMARY KEY(chat,topic)
            );
            CREATE TABLE IF NOT EXISTS telegram_recent_input (
                chat INTEGER, topic INTEGER, until REAL NOT NULL, PRIMARY KEY(chat,topic)
            );
            CREATE TABLE IF NOT EXISTS telegram_fairness (
                chat INTEGER PRIMARY KEY, streak INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS telegram_urgent_age (
                chat INTEGER PRIMARY KEY, admitted INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS telegram_send_slot (
                sender INTEGER, chat INTEGER, until REAL, PRIMARY KEY(sender,chat)
            );
            CREATE TABLE IF NOT EXISTS telegram_topic_quarantine (
                sender INTEGER, chat INTEGER, topic INTEGER, until REAL, PRIMARY KEY(sender,chat,topic)
            );
            CREATE TABLE IF NOT EXISTS telegram_retraction (
                sender INTEGER, chat INTEGER, mid INTEGER, topic INTEGER, due REAL DEFAULT 0,
                attempts INTEGER DEFAULT 0, failed TEXT, PRIMARY KEY(sender,chat,mid)
            );
            CREATE TABLE IF NOT EXISTS telegram_root_unreachable (
                chat INTEGER, topic INTEGER, since REAL, PRIMARY KEY(chat,topic)
            );
        ''')
        # Topics proven alive although no bot may reply to their root.
        self.root_unreachable = {self.route_type(chat, topic) for chat, topic in
                                 self.db.execute('SELECT chat,topic FROM telegram_root_unreachable')}
        # A second bot may not be able to address the first bot's own
        # messages. Store the author with the original durable receipt.
        columns = {r[1] for r in self.db.execute("PRAGMA table_info(telegram_outbox)")}
        if "receipt_sender" not in columns:
            self.db.execute("ALTER TABLE telegram_outbox ADD COLUMN receipt_sender INTEGER")
        if "purpose" not in columns:
            self.db.execute("ALTER TABLE telegram_outbox ADD COLUMN purpose TEXT")
        # Legacy urgent=1 remains ahead of background rows. A new input gets
        # a higher generation. Re-entering its runner must not refresh its rank.
        self.generation = self.db.execute(
            "SELECT max(1, coalesce((SELECT max(rank) FROM telegram_delivery_focus),0), "
            "coalesce(max(urgent),0)) FROM telegram_outbox WHERE sent IS NULL AND failed IS NULL"
        ).fetchone()[0]
        now = time.time()
        self.db.execute('DELETE FROM telegram_send_slot WHERE until<=?', (now,))
        self.urgent_age = Counter(dict(self.db.execute("SELECT chat,admitted FROM telegram_urgent_age")))
        self.chat_streak.update(dict(self.db.execute("SELECT chat,streak FROM telegram_fairness")))
        # Chat zero, as in the send budget, is the cross-chat counter.
        self.foreground_streak = self.chat_streak.pop(0, 0)
        self.slots = {(r[0], r[1]): r[2] for r in self.db.execute('SELECT * FROM telegram_send_slot')}
        # Pacing deadlines alone, without quarantines (memory; after a restart
        # a topic create can at worst follow a message without the gap).
        self.paced = {}
        # A successful deletion doesn't make this sender safe for the next row.
        self.db.execute('DELETE FROM telegram_topic_quarantine WHERE until<=?', (now,))
        for sender, chat, topic, until in self.db.execute('SELECT * FROM telegram_topic_quarantine'):
            self.off_topic[self.route_type(chat, topic), sender] = until
        for sender, chat, topic, due in self.db.execute(
                'SELECT sender,chat,topic,due FROM telegram_retraction WHERE failed IS NULL'):
            self.off_topic[self.route_type(chat, topic), sender] = max(now + 60, due)

    def start(self):
        if self.worker is None or self.worker.done():
            self.worker = asyncio.create_task(self._run(), name='telegram-outbox')
        self.wake.set()

    async def stop(self):
        if self.worker:
            self.worker.cancel()
            await asyncio.gather(self.worker, return_exceptions=True)
        tasks = list(self.active.values())
        if self.retraction_worker:
            tasks.append(self.retraction_worker)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    def prioritize(self, route, *, fresh=False, active=True, human=False):
        if fresh or route not in self.focus:
            self.generation += 1
            rank = self.generation
        else:
            rank = self.focus[route]
        key = route.chat_id, route.thread_id or 0
        with self.store.transaction():
            if human:
                # Follow-up preference survives a restart. The active turn's own
                # rank lasts independently (observed foreground p90 was 134 s).
                now = time.time()
                self.db.execute('DELETE FROM telegram_recent_input WHERE until<=?', (now,))
                self.db.execute('INSERT OR REPLACE INTO telegram_recent_input VALUES(?,?,?)', (*key, now + 150))
            changed = self.db.execute(
                "UPDATE telegram_outbox SET urgent=max(coalesce(urgent,0),?) WHERE chat=? AND topic=? "
                "AND sent IS NULL AND failed IS NULL", (rank, *key),
            ).rowcount
            if active and self.focus.get(route) != rank:
                self.db.execute("INSERT OR REPLACE INTO telegram_delivery_focus VALUES(?,?,?)", (*key, rank))
        if active:
            self.focus[route] = rank
        self.wake.set()
        return changed

    def restore_focus(self, resumes):
        # The marker owns turn lifetime, SQLite owns newer promotions, even
        # after all the old rows drain. Pending-only boosts never enter here.
        saved = {self.route_type(chat, topic or None): rank for chat, topic, rank in
                 self.db.execute("SELECT chat,topic,rank FROM telegram_delivery_focus")}
        stale = saved.keys() - resumes.keys() - self.focus.keys()
        with self.store.transaction():
            self.db.executemany("DELETE FROM telegram_delivery_focus WHERE chat=? AND topic=?",
                                ((r.chat_id, r.thread_id or 0) for r in stale))
        for route, snapshot in resumes.items():
            rank = max(snapshot, saved.get(route, 0), self.focus.get(route, 0))
            if rank:
                self.focus[route] = rank
                self.generation = max(self.generation, rank)

    def finish(self, route):
        if self.focus.pop(route, None) is not None:
            self.db.execute("DELETE FROM telegram_delivery_focus WHERE chat=? AND topic=?",
                            (route.chat_id, route.thread_id or 0))

    def stats(self):
        row = self.db.execute(
            "SELECT count(*), min(created), sum(attempts), sum(confirmed IS NOT NULL) "
            "FROM telegram_outbox WHERE sent IS NULL AND failed IS NULL"
        ).fetchone()
        failed = self.db.execute("SELECT count(*) FROM telegram_outbox WHERE failed != 'superseded progress'").fetchone()[0]
        cleanup, rejected = self.db.execute(
            'SELECT count(*) - count(failed),count(failed) FROM telegram_retraction'
        ).fetchone()
        return dict(pending=row[0], oldest_s=max(0, int(time.time() - row[1])) if row[0] else 0,
                    retries=row[2] or 0, projecting=row[3] or 0, failed=failed,
                    retract_pending=cleanup + len(self.unsaved_retractions), retract_failed=rejected)

    def answer_ready(self, route):
        # Called inside the answer's transaction. Retire only standalone, silent
        # tool progress, never prose, notices, reply anchors, or an active head.
        # Keep a terminal record even for older readers; never invent a receipt.
        key = route.chat_id, route.thread_id or 0
        active = self.db.execute('''SELECT min(seq) FROM telegram_outbox WHERE chat=? AND topic=?
            AND sent IS NULL AND failed IS NULL''', key).fetchone()[0] if route in self.active else None
        self.db.execute('''UPDATE telegram_outbox AS p SET failed='superseded progress', body=NULL
            WHERE chat=? AND topic=? AND purpose='progress' AND seq IS NOT ?
            AND sent IS NULL AND failed IS NULL AND confirmed IS NULL AND attempts=0
            AND silent=1 AND system=0 AND reply IS NULL AND tried='' AND missing=0
            AND NOT EXISTS (SELECT 1 FROM telegram_outbox r WHERE r.chat=p.chat AND r.topic=p.topic
                            AND r.sent IS NULL AND r.failed IS NULL AND r.reply=-p.seq)''', (*key, active))

    def put(self, route, body, mode, silent, reply, *, system=False, binding=None, purpose=None):
        session, uuid, role = binding or (None, None, None)
        result = self.db.execute('''INSERT INTO telegram_outbox
            (chat,topic,created,body,mode,silent,reply,urgent,system,session,uuid,role,purpose)
            VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)''',
            (route.chat_id, route.thread_id or 0, time.time(), body, mode, silent, reply,
             self.focus.get(route, 0), system, session, uuid, role, purpose))
        self.wake.set()
        return Ticket(-result.lastrowid)

    def last_sequence(self):
        return self.db.execute('SELECT coalesce(max(seq), 0) FROM telegram_outbox').fetchone()[0]

    def receipt_sequence(self, route, message_id):
        row = self.db.execute('SELECT seq FROM telegram_outbox WHERE chat=? AND topic=? AND sent=?',
                              (route.chat_id, route.thread_id or 0, message_id)).fetchone()
        return row[0] if row else None

    def resolve(self, route, ref):
        if ref is None or ref >= 0:
            return ref
        row = self.db.execute('SELECT sent FROM telegram_outbox WHERE seq=? AND chat=? AND topic=?',
                              (-ref, route.chat_id, route.thread_id or 0)).fetchone()
        return row[0] if row else None

    def _reply_author(self, row):
        if not row['reply'] or row['reply'] >= 0 or row['attempts']:
            return None
        origin = self.db.execute(
            'SELECT receipt_sender FROM telegram_outbox WHERE seq=? AND chat=? AND topic=? AND sent IS NOT NULL',
            (-row['reply'], row['chat'], row['topic']),
        ).fetchone()
        return origin[0] if origin else None

    def bind(self, route, ref, session, uuid, role):
        real = self.resolve(route, ref)
        if real is None:
            self.db.execute('UPDATE telegram_outbox SET session=?, uuid=?, role=? '
                            'WHERE seq=? AND chat=? AND topic=? AND failed IS NULL',
                            (session, uuid, role, -ref, route.chat_id, route.thread_id or 0))
        return real

    def forget_bindings(self, route):
        self.db.execute('UPDATE telegram_outbox SET session=NULL,uuid=NULL,role=NULL '
                        'WHERE chat=? AND topic=? AND sent IS NULL AND failed IS NULL',
                        (route.chat_id, route.thread_id or 0))

    def anchor(self, route, sender, reply=None):
        """The message a forum-topic send must reply to, or None.

        A send that names only message_thread_id can land in General when
        the sender still holds a deleted topic. A required reply to a message
        inside the topic fails closed instead. Use the requested reply, else
        the topic root, else this sender's own latest receipt there (one
        only: every probe spends this bot's per-chat pacing slot). A
        missing anchor is never a topic-deletion vote: only 'thread not found'
        is, and it still needs the full rounds and rechecks.
        """
        if reply or route.thread_id is None:
            return reply
        now = time.time()
        dead = {mid for mid, at in self.dead_anchors.get(route, {}).get(sender, {}).items()
                if now - at < self.DEAD_ANCHOR_TTL}
        # Only the topic root may be an implicit anchor: Telegram shows a reply
        # to any other message as a quote, which Daniel found distracting on
        # every message (2026-12-22 21:45Z). Long-lived topics can have a root
        # no bot may reply to (Proc work, seen live 22 December). Once such a
        # topic has proven itself alive (LIVE_AFTER below), it is remembered,
        # across restarts, and later messages post plainly at once.
        if route in self.root_unreachable:
            return self.UNANCHORED
        if route.thread_id not in dead:
            return route.thread_id
        # A bot may be unable to reply to another bot's messages, including
        # the root of a topic the primary bot created. While a different bot
        # has just proven the topic alive with a required reply, and nobody
        # has seen it missing since, this sender may post once unanchored;
        # that receipt is its own anchor afterwards. A wrong-topic receipt is
        # still retracted and quarantined by check_destination.
        # The proof must postdate this sender's own refusal of the root: a
        # refusal right after a deletion is otherwise covered by an older proof.
        at, prover = self.alive.get(route, (0, None))
        refused = self.dead_anchors[route][sender][route.thread_id]
        if (prover != sender and now - at < self.ALIVE_PROOF
                and at > max(refused, self.missing_seen.get(route, 0))):
            return self.UNANCHORED
        # Every bot has been refused every anchor for LIVE_AFTER seconds and
        # none was ever told the thread is missing: a deleted topic says so
        # within about a minute, so this one is alive with an unreachable
        # root. Post unanchored; check_destination still retracts a misroute.
        since = self.anchorless_since.get(route)
        if since and now - since >= self.LIVE_AFTER and self.missing_seen.get(route, 0) < since:
            return self.UNANCHORED
        return None

    @staticmethod
    def reply_kwargs(route, anchor):
        if not anchor:
            return {}
        if route.thread_id is None:
            return dict(reply_to_message_id=anchor)
        return dict(reply_parameters=ReplyParameters(message_id=anchor, allow_sending_without_reply=False))

    def anchor_missing(self, route, sender, anchor):
        self.dead_anchors.setdefault(route, {}).setdefault(sender, {})[anchor] = time.time()
        logger.warning('outbox reply anchor missing route=%s sender=%d anchor=%s', route, sender, anchor)

    def thread_missing(self, route):
        self.missing_seen[route] = time.time()
        self.anchorless_since.pop(route, None)

    def anchor_round(self, route):
        # No sender has an anchor. Forget them, then try the root again after
        # a backoff: Telegram reports a deleted thread itself within about a
        # minute; after LIVE_AFTER without that, anchor() allows UNANCHORED.
        self.anchorless_since.setdefault(route, time.time())
        self.dead_anchors.pop(route, None)
        n = self.anchor_rounds[route]
        self.anchor_rounds[route] += 1
        delay = min(15, 3 * 2 ** n) if n < 10 else 60
        logger.warning('outbox no reply anchor route=%s round=%d retry_in=%d', route, n + 1, delay)
        return delay

    def anchored(self, route, sender, anchor):
        self.anchor_rounds.pop(route, None)
        self._alive(route)
        if anchor:
            # Only a send with a required reply ends the all-refused state;
            # an unanchored one leaves it, so later rows need not wait again.
            self.anchorless_since.pop(route, None)
        if anchor and route.thread_id is not None:
            self.alive[route] = time.time(), sender
            if anchor == route.thread_id and route in self.root_unreachable:
                self._root_reachable(route, True)
        elif route.thread_id is not None and route in self.anchorless_since:
            # Every bot was refused for LIVE_AFTER and none was told the
            # thread is missing, and a plain post landed in the topic.
            self._root_reachable(route, False)

    def _alive(self, route):
        self.proof[route] = time.time()
        self.unsure.pop(route, None)
        self.gone_votes.pop(route, None)

    def _gone(self, route):
        now = time.time()
        votes = [at for at in self.gone_votes.get(route, []) if now - at < self.GONE_TTL]
        if not votes or now - votes[-1] >= self.GONE_GAP - 1:
            votes.append(now)
        self.gone_votes[route] = votes
        logger.warning('outbox topic looks gone route=%s votes=%d/%d', route, len(votes), self.GONE_VOTES)

    def is_lost(self, route):
        return len(self.gone_votes.get(route, ())) >= self.GONE_VOTES

    def _known_messages(self, route):
        """(message id, sending bot or None) of messages known in the topic.

        The newest ones, a few of the oldest (the newest may have been deleted
        one by one) and of the users' (any bot can see those, so they outlive
        a change of the bot pool)."""
        key, few = f'{route.chat_id}:{route.thread_id}', self.KNOWN_MESSAGES // 2
        known = {}
        for where, order, limit in (('', 'DESC', self.KNOWN_MESSAGES), ('', 'ASC', few), ("AND role='user'", 'DESC', few)):
            known.update(self.db.execute(
                f'SELECT message_id,NULL FROM message_binding WHERE route_key=? {where} '
                f'ORDER BY message_id {order} LIMIT ?', (key, limit)))
        known.update(self.db.execute(
            'SELECT sent,receipt_sender FROM telegram_outbox WHERE chat=? AND topic=? AND sent IS NOT NULL '
            'ORDER BY sent DESC LIMIT ?', (route.chat_id, route.thread_id, self.KNOWN_MESSAGES)))
        return sorted(known.items(), reverse=True)

    async def topic_life(self, route):
        """Before a plain post in a topic whose root no bot may reply to.

        'alive': a known message of the topic still exists. 'gone': every bot
        was asked and none does (a vote is recorded). 'later': a bot gave no
        answer for now. 'unknown': nothing to ask about, or a bot that may own
        the surviving messages cannot be asked. Posts nothing.
        """
        now = time.time()
        if now - self.proof.get(route, 0) < self.PROOF_TTL:
            return 'alive'
        if now - self.unsure.get(route, 0) < self.UNSURE_TTL:
            return 'unknown'
        verdict = await self._ask_known_messages(route)
        if verdict == 'alive':
            self._alive(route)
        elif verdict == 'gone':
            self._gone(route)
        elif verdict == 'unknown':
            self.unsure[route] = time.time()
        return verdict

    async def _ask_known_messages(self, route):
        known = self._known_messages(route)
        bots = {self.sender_id(b): b for b in self.senders(route.chat_id)}
        if not known or not bots:
            return 'unknown'
        waiting, barred = set(), set()  # bots without an answer for now, or for long
        for message_id, author in known:
            if author is not None and author not in bots:
                barred.add(author)
                continue
            # Only its author can address a bot's message.
            for sender in ([author] if author is not None else bots):
                if sender in waiting or sender in barred:
                    continue
                bot = bots[sender]
                try:
                    delay = self.available(sender, 0) - time.time()
                    if delay > 1:
                        (barred if delay > self.LONG_FLOOD else waiting).add(sender)
                        continue
                    if delay > 0:
                        await asyncio.sleep(delay)
                    self._slot(sender, 0, time.time() + 0.035)
                    sent = await bot.send_message(
                        chat_id=route.chat_id, message_thread_id=route.thread_id, text='.',
                        disable_notification=True, reply_markup=self.REFUSED_KEYBOARD,
                        **self.reply_kwargs(route, message_id))
                except RetryAfter as exc:
                    self.flood(sender, exc.retry_after)
                    waiting.add(sender)
                except (BadRequest, Forbidden, InvalidToken) as exc:
                    reason = str(exc).lower()
                    if 'button_data_invalid' in reason:
                        return 'alive'
                    if 'replied not found' in reason or 'reply message not found' in reason:
                        continue
                    if any(t in reason for t in ('message thread not found', 'topic_deleted')):
                        return 'gone'
                    logger.warning('outbox topic check refused route=%s sender=%d error=%s', route, sender, exc)
                    barred.add(sender)
                except Exception as exc:
                    logger.warning('outbox topic check failed route=%s sender=%d error=%s',
                                   route, sender, type(exc).__name__)
                    waiting.add(sender)
                else:
                    # Telegram accepted the button after all: remove the post.
                    logger.error('outbox topic check was delivered route=%s id=%s', route, sent.message_id)
                    key = sender, route.chat_id, sent.message_id
                    if self._save_retraction(key, route):
                        await self._retract(bot, key, 0)
                    return 'alive' if sent.message_thread_id == route.thread_id else 'unknown'
        return 'later' if waiting else 'unknown' if barred else 'gone'

    def _root_reachable(self, route, reachable):
        key = route.chat_id, route.thread_id
        try:
            if reachable:
                self.db.execute('DELETE FROM telegram_root_unreachable WHERE chat=? AND topic=?', key)
                self.root_unreachable.discard(route)
            else:
                self.db.execute('INSERT OR REPLACE INTO telegram_root_unreachable VALUES(?,?,?)', (*key, time.time()))
                self.root_unreachable.add(route)
                logger.info('outbox topic root unreachable, posting plainly route=%s', route)
        except sqlite3.Error as exc:
            logger.error('outbox root status write failed route=%s error=%s', route, type(exc).__name__)

    def retire(self, route):
        self.busy_author.pop(route, None)
        self.dead_anchors.pop(route, None)
        self.anchor_rounds.pop(route, None)
        self.alive.pop(route, None)
        if route in self.root_unreachable:
            self._root_reachable(route, True)
        self.missing_seen.pop(route, None)
        self.anchorless_since.pop(route, None)
        self.gone_votes.pop(route, None)
        self.proof.pop(route, None)
        self.unsure.pop(route, None)
        self.finish(route)
        self.db.execute("UPDATE telegram_outbox SET failed='route retired' WHERE chat=? AND topic=? "
                        'AND sent IS NULL AND failed IS NULL', (route.chat_id, route.thread_id or 0))
        self.wake.set()

    @staticmethod
    def sender_id(bot):
        # Bot numeric ids are stable across token rotation and pool reordering.
        return int(bot.token.partition(':')[0])

    def _slot(self, sender, chat, until):
        key = sender, chat
        self.slots[key] = max(until, self.slots.get(key, 0))
        self.db.execute('INSERT OR REPLACE INTO telegram_send_slot VALUES(?,?,?)',
                        (sender, chat, self.slots[key]))

    def available(self, sender, chat):
        return max(self.slots.get((sender, 0), 0), self.slots.get((sender, chat), 0))

    def reserve(self, sender, chat, now):
        until = now + max(self.interval, 3.01 if chat < 0 else 1.01)
        with self.store.transaction():
            self._slot(sender, 0, now + 0.035)
            self._slot(sender, chat, until)
        self.paced[sender, chat] = max(until, self.paced.get((sender, chat), 0))

    def book(self, sender, chat, now):
        """Claim this bot's next per-chat pacing slot for a call that cannot
        race the scheduler for it (a topic create posts a service message).

        Pacing only: a message quarantine of this bot in the chat (after a
        permission refusal) does not apply to topic lifecycle calls. Returns
        the start time; the caller still charges the bot-wide slot then."""
        start = max(now, self.paced.get((sender, chat), 0))
        until = start + max(self.interval, 3.01 if chat < 0 else 1.01)
        with self.store.transaction():
            self._slot(sender, chat, until)
        self.paced[sender, chat] = until
        self.wake.set()
        return start

    def flood(self, sender, seconds):
        if hasattr(seconds, 'total_seconds'):
            seconds = seconds.total_seconds()
        self._slot(sender, 0, time.time() + max(1.0, float(seconds)))
        self.wake.set()

    def pending(self, chat):
        return self.db.execute('SELECT 1 FROM telegram_outbox WHERE chat=? '
                               'AND sent IS NULL AND failed IS NULL LIMIT 1', (chat,)).fetchone() is not None

    def typing_slot(self, bot):
        sender = self.sender_id(bot)
        now = time.time()
        if self.available(sender, 0) > now:
            return False
        self._slot(sender, 0, now + 0.035)
        return True

    def quarantine(self, bot, chat):
        self._slot(self.sender_id(bot), chat, time.time() + 60)
        self.wake.set()

    def topic_bots(self, route, bots, now):
        if not self.off_topic:
            return bots
        self.off_topic = {k: until for k, until in self.off_topic.items() if until > now}
        return [b for b in bots if (route, self.sender_id(b)) not in self.off_topic]

    async def check_destination(self, route, bot, sent, probe=False):
        # A stale bot can return HTTP 200 in General after a topic is deleted.
        # Never acknowledge it, or use its ID as a binding for the lost topic.
        if sent.chat_id != route.chat_id:
            raise BadRequest('Telegram receipt named a different chat')
        if route.thread_id is None or sent.message_thread_id == route.thread_id:
            return
        sender = self.sender_id(bot)
        self.off_topic[route, sender] = time.time() + 60
        # A misroute is evidence the topic may be gone: earn LIVE_AFTER again
        # before any further unanchored send (review oldroot, F10), and try
        # its root again even if it was remembered as unreachable.
        self.anchorless_since.pop(route, None)
        # Nor may other bots rely on an earlier proof that it is alive
        # (review noquote: several peers could each post to General).
        self.alive.pop(route, None)
        if route in self.root_unreachable:
            self._root_reachable(route, True)
        logger.error('outbox wrong topic route=%s sender=%d id=%s actual=%s',
                     route, sender, sent.message_id, sent.message_thread_id)
        self.proof.pop(route, None)
        if probe and sent.message_thread_id is None:
            self._gone(route)
        # Retract only this just-returned message, from the sending bot in
        # the same chat. A cleanup failure is not proof of topic deletion.
        if not (sent.message_id > 0 and sent.from_user and sent.from_user.id == sender):
            raise BadRequest('Unverified author of wrong-topic Telegram receipt')
        key = sender, route.chat_id, sent.message_id
        if self._save_retraction(key, route):
            await self._retract(bot, key, 0)
        self.wake.set()
        raise WrongTopic('Telegram returned a message outside the requested topic')

    def _save_retraction(self, key, route):
        sender, chat, mid = key
        try:
            with self.store.transaction():
                self.db.execute('INSERT OR IGNORE INTO telegram_retraction(sender,chat,mid,topic) VALUES(?,?,?,?)',
                                (*key, route.thread_id))
                until = time.time() + 60
                self.db.execute('INSERT OR REPLACE INTO telegram_topic_quarantine VALUES(?,?,?,?)',
                                (sender, chat, route.thread_id, until))
        except sqlite3.Error as exc:
            logger.error('outbox retraction write failed chat=%d id=%d error=%s', chat, mid, type(exc).__name__)
            self.unsaved_retractions[key] = route, time.time() + 2
            return False
        self.off_topic[route, sender] = until
        self.unsaved_retractions.pop(key, None)
        return True

    async def _retract(self, bot, key, attempts):
        # Cleanup owns a specific ID, independently of delivering the original
        # row via a peer. A restart can repeat the delete, never the bad send.
        sender, chat, mid = key
        self.retracting.add(key)
        try:
            try:
                # Allow one normal sender slot for an immediate correction.
                # Another in-flight call can extend it with a bot-wide 429;
                # leave that wait to the scheduler, not the original send.
                delay = self.available(sender, 0) - time.time()
                if delay > 0.035:
                    return
                if delay > 0:
                    await asyncio.sleep(delay)
                if not self.typing_slot(bot):
                    return
                if not await bot.delete_message(chat_id=chat, message_id=mid):
                    raise RuntimeError('unconfirmed Telegram retraction')
            except RetryAfter as exc:
                self.flood(sender, exc.retry_after)
                due = self.available(sender, 0)
            except (BadRequest, Forbidden) as exc:
                if 'message to delete not found' not in str(exc).lower():
                    logger.error('outbox retraction rejected chat=%d id=%d error=%s', chat, mid, type(exc).__name__)
                    self.db.execute('UPDATE telegram_retraction SET failed=? WHERE sender=? AND chat=? AND mid=?',
                                    (type(exc).__name__, *key))
                    return
                due = None
            except Exception as exc:
                logger.warning('outbox retraction retry chat=%d id=%d error=%s', chat, mid, type(exc).__name__)
                due = time.time() + min(60, 2 ** min(attempts + 1, 6))
            else:
                due = None
            if due is None:
                self.db.execute('DELETE FROM telegram_retraction WHERE sender=? AND chat=? AND mid=?', key)
            else:
                self.db.execute('UPDATE telegram_retraction SET due=?,attempts=attempts+1 '
                                'WHERE sender=? AND chat=? AND mid=?', (due, *key))
        except sqlite3.Error as exc:
            # The exact ID remains durable. If the delete already succeeded,
            # its retry can safely return 'message to delete not found'.
            logger.error('outbox retraction update failed chat=%d id=%d error=%s', chat, mid, type(exc).__name__)
            await asyncio.sleep(2)
        finally:
            self.retracting.discard(key)
            self.wake.set()

    def _retry_retractions(self):
        earliest = None
        for key, (route, due) in list(self.unsaved_retractions.items()):
            if due <= time.time():
                if self._save_retraction(key, route):
                    continue
                due = self.unsaved_retractions[key][1]
            earliest = min(earliest or due, due)
        if self.retraction_worker and not self.retraction_worker.done():
            return earliest
        for sender, chat, mid, due, attempts in self.db.execute(
                'SELECT sender,chat,mid,due,attempts FROM telegram_retraction WHERE failed IS NULL ORDER BY due'):
            key = sender, chat, mid
            if key in self.retracting:
                continue
            due = max(due, self.available(sender, 0))
            if due > time.time():
                earliest = min(earliest or due, due)
                continue
            bot = next((b for b in self.senders(chat) if self.sender_id(b) == sender), None)
            if bot:
                self.retraction_worker = asyncio.create_task(self._retract(bot, key, attempts))
                break
            logger.error('outbox retraction needs absent sender=%d chat=%d id=%d', sender, chat, mid)
            due = time.time() + 60
            self.db.execute('UPDATE telegram_retraction SET due=? WHERE sender=? AND chat=? AND mid=?',
                            (due, *key))
            earliest = min(earliest or due, due)
        return earliest

    @asynccontextmanager
    async def confirmation(self, route):
        """Preserve topic order for a caller requiring a real Telegram ID.

        Drain rows up to this caller's sequence, then hold only this topic
        until the call returns. Cancellation removes its fence as well.
        """
        ready = asyncio.Event()
        queue = self.confirmations.setdefault(route, {})
        queue[ready] = self.last_sequence()
        self.wake.set()
        try:
            await ready.wait()
            yield
        finally:
            del queue[ready]
            if not queue:
                del self.confirmations[route]
            self.wake.set()

    def _dispatch(self):
        if getattr(self, "defer_until", 0) > time.time():
            return self.defer_until
        # Consider only each topic's oldest outstanding row, including when
        # that row is delayed. Never queue a sleeping task per message.
        now = time.time()
        heads = self.db.execute('''SELECT o.*, answering, coalesce(i.until > ?, 0) AS recent
            FROM telegram_outbox o JOIN (
                SELECT min(seq) AS seq, max(purpose IS 'answer') AS answering
                FROM telegram_outbox WHERE sent IS NULL AND failed IS NULL GROUP BY chat,topic
            ) USING(seq) LEFT JOIN telegram_recent_input i USING(chat,topic)
            ORDER BY answering DESC, recent DESC, urgent DESC, seq''', (now,)).fetchall()
        competing = len(heads) > 1
        # Each ready event stays set until its owner's network call returns.
        if self.confirmations:
            oldest = {self.route_type(r["chat"], r["topic"] or None): r["seq"] for r in heads}
            for route, queue in self.confirmations.items():
                ready, cutoff = next(iter(queue.items()))
                if route not in self.active and (route not in oldest or oldest[route] > cutoff):
                    ready.set()
        earliest = self._retry_retractions()
        # Reserve one of every nine admissions for the oldest eligible
        # head. A slow or sleeping head never reserves an entire forum.
        if heads and time.monotonic() >= self.next_report:
            logger.info("outbox backlog %s", self.stats())
            self.next_report = time.monotonic() + 60
        if self.foreground_streak >= 8:
            heads.sort(key=lambda r: r["seq"])
        # A stream of fresh ranks must not bury an older urgent head.
        # The independent ordinary quota below retains first refusal.
        if self.urgent_age:
            heads.sort(key=lambda r: (0, r["seq"]) if r["urgent"] and
                       self.urgent_age[r["chat"]] >= 16 else (1, 0))
        # A background admission elsewhere cannot repay this chat's debt.
        # Pull just the oldest eligible ordinary heads forward, preserving
        # priority between urgent topics and ignoring delayed rows as usual.
        if self.chat_streak:
            heads.sort(key=lambda r: (0, r["seq"]) if not r["urgent"] and
                       self.chat_streak[r["chat"]] >= 8 else (1, 0))
        # Age early enough to serve one round of waiting topics in ~30 s.
        # A single bot in a crowded group needs more slots than a pool of five.
        self.last_admission = {k: t for k, t in self.last_admission.items() if t > now - 30}
        cutoff = {}
        answering = {r['chat'] for r in heads if r['answering']}
        if competing:
            for chat, count in Counter(r['chat'] for r in heads if r['due'] <= now).items():
                capacity = self.pool_size.get(chat, 1)
                rounds = (count + capacity - 1) // capacity
                interval = max(self.interval, 3.01 if chat < 0 else 1.01)
                cutoff[chat] = now - min(20, max(.5, 29 - rounds * interval))

        def age_key(row):
            # Re-age from the last slot so one old backlog cannot monopolize service.
            since = max(row['created'], self.last_admission.get((row['chat'], row['topic']), 0))
            threshold = cutoff.get(row['chat'], 0)
            # Replies tied to one bot must get a chance at its next slot;
            # a long multipart post can otherwise keep taking that bot.
            if row['chat'] not in answering and (row['reply'] or 0) < 0 and not row['attempts']:
                threshold = max(threshold, now - 3.1)
            return (since, row['seq']) if since <= threshold else (now, 0)

        if competing:
            heads.sort(key=age_key)
        for row in heads:
            if len(self.active) >= 16:
                break
            chat = row["chat"]
            route = self.route_type(chat, row["topic"] or None)
            if route in self.active:
                continue
            queue = self.confirmations.get(route)
            if queue and row["seq"] > next(iter(queue.values())):
                continue
            if row["due"] > now:
                earliest = min(earliest or row["due"], row["due"])
                continue
            if row["confirmed"] or row["seq"] in self.receipts:
                # A local receipt repair needs no sender and spends no API slot.
                self.active[route] = asyncio.create_task(self._deliver(route, row, None, None))
                continue
            pool = self.senders(chat)
            if not pool:
                continue
            self.pool_size[chat] = len(pool)
            bots = self.topic_bots(route, pool, now)
            if not bots:
                due = min(self.off_topic[route, self.sender_id(b)] for b in pool)
                earliest = min(earliest or due, due)
                continue
            tried = row["tried"].split(",")
            candidates = [b for b in bots if str(self.sender_id(b)) not in tried]
            if candidates and route in self.dead_anchors:
                reply = self.resolve(route, row['reply'])
                candidates = [b for b in candidates if self.anchor(route, self.sender_id(b), reply) is not None]
                if not candidates and not row['tried']:
                    # Nobody can address the topic and nobody has voted: a
                    # backoff, never a deletion round.
                    due = now + self.anchor_round(route)
                    self.db.execute("UPDATE telegram_outbox SET tried='',due=? WHERE seq=?", (due, row['seq']))
                    earliest = min(earliest or due, due)
                    continue
            # Otherwise a sender with no anchor abstains: the others' 'thread
            # not found' votes and the 3 s + 10 s rechecks decide, as with
            # one bot. It must not veto a deleted topic's retirement for ever.
            if not candidates:
                if len(bots) != len(pool):
                    # A bot which posted outside the topic didn't report it
                    # missing. Recheck the others without retiring the route.
                    due = now + 3
                    self.db.execute("UPDATE telegram_outbox SET tried='',missing=0,due=? WHERE seq=?",
                                    (due, row['seq']))
                    earliest = min(earliest or due, due)
                else:
                    self._missing_round(route, row)
                continue
            # A sibling bot may not see the original message. A higher-ranked
            # topic spending the author's next slot is ordinary pacing, not
            # an outage. Bound only a wait for *all* its calls to be occupied.
            origin = self._reply_author(row) if len(candidates) > 1 else None
            if origin and self.available(origin, chat) <= now + 3.1:
                author = [b for b in candidates if self.sender_id(b) == origin]
                if author and (origin in self.dispatching or self.inflight[origin] >= 4):
                    until = self.busy_author.setdefault(route, now + 3.1)
                    if until > now:
                        earliest = min(earliest or until, until)
                        continue
                elif author:
                    self.busy_author.pop(route, None)
                    candidates = author
            candidates = [b for b in candidates if self.sender_id(b) not in self.dispatching
                          and self.inflight[self.sender_id(b)] < 4]
            if not candidates:
                continue
            bot = min(candidates, key=lambda b: self.available(self.sender_id(b), chat))
            sender = self.sender_id(bot)
            due = self.available(sender, chat)
            if due > now + 3.1 and row["tried"]:
                # Also recover from a crash between the quarantine and retry
                # writes, or a peer already quarantined on another topic.
                self.db.execute("UPDATE telegram_outbox SET tried='',due=? WHERE seq=?", (now+3, row["seq"]))
                due = now + 3
            if due > now:
                earliest = min(earliest or due, due)
                continue
            # Two free senders otherwise race on different topics and a
            # stale answer can land first even with the correct admission
            # order. Let the higher-ranked call finish, for at most 350 ms.
            # A delayed/retrying row has no hold, and aging still wins.
            if (self.priority_calls and age_key(row) == (now, 0) and not row['answering'] and self.foreground_streak < 8
                    and self.chat_streak[chat] < 8 and self.urgent_age[chat] < 16):
                lead = max((until for other, (rank, until) in self.priority_calls.items()
                            if other.chat_id == chat and rank > (row["urgent"] or 0)), default=0)
                if lead > now:
                    earliest = min(earliest or lead, lead)
                    continue
            if row["urgent"] and len(bots) > 1:
                self.priority_calls[route] = row["urgent"], now + 0.35
            self.busy_author.pop(route, None)
            self.dispatching.add(sender)
            self.active[route] = asyncio.create_task(
                self._deliver(route, row, bot, sender, has_peer=len(bots) > 1))
            # The task wakes us immediately on reservation, before network
            # I/O. Re-rank then, even when two senders are ready together.
            break
        return earliest

    async def _run(self):
        while True:
            self.wake.clear()
            try:
                due = self._dispatch()
                if due is None:
                    await self.wake.wait()
                else:
                    await asyncio.wait_for(self.wake.wait(), timeout=max(0.001, due - time.time()))
            except TimeoutError:
                pass
            except Exception as exc:
                logger.error('outbox scheduler error=%s', type(exc).__name__)
                await asyncio.sleep(1)

    def _missing_round(self, route, row):
        # ops-641.3: exhaust senders, then re-check after 3s and 10s before
        # treating an apparently missing topic as permanently gone.
        check = row['missing']
        # Each recheck round asks every sender afresh: one abstains only if
        # it is refused again, so a single bot's false 'thread not found'
        # cannot retire a live topic (review c3e8a2c, B3).
        self.dead_anchors.pop(route, None)
        if check < 2:
            self.db.execute("UPDATE telegram_outbox SET tried='', missing=missing+1, due=? WHERE seq=?",
                            (time.time() + (3, 10)[check], row['seq']))
        else:
            self.active[route] = asyncio.create_task(self._lost(route))
        self.wake.set()

    async def _lost(self, route):
        try:
            await self.topic_lost(route)
            self.retire(route)
        except Exception as exc:
            logger.error('outbox topic loss failed route=%s error=%s', route, type(exc).__name__)
            await asyncio.sleep(10)
        finally:
            self.active.pop(route, None)
            self.wake.set()

    def _retry(self, row, error, delay):
        try:
            # A missing vote is only valid for an uninterrupted round. An
            # unavailable peer is neither confirmation nor a permanent veto.
            if row["tried"]:
                delay = max(delay, 3.0)
            self.db.execute("UPDATE telegram_outbox SET tried='',attempts=attempts+1,due=? WHERE seq=?",
                            (time.time() + delay, row['seq']))
        except sqlite3.Error as exc:
            self.defer_until = time.time() + 2
            logger.error('outbox retry write failed seq=%d error=%s', row['seq'], type(exc).__name__)
            return
        logger.warning('outbox retry seq=%d attempt=%d delay=%.2f error=%s',
                       row['seq'], row['attempts'] + 1, delay, type(error).__name__)

    async def _deliver(self, route, row, bot, sender, *, has_peer=False):
        seq = row['seq']
        charged = False
        anchor = None
        probe = lost = False
        try:
            reply = self.resolve(route, row['reply'])
            message_id, author = self.receipts.get(seq, (row['confirmed'], row['receipt_sender']))
            if message_id is None:
                # A competing confirmation or typing call can win after task
                # creation. Recheck and charge immediately before actual I/O.
                now = time.time()
                if self.available(sender, route.chat_id) > now:
                    return
                anchor = self.anchor(route, sender, reply)
                if anchor is None and route.thread_id is not None:
                    return
                if anchor == self.UNANCHORED and route.thread_id is not None:
                    # The check may take seconds: release this bot and let the
                    # scheduler go on. The route itself stays active.
                    self.dispatching.discard(sender)
                    self.wake.set()
                    life = await self.topic_life(route)
                    if self.db.execute('SELECT failed FROM telegram_outbox WHERE seq=?', (seq,)).fetchone()[0]:
                        return  # retired meanwhile
                    if life in ('gone', 'later'):
                        lost = self.is_lost(route)
                        self.db.execute('UPDATE telegram_outbox SET due=? WHERE seq=?',
                                        (time.time() + self.GONE_GAP, seq))
                        return
                    # Nothing to ask about: this post may land in General, so
                    # it makes no sound, and landing there counts as a vote.
                    probe = life == 'unknown'
                    now = time.time()
                    if self.available(sender, route.chat_id) > now:
                        return
                chat = route.chat_id
                streak = min(8, self.chat_streak[chat]+1) if row["urgent"] else 0
                global_streak = (self.foreground_streak + 1
                                 if row["urgent"] and self.foreground_streak < 8 else 0)
                age = self.urgent_age[chat]
                if row["urgent"]:
                    age = (age + 1) % 17
                with self.store.transaction():
                    self.reserve(sender, chat, now)
                    # Even a crash with an unknown remote outcome must not turn
                    # an attempted delivery back into disposable progress.
                    if row['purpose'] == 'progress':
                        self.db.execute('UPDATE telegram_outbox SET purpose=NULL WHERE seq=?', (seq,))
                    if row["urgent"]:
                        if age:
                            self.db.execute("INSERT OR REPLACE INTO telegram_urgent_age VALUES(?,?)", (chat, age))
                        else:
                            self.db.execute("DELETE FROM telegram_urgent_age WHERE chat=?", (chat,))
                    if global_streak != self.foreground_streak:
                        self.db.execute("INSERT OR REPLACE INTO telegram_fairness VALUES(0,?)", (global_streak,))
                    if streak != self.chat_streak[chat]:
                        if streak:
                            self.db.execute("INSERT OR REPLACE INTO telegram_fairness VALUES(?,?)", (chat, streak))
                        else:
                            self.db.execute("DELETE FROM telegram_fairness WHERE chat=?", (chat,))
                if age:
                    self.urgent_age[chat] = age
                else:
                    self.urgent_age.pop(chat, None)
                self.last_admission[chat, row['topic']] = now
                self.foreground_streak = global_streak
                if streak:
                    self.chat_streak[chat] = streak
                else:
                    self.chat_streak.pop(chat, None)
                # A slow response holds the route, not every other chat on
                # this bot. Bound outstanding calls independently of pacing.
                self.inflight[sender] += 1
                charged = True
                self.dispatching.discard(sender)
                self.wake.set()
                sent = await bot.send_message(chat_id=route.chat_id, message_thread_id=route.thread_id,
                                              text=row['body'], parse_mode=row['mode'],
                                              disable_web_page_preview=True,
                                              disable_notification=bool(row['silent']) or probe,
                                              **self.reply_kwargs(route, anchor))
                message_id = sent.message_id
                if not isinstance(message_id, int) or message_id <= 0:
                    raise ValueError('unconfirmed Telegram message')
                await self.check_destination(route, bot, sent, probe=probe)
                self.anchored(route, sender, anchor)
                author = sender
                self.receipts[seq] = message_id, author
            if row['confirmed'] is None:
                # A crash before this durable write still has an unknown outcome.
                self.db.execute('UPDATE telegram_outbox SET confirmed=?,receipt_sender=? WHERE seq=?',
                                (message_id, author, seq))
            self.receipts.pop(seq, None)
            # A binding may have arrived while the request was in flight. The
            # binding and receipt commit together, before the next topic row.
            with self.store.transaction():
                current = self.db.execute('SELECT * FROM telegram_outbox WHERE seq=?', (seq,)).fetchone()
                emit = None
                if current['failed'] is None:
                    emit = self.acknowledge(route, current, message_id, reply)
                self.db.execute('UPDATE telegram_outbox SET sent=?,body=NULL,session=NULL,uuid=NULL,role=NULL '
                                'WHERE seq=?', (message_id, seq))
            if emit:
                emit()
            logger.info('outbox delivered seq=%d route=%s wait=%.3f attempts=%d',
                        seq, route, time.time() - row['created'], row['attempts'] + 1)
        except RetryAfter as exc:
            delay = exc.retry_after
            seconds = max(1.0, float(delay.total_seconds() if hasattr(delay, 'total_seconds') else delay))
            self.flood(sender, seconds)
            # The flood belongs to this bot, not every sender for the row.
            self._retry(row, exc, 0)
        except WrongTopic:
            # Keep the same head, but this sender cannot serve it right now,
            # unless the topic has now been found gone often enough.
            lost = self.is_lost(route)
            return
        except (BadRequest, Forbidden) as exc:
            reason = str(exc).lower()
            replied = 'message to be replied not found' in reason or 'reply message not found' in reason
            if replied and anchor and anchor != reply:
                # The topic root or an own receipt is gone. Try another anchor
                # or sender; this is not evidence that the topic is.
                self.anchor_missing(route, sender, anchor)
            elif row['reply'] and replied:
                # A non-author's rejection does not invalidate the anchor if
                # its author became available while the request was in flight.
                origin = self._reply_author(row)
                now = time.time()
                if (origin and origin != sender and self.inflight[origin] < 4
                        and self.available(origin, route.chat_id) <= now + 3.1
                        and str(origin) not in row['tried'].split(',')
                        and any(self.sender_id(b) == origin for b in self.topic_bots(
                            route, self.senders(route.chat_id), now))):
                    return
                self.db.execute('UPDATE telegram_outbox SET reply=NULL WHERE seq=?', (seq,))
            elif row['mode'] and ("can't parse entities" in reason or 'too long' in reason):
                plain = html.unescape(re.sub(r'<[^>]+>', '', row['body']))
                self.db.execute('UPDATE telegram_outbox SET mode=NULL,body=? WHERE seq=?', (plain, seq))
            elif isinstance(exc, Forbidden) or any(t in reason for t in ('not enough rights', 'chat not found', 'bot is not a member')):
                # This bot may still serve other chats. Expire the quarantine
                # so a restored permission is picked up even without restart.
                self.quarantine(bot, route.chat_id)
                self._retry(row, exc, 0)
            elif any(t in reason for t in ('message thread not found', 'topic_deleted', 'topic_closed')):
                # Persist the first dissent and its deadline together: a
                # process cut must not release the text to a stale peer.
                self.thread_missing(route)
                defer = has_peer and not row['tried'] and not row['missing']
                due = time.time() + self.MISSING_PEER_GRACE if defer else 0
                self.db.execute("UPDATE telegram_outbox SET tried=tried||?||',',due=? WHERE seq=?",
                                (str(sender), due, seq))
            else:
                self.db.execute('UPDATE telegram_outbox SET failed=? WHERE seq=?', (type(exc).__name__, seq))
                logger.error('outbox rejected seq=%d route=%s error=%s', seq, route, type(exc).__name__)
        except Exception as exc:
            delay = min(60, 2 ** min(row['attempts'] + 1, 6))
            if sender is not None and seq not in self.receipts:
                self.flood(sender, delay)
            self._retry(row, exc, delay)
        finally:
            self.priority_calls.pop(route, None)
            if charged:
                self.inflight[sender] -= 1
            else:
                self.dispatching.discard(sender)
            self.active.pop(route, None)
            if lost:
                logger.warning('outbox topic lost: its earlier messages are gone route=%s', route)
                self.active[route] = asyncio.create_task(self._lost(route))
            self.wake.set()
