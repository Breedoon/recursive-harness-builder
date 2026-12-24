"""vault-lvgsp: a deleted topic that Telegram keeps as an empty shell is recognised without posting.

Topic -1003780712622/1086005 on 24 Dec 2026: every bot was refused the topic root ('message to be
replied not found'), no bot was told 'thread not found', and each plain post appeared in General
(retracted, then tried again, 20-30 times an hour). reopenForumTopic, editForumTopic and
GetForumTopicsByID all said the topic was open. Live topics whose root no bot may reply to answered
the same in every way but one: their earlier messages still existed, those of 1086005 did not.
The fake Telegram below behaves as measured that day.
"""
import asyncio
from collections import namedtuple
from types import SimpleNamespace

import pytest
from telegram.error import BadRequest, InvalidToken, NetworkError, RetryAfter

import obs_agent.telegram as tg
import obs_agent.telegram_outbox as mod
from obs_agent.telegram import TelegramBot, _TopicDeletedError
from obs_agent.telegram_outbox import Outbox
from obs_agent.telegram_state_store import TelegramStateStore

Route = namedtuple('Route', 'chat_id thread_id')
CHAT, TOPIC = -1003780712622, 1086005
ROUTE = Route(CHAT, TOPIC)


class Clock:
    def __init__(self):
        self.t = 1_000_000.0

    def time(self):
        return self.t

    monotonic = time


class World:
    """One topic, its surviving messages (id -> author) and the bots."""

    def __init__(self, bots=5, plain_lands=None, messages=(), root_ok=False):
        self.plain_lands, self.messages, self.root_ok = plain_lands, dict(messages), root_ok
        self.next_id = 2_000_000
        self.posts = []  # (time, sender, thread, silent)
        self.checks = 0
        self.fail = None  # every check
        self.bad = {}  # sender -> error of its checks
        self.clock = Clock()
        self.bots = [Bot(self, 100 + i) for i in range(bots)]

    def general(self):
        return [p for p in self.posts if p[2] is None]


class Bot:
    def __init__(self, world, sender):
        self.world, self.id, self.token = world, sender, f'{sender}:x'

    async def send_message(self, **kw):
        w = self.world
        refused = kw.get('reply_markup') is not None
        w.checks += refused
        if refused and w.fail:
            raise w.fail
        if refused and self.id in w.bad:
            raise w.bad[self.id]
        reply = kw.get('reply_parameters')
        if reply and not (reply.message_id == TOPIC and w.root_ok) and w.messages.get(reply.message_id) != self.id:
            raise BadRequest('Message to be replied not found')  # also for another bot's message
        if refused:
            raise BadRequest('Button_data_invalid')
        w.next_id += 1
        thread = TOPIC if reply else w.plain_lands
        w.posts.append((w.clock.t, self.id, thread, kw['disable_notification']))
        if thread == TOPIC:
            w.messages[w.next_id] = self.id
        return SimpleNamespace(message_id=w.next_id, chat_id=kw['chat_id'], message_thread_id=thread,
                               from_user=SimpleNamespace(id=self.id))

    async def delete_message(self, chat_id, message_id):
        return True


def make(tmp_path, monkeypatch, world, bindings=()):
    monkeypatch.setattr(mod, 'time', world.clock)
    monkeypatch.setattr(tg, 'time', world.clock)
    store = TelegramStateStore(tmp_path / 'state.sqlite3')
    store.initialize()
    for mid in bindings:
        store._require_conn().execute(
            'INSERT INTO message_binding VALUES(?,?,?,?,?,?,?,?,?)',
            (CHAT, mid, 's', str(mid), 'assistant', f'{CHAT}:{TOPIC}', CHAT, TOPIC, 0))
    lost = []

    async def topic_lost(route):
        lost.append(route)

    return Outbox(store, Route, lambda *a: None, topic_lost, lambda chat: list(world.bots), 3.0), lost


async def run(ob, world, seconds, until=lambda: False):
    end = world.clock.t + seconds
    while world.clock.t < end and not until():
        due = ob._dispatch()
        tasks = list(ob.active.values()) + ([ob.retraction_worker] if ob.retraction_worker else [])
        if tasks:
            await asyncio.gather(*tasks)
            world.clock.t += 0.2
        else:
            world.clock.t += max(0.05, min((due or world.clock.t + 1) - world.clock.t, 30))


def pending(ob):
    return ob.db.execute('SELECT count(*) FROM telegram_outbox WHERE sent IS NULL AND failed IS NULL').fetchone()[0]


@pytest.mark.asyncio
@pytest.mark.parametrize('bots', [1, 2, 5])
async def test_shell_of_a_deleted_topic_is_retired_without_a_single_post(tmp_path, monkeypatch, bots):
    world = World(bots)
    ob, lost = make(tmp_path, monkeypatch, world, bindings=range(1000, 1010))
    start = world.clock.t
    for i in range(5):
        ob.put(ROUTE, f'm{i}', None, False, None)
    await run(ob, world, 3600, lambda: lost)
    await run(ob, world, 5)
    assert lost == [ROUTE] and pending(ob) == 0
    assert world.posts == []  # nothing ever appeared in General
    assert world.clock.t - start < 240


@pytest.mark.asyncio
async def test_live_topic_with_unreachable_root_is_delivered_with_sound(tmp_path, monkeypatch):
    # Allegro owner and Proc work topics: root refused, own earlier messages still there.
    world = World(5, plain_lands=TOPIC, messages={1009: 103})
    ob, lost = make(tmp_path, monkeypatch, world, bindings=range(1000, 1010))
    for i in range(3):
        ob.put(ROUTE, f'm{i}', None, False, None)
    await run(ob, world, 3600, lambda: not pending(ob))
    assert not lost and len(world.posts) == 3 and not any(silent for *_, silent in world.posts)
    assert ROUTE in ob.root_unreachable
    checks = world.checks
    ob.put(ROUTE, 'soon after', None, False, None)
    await run(ob, world, 60, lambda: not pending(ob))
    assert world.checks == checks and len(world.posts) == 4  # recent proof: no further check


@pytest.mark.asyncio
async def test_remembered_topic_deleted_while_quiet_posts_nothing(tmp_path, monkeypatch):
    world = World(5, plain_lands=TOPIC, messages={1009: 103})
    ob, lost = make(tmp_path, monkeypatch, world, bindings=range(1000, 1010))
    ob.put(ROUTE, 'x', None, False, None)
    await run(ob, world, 3600, lambda: not pending(ob))
    world.messages.clear()
    world.plain_lands = None
    world.clock.t += 7200
    ob.put(ROUTE, 'after the deletion', None, False, None)
    await run(ob, world, 600, lambda: lost)
    assert lost == [ROUTE] and world.general() == []


@pytest.mark.asyncio
@pytest.mark.parametrize('bots', [1, 5])
async def test_nothing_known_in_the_topic_costs_two_silent_posts_at_most(tmp_path, monkeypatch, bots):
    world = World(bots)
    ob, lost = make(tmp_path, monkeypatch, world)
    ob.put(ROUTE, 'x', None, False, None)
    await run(ob, world, 3600, lambda: lost)
    assert lost == [ROUTE]
    assert len(world.posts) == 2 and all(silent for *_, silent in world.posts)


@pytest.mark.asyncio
@pytest.mark.parametrize('fail', [NetworkError('down'), RetryAfter(20)])
async def test_an_unanswered_check_neither_posts_nor_votes(tmp_path, monkeypatch, fail):
    world = World(2)
    ob, lost = make(tmp_path, monkeypatch, world, bindings=[1000])
    world.fail = fail
    ob.put(ROUTE, 'x', None, False, None)
    await run(ob, world, 1800)
    assert not lost and world.posts == [] and ROUTE not in ob.gone_votes and pending(ob) == 1
    world.fail = None
    await run(ob, world, 600, lambda: lost)
    assert lost == [ROUTE] and world.posts == []


@pytest.mark.asyncio
async def test_votes_need_time_between_them_and_expire(tmp_path, monkeypatch):
    world = World(2)
    ob, _ = make(tmp_path, monkeypatch, world, bindings=[1000])
    assert await ob.topic_life(ROUTE) == 'gone' and not ob.is_lost(ROUTE)
    world.clock.t += 2
    assert await ob.topic_life(ROUTE) == 'gone' and not ob.is_lost(ROUTE)
    world.clock.t += ob.GONE_TTL + 1
    assert await ob.topic_life(ROUTE) == 'gone' and not ob.is_lost(ROUTE)
    world.clock.t += ob.GONE_GAP
    assert await ob.topic_life(ROUTE) == 'gone' and ob.is_lost(ROUTE)
    world.messages[1000] = 101
    assert await ob.topic_life(ROUTE) == 'alive' and not ob.is_lost(ROUTE)


@pytest.mark.asyncio
@pytest.mark.parametrize('bad', [InvalidToken('bad'), NetworkError('down'), 'flood'])
async def test_one_bad_bot_does_not_stall_a_live_topic(tmp_path, monkeypatch, bad):
    # Review of 4add11d, A.
    world = World(5, plain_lands=TOPIC, messages={1008: 103})
    ob, lost = make(tmp_path, monkeypatch, world, bindings=range(1000, 1010))
    if bad == 'flood':
        ob.root_unreachable.add(ROUTE)  # remembered, as the affected live topics are
        ob.flood(100, 3000)
    else:
        world.bad[100] = bad
    ob.put(ROUTE, 'x', None, False, None)
    await run(ob, world, 600, lambda: not pending(ob))
    assert not lost and [p[2:] for p in world.posts] == [(TOPIC, False)]


@pytest.mark.asyncio
@pytest.mark.parametrize('bad,life', [(InvalidToken('bad'), 'unknown'), (NetworkError('down'), 'later')])
async def test_a_bot_without_an_answer_prevents_a_vote(tmp_path, monkeypatch, bad, life):
    world = World(5)
    world.bad[104] = bad
    ob, _ = make(tmp_path, monkeypatch, world, bindings=[1000])
    assert await ob.topic_life(ROUTE) == life and ROUTE not in ob.gone_votes


@pytest.mark.asyncio
async def test_surviving_older_messages_or_a_departed_author_prevent_a_vote(tmp_path, monkeypatch):
    # Review of 4add11d, C.
    world = World(5, messages={1000: 102})
    ob, _ = make(tmp_path, monkeypatch, world, bindings=range(1000, 1050))
    assert await ob.topic_life(ROUTE) == 'alive'
    (tmp_path / 'b').mkdir()
    ob, _ = make(tmp_path / 'b', monkeypatch, World(5))
    ob.db.execute('INSERT INTO telegram_outbox(chat,topic,created,sent,receipt_sender) VALUES(?,?,0,1000,999)',
                  (CHAT, TOPIC))
    assert await ob.topic_life(ROUTE) == 'unknown' and ROUTE not in ob.gone_votes


@pytest.mark.asyncio
async def test_a_slow_check_holds_neither_other_topics_nor_a_retired_row(tmp_path, monkeypatch):
    # Review of 4add11d, B and the retired row.
    world = World(1, plain_lands=TOPIC)
    ob, _ = make(tmp_path, monkeypatch, world, bindings=[1000])
    answer = asyncio.Event()

    async def slow(route):
        await answer.wait()
        return 'alive'

    ob.topic_life = slow
    now = world.clock.t
    ob.dead_anchors[ROUTE] = {100: {TOPIC: now - 5}}
    ob.anchorless_since[ROUTE] = now - 200
    ob.put(ROUTE, 'x', None, False, None)
    ob._dispatch()
    ob.wake.clear()
    checking = ob.active[ROUTE]
    await asyncio.sleep(0)
    assert ob.wake.is_set() and not ob.dispatching
    other = Route(CHAT, None)
    ob.put(other, 'elsewhere', None, False, None)
    ob._dispatch()
    await ob.active[other]
    assert len(world.posts) == 1
    ob.retire(ROUTE)
    world.clock.t += 60
    answer.set()
    await checking
    assert len(world.posts) == 1


def confirmed(ob, world, monkeypatch, lost):
    """The real confirmed-send path of TelegramBot on the virtual clock."""
    real_sleep = asyncio.sleep

    async def sleep(seconds, *a, **k):
        world.clock.t += max(seconds, 0.01)
        assert world.clock.t < 1_000_000 + 3600, 'still looping after an hour'
        await real_sleep(0)

    monkeypatch.setattr(asyncio, 'sleep', sleep)

    async def slot(*a, **k):
        pass

    async def loss(route):
        lost.append(route)

    me = SimpleNamespace(_outbox=ob, _sender_candidates=lambda **k: list(world.bots), _wait_for_chat_send_slot=slot,
                         _note_chat_send_success=lambda *a: None, _handle_confirmed_topic_loss=loss)
    me._send_confirmed = lambda op, **k: TelegramBot._send_confirmed(me, op, **k)
    monkeypatch.setattr(tg._event_tap, 'emit_route', lambda *a, **k: None)
    return lambda **k: TelegramBot._enqueue_send(
        me, route=ROUTE, text='notice', disable_notification=False, parse_mode=None, reply_to_message_id=None,
        fallback_bot=None, priority=0, **k)


@pytest.mark.asyncio
@pytest.mark.parametrize('known,posts', [(range(1000, 1010), 0), ((), 2)])
async def test_confirmed_send_ends_and_retires_the_topic(tmp_path, monkeypatch, known, posts):
    # Review of 13eab4d, F1: this path posted 29 times an hour with sound and never ended.
    world = World(5)
    ob, lost = make(tmp_path, monkeypatch, world, bindings=known)
    send = confirmed(ob, world, monkeypatch, lost)
    task = asyncio.ensure_future(send())
    for _ in range(3):
        await asyncio.sleep(0)
        ob._dispatch()
    ob.put(ROUTE, 'behind it', None, False, None)
    assert await task is None
    assert lost == [ROUTE] and pending(ob) == 0
    assert len(world.posts) == posts and all(silent for *_, silent in world.posts)


@pytest.mark.asyncio
async def test_confirmed_send_reaches_a_live_topic_with_unreachable_root(tmp_path, monkeypatch):
    world = World(5, plain_lands=TOPIC, messages={1009: 103})
    ob, lost = make(tmp_path, monkeypatch, world, bindings=range(1000, 1010))
    send = confirmed(ob, world, monkeypatch, lost)
    task = asyncio.ensure_future(send())
    for _ in range(3):
        await asyncio.sleep(0)
        ob._dispatch()
    assert (await task).message_thread_id == TOPIC
    assert not lost and [p[3] for p in world.posts] == [False]


@pytest.mark.asyncio
async def test_single_attempt_send_reports_the_deleted_topic(tmp_path, monkeypatch):
    world = World(2)
    ob, lost = make(tmp_path, monkeypatch, world, bindings=[1000])
    confirmed(ob, world, monkeypatch, lost)
    now = world.clock.t
    ob.dead_anchors[ROUTE] = {b.id: {TOPIC: now - 5} for b in world.bots}
    ob.anchorless_since[ROUTE] = now - 200
    me = SimpleNamespace(_outbox=ob, _sender_candidates=lambda **k: list(world.bots))
    with pytest.raises(_TopicDeletedError):
        await TelegramBot._send_confirmed(me, tg._TransportSendOp(ROUTE, 'x', False, None, None, None, 1))
    assert world.posts == []
