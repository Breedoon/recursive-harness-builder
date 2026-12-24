"""vault-lvgsp: a deleted topic whose sends Telegram answers in General is recognised and retired.

Reproduces 24 Dec 2026, topic -1003780712622/1086005: every bot was refused the topic root
('message to be replied not found'), no bot was ever told 'thread not found', so after LIVE_AFTER
the outbox posted plainly and Telegram put each post in General (retracted, then tried again,
20-30 times an hour for hours). Now such a post is a silent probe, and two bots' probes landing
in General retire the topic through the obs-123 path.
"""
import asyncio
import time
from collections import namedtuple
from types import SimpleNamespace

import pytest

from obs_agent.telegram_outbox import Outbox
from obs_agent.telegram_state_store import TelegramStateStore

Route = namedtuple('Route', 'chat_id thread_id')
CHAT, TOPIC = -1003780712622, 1086005


class FakeBot:
    def __init__(self, sender, land_in=None):
        self.token = f'{sender}:x'
        self.id = sender
        self.land_in = land_in  # thread Telegram reports for a plain post
        self.sent = []
        self.deleted = []
        self.next_id = sender * 1000

    async def send_message(self, **kw):
        self.sent.append(kw)
        self.next_id += 1
        thread = kw['message_thread_id'] if 'reply_parameters' in kw else self.land_in
        return SimpleNamespace(message_id=self.next_id, chat_id=kw['chat_id'], message_thread_id=thread,
                               from_user=SimpleNamespace(id=self.id))

    async def delete_message(self, chat_id, message_id):
        self.deleted.append(message_id)
        return True


def make(tmp_path, bots):
    store = TelegramStateStore(tmp_path / 'state.sqlite3')
    store.initialize()
    lost = []

    async def topic_lost(route):
        lost.append(route)

    ob = Outbox(store, Route, lambda *a: None, topic_lost, lambda chat: bots, 0.0)
    return ob, lost


def all_refused(ob, route, bots, since_ago=200.0):
    """Every bot refused the root and LIVE_AFTER has passed with no 'thread not found'."""
    now = time.time()
    ob.dead_anchors[route] = {ob.sender_id(b): {route.thread_id: now - 5} for b in bots}
    ob.anchorless_since[route] = now - since_ago


def head(ob, route):
    return ob.db.execute('SELECT * FROM telegram_outbox WHERE chat=? AND topic=? AND sent IS NULL '
                         'AND failed IS NULL ORDER BY seq LIMIT 1', (route.chat_id, route.thread_id)).fetchone()


async def drain(ob):
    for task in list(ob.active.values()):
        await task
    await asyncio.sleep(0)


@pytest.mark.asyncio
async def test_two_probes_in_general_retire_the_topic_silently(tmp_path):
    a, b = FakeBot(111, land_in=None), FakeBot(222, land_in=None)
    ob, lost = make(tmp_path, [a, b])
    route = Route(CHAT, TOPIC)
    for i in range(3):
        ob.put(route, f'update {i}', None, False, None)

    all_refused(ob, route, [a, b])
    await ob._deliver(route, head(ob, route), a, 111)
    assert a.sent and a.sent[0]['disable_notification'] is True  # the probe never lights a phone
    assert 'reply_parameters' not in a.sent[0]
    assert set(ob.probe_votes[route]) == {111}
    assert lost == [] and head(ob, route) is not None  # one bot is not enough
    assert route not in ob.active

    all_refused(ob, route, [a, b])  # the misroute reset the wait; it is earned again
    await ob._deliver(route, head(ob, route), b, 222)
    assert b.sent[0]['disable_notification'] is True
    await drain(ob)
    assert lost == [route]  # launchers told and route dropped via _handle_confirmed_topic_loss
    assert head(ob, route) is None
    failed = {r[0] for r in ob.db.execute('SELECT failed FROM telegram_outbox WHERE topic=?', (TOPIC,))}
    assert failed == {'route retired'}
    await asyncio.sleep(0.05)
    assert a.deleted and b.deleted  # both General copies retracted


@pytest.mark.asyncio
async def test_live_topic_with_unreachable_root_is_not_lost(tmp_path):
    # Proc work, 22 Dec: no bot may reply to the root, but a plain post lands in the topic.
    a, b = FakeBot(111, land_in=TOPIC), FakeBot(222, land_in=TOPIC)
    ob, lost = make(tmp_path, [a, b])
    route = Route(CHAT, TOPIC)
    ob.put(route, 'hello', None, False, None)
    all_refused(ob, route, [a, b])
    await ob._deliver(route, head(ob, route), a, 111)
    await drain(ob)
    assert lost == [] and route in ob.root_unreachable and not ob.probe_votes.get(route)
    ob.put(route, 'second', None, False, None)
    await ob._deliver(route, head(ob, route), b, 222)
    assert b.sent[0]['disable_notification'] is False  # once proven, later posts are ordinary
    assert lost == []


@pytest.mark.asyncio
async def test_one_bot_and_old_votes_do_not_retire(tmp_path):
    a, b = FakeBot(111, land_in=None), FakeBot(222, land_in=None)
    ob, lost = make(tmp_path, [a, b])
    route = Route(CHAT, TOPIC)
    ob.put(route, 'x', None, False, None)
    for _ in range(2):  # the same bot twice is still one vote
        all_refused(ob, route, [a, b])
        ob.off_topic.clear()
        await ob._deliver(route, head(ob, route), a, 111)
    await drain(ob)
    assert lost == [] and set(ob.probe_votes[route]) == {111}
    ob.probe_votes[route][111] = time.time() - ob.PROBE_VOTE_TTL - 1  # an expired vote does not count
    all_refused(ob, route, [a, b])
    await ob._deliver(route, head(ob, route), b, 222)
    await drain(ob)
    assert lost == []


@pytest.mark.asyncio
async def test_unanchored_after_fresh_proof_is_not_a_probe(tmp_path):
    # Another bot just proved the topic alive with a required reply: an ordinary send, not silent.
    a, b = FakeBot(111, land_in=TOPIC), FakeBot(222, land_in=TOPIC)
    ob, lost = make(tmp_path, [a, b])
    route = Route(CHAT, TOPIC)
    ob.put(route, 'x', None, False, None)
    now = time.time()
    ob.dead_anchors[route] = {222: {TOPIC: now - 5}}
    ob.alive[route] = now - 1, 111
    await ob._deliver(route, head(ob, route), b, 222)
    assert b.sent[0]['disable_notification'] is False
    assert lost == [] and not ob.probe_votes.get(route)
