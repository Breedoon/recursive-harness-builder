"""Paired trials on real, private databases made by CORE_BIN. No Telegram or provider."""
import json
import os
import random
import shutil
import sqlite3
import subprocess
from unittest.mock import Mock

import pytest
from obs_agent import core_runner
from obs_agent.core_door import Door, DoorClosed, Message, Refused

CORE = os.environ.get('CORE_BIN')
pytestmark = pytest.mark.skipif(not CORE, reason='needs CORE_BIN')


def contents(home):
    with sqlite3.connect(home / 'door.db') as db:
        return (db.execute('SELECT id,wake,go_on,held FROM agent ORDER BY id').fetchall(),
                db.execute('SELECT agent,id,state,read,how,why,cut,stop IS NOT NULL,ended IS NOT NULL '
                           'FROM message ORDER BY n').fetchall())


def test_cli_and_obs_stop_the_same_work(tmp_path):
    rng = random.Random(26122026)
    agents = 'abcd'
    for turn in range(int(os.environ.get('PAIR_COUNT', '64'))):
        left, right = (tmp_path / f'{turn}-{side}' for side in ('cli', 'obs'))
        Door(left).make(CORE)
        with sqlite3.connect(left / 'door.db') as db:
            for i, a in enumerate(agents):
                db.execute("INSERT INTO agent(id,path,by,parent,wake,go_on,held) VALUES(?,?,'obs',?,'soon','{}',?)",
                           (a, f'{a}.jsonl', agents[i-1] if i else None, rng.choice([None, 'held'])))
                for j in range(6):
                    state = rng.choice(['open', 'over', 'waiting'])
                    origin = rng.choice([None, 'send', 'loan']) if i else None
                    sender = rng.choice([{'person':'p'}, {'hook':'h'}, {'agent':'x'}])
                    db.execute('INSERT INTO message(id,agent,sender,goes,came,state,read,of_agent,of_turn,borrowed) '
                               "VALUES(?,?,?,?,'now',?,?,?,?,?)", (str(j), a, json.dumps(sender),
                               'work' if j == 0 and state == 'open' else 'next call', state, state != 'waiting',
                               agents[i-1] if origin else None, str(j) if origin else None, origin == 'loan'))
        right.mkdir()
        shutil.copyfile(left / 'door.db', right / 'door.db')
        tree = turn % 2
        subprocess.run([CORE, 'stop', left / 'a.jsonl', '--person', 'p', *(['--tree'] if tree else [])],
                       check=True, capture_output=True, timeout=5)
        Door(right).stop(list(agents) if tree else ['a'], {'person':'p'})
        assert contents(left) == contents(right), turn


def test_nested_loans_do_not_revoke_independent_work(tmp_path):
    door = Door(tmp_path)
    door.make(CORE)
    with sqlite3.connect(tmp_path / 'door.db') as db:
        for a in 'abcd':
            db.execute('INSERT INTO agent(id,path) VALUES(?,?)', (a, a + '.jsonl'))
        for a, ident, owner, loan in [('a', '1', None, False), ('b', '1', 'a', True), ('c', '1', 'b', True),
                                      ('d', '1', 'a', False), ('b', '2', None, False)]:
            db.execute("INSERT INTO message(agent,id,goes,state,read,came,of_agent,of_turn,borrowed) "
                       "VALUES(?,?,'next call','open',1,'now',?,?,?)", (a, ident, owner, '1' if owner else None, loan))
    door.stop(['a'], {'person':'p'})
    assert [r[:2] for r in contents(tmp_path)[1] if r[6]] == [('a','1'), ('b','1'), ('c','1')]
    with pytest.raises(Refused):
        door.put('e', [Message('late', 'late', {'obs':'launch'})], path='e.jsonl', turn=('a','1'))
    assert not (tmp_path / 'door.txt').exists() and door.agent('e.jsonl') is None
    door.put('a', [Message('report', 'done', {'obs':'child'})])
    assert door.standing('a').open == 2  # one settling, one fresh


def test_before_recovery_and_on_no_progress(tmp_path, monkeypatch):
    door = Door(tmp_path)
    door.make(CORE)
    door.put('a', [Message('1', 'still waiting', {'person':'p'})], path='a.jsonl')
    monkeypatch.setattr(core_runner, 'door', lambda: door)
    monkeypatch.setattr(core_runner, '_known_core', lambda: CORE)
    recover = Mock()
    monkeypatch.setattr(door, 'stop_old', recover)
    with sqlite3.connect(tmp_path / 'door.db') as db:
        db.execute("UPDATE message SET came=CAST(x'ff' AS TEXT)")
    with pytest.raises(DoorClosed):
        core_runner.begins(None, set())
    assert door.damaged() and not recover.called
    assert contents(tmp_path)[1][0][2] == 'waiting'


@pytest.mark.asyncio
async def test_check_hourly_and_when_stuck(tmp_path, monkeypatch):
    from obs_agent.telegram import TelegramBot
    door = Door(tmp_path)
    door.make(CORE)
    assert door.exists()
    monkeypatch.setattr(core_runner, 'door', lambda: door)
    monkeypatch.setattr(core_runner, '_known_core', lambda: CORE)
    bot = Mock(_core_started=True)
    inspect = Mock(wraps=door.make)
    monkeypatch.setattr(door, 'make', inspect)
    for _ in range(2):
        assert await TelegramBot._due_on_core(bot) == {}
    assert inspect.call_count == 1
    door.checked -= 3601
    await TelegramBot._due_on_core(bot)
    assert inspect.call_count == 2
    from unittest.mock import AsyncMock
    door.put('a', [Message('x','pending',{'person':'p'})], path='a.jsonl')
    with sqlite3.connect(tmp_path / 'door.db') as db:
        db.execute("UPDATE message SET came=CAST(x'ff' AS TEXT)")
    runner = core_runner.CoreRunner(Mock(), Mock(interrupt_requested=False), core=CORE, chat=1)
    runner._agent = 'a'
    runner._leave = AsyncMock()
    runner._progress -= 61
    door.checked -= 61
    events = runner.run('')
    try:
        assert isinstance(await anext(events), core_runner.StatusEvent)
        assert inspect.call_count == 3 and door.damaged()
    finally:
        await events.aclose()
