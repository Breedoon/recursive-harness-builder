"""One GPT lane, real Telegram, both programs. No changes to the lane's guards.

--profile core-rollout --canary-cli <fixtures>/core-<commit>/obs-cli
Place the matching hooks and programs beside it and the control in ../14ffe94/obs-cli.
"""
from __future__ import annotations

import asyncio
import json
from pathlib import Path
import shutil

import pytest
from .test_core import _door, _nonce, _rows, _say, _seen, _until_tool

pytestmark = [pytest.mark.suite('core-rollout'), pytest.mark.needs(all_lanes=True)]
BASE = '/workspace/runtime/state/rollout'
OLD = BASE + '/14ffe94/obs-cli'


def pin(lane, **rules):
    path = lane.lane_dir / 'state' / 'obs-cli-canary.json'
    data = dict(cli_path=OLD, percentage=100, routes=['gpt'], models=['gpt-6-luna'])
    if rules:
        data['core'] = dict(release=Path(lane.manifest['canary_cli']).parent.name.removeprefix('core-'),
                            routes=['gpt'], **rules)
    path.with_suffix('.next').write_text(json.dumps(data))
    path.with_suffix('.next').replace(path)


@pytest.fixture(autouse=True)
async def rollout(lane):
    assert lane.info['profile'] == 'core-rollout'
    state = lane.lane_dir / 'state'
    candidate = Path(lane.manifest['canary_cli']).parent
    assert candidate.name.startswith('core-') and candidate.is_relative_to('/workspace/runtime/e2e/fixtures')
    for folder in (candidate, candidate.parent / '14ffe94'):
        target = state / 'rollout' / folder.name
        if not target.exists():
            shutil.copytree(folder, target)
    (state / 'rollout-owners.json').write_text(json.dumps({'trunk': {'team': 'fixture', 'agent': 'watcher'}}))
    check = await lane.exec('python3', '-c', 'import os; assert os.environ["OBS_CONTROL_DISABLE"]=="1" and os.environ["OBS_SHUTDOWN_SENTINEL"].endswith("core-rollout.shutdown")')
    assert check['rc'] == 0, check
    pin(lane, percentage=100)
    yield
    pin(lane)


async def command(lane, topic, text, expected):
    mark = lane.events.mark()
    await lane.command(topic, text)
    return await lane.wait('telegram_send', agent=topic, after=mark, timeout=60,
                           match=lambda e: expected.lower() in (e.get('text_head') or '').lower())


def on_core(turn):
    assert (turn.end.get('cli_path') or '').startswith(BASE + '/core-'), turn.end
    assert not turn.end['failed']
    return turn.end['session_id']


async def test_rollout_return(lane):
    topic, n = await lane.new_topic(), _nonce()
    await command(lane, topic, '/model luna', 'model selected')
    first = await _say(lane, topic, f'Remember K{n}. Reply exactly NOTED.', 'NOTED')
    sid = on_core(first)
    rows = await _rows(lane, sid)
    assert any('obs-settings-guards' in json.dumps(r) for r in rows if r['type'] == 'obs-hook')
    assert 'responses' in json.dumps(rows[0]).lower()
    await command(lane, topic, '/model terra', 'model is locked')
    await command(lane, topic, '/session', 'session')
    mark = lane.events.mark()
    await lane.command(topic, '/fork')
    child = await lane.wait('telegram_send', after=mark, timeout=90, match=lambda e: (
        e.get('chat_id') == topic.chat_id and e.get('topic_id') not in (None, topic.topic_id)))
    branch = int(child['topic_id'])
    fork = await _say(lane, branch, 'Repeat the word starting with K that I asked you to remember.', 'K'+n)
    assert on_core(fork) != sid
    parent = await _say(lane, topic, 'Repeat the word starting with K that I asked you to remember.', 'K'+n)
    assert on_core(parent) == sid
    pin(lane)
    for here, old in ((topic, parent), (branch, fork)):
        resumed = await _say(lane, here, 'Reply with that word twice, joined by +.', f'K{n}+K{n}')
        assert resumed.end['cli_path'] == OLD and resumed.end['session_id'] == old.end['session_id']
        rows = await _rows(lane, resumed.end['session_id'])
        assert sum(r['type'] == 'user' and 'joined by +' in str(r.get('message')) for r in rows) == 1
    pin(lane, percentage=100)
    still = await _say(lane, topic, 'Reply with that word once.', 'K'+n)
    assert still.end['cli_path'] == OLD, 're-enrolment before a checkpoint'
    await lane.command(topic, '/clear')
    fresh = await _say(lane, topic, 'Reply with exactly FRESH.', 'FRESH')
    assert on_core(fresh) != sid


async def test_rollout_midway_and_stop(lane):
    topic, n = await lane.new_topic(), _nonce()
    first = await _say(lane, topic, 'Reply exactly READY.', 'READY')
    sid = on_core(first)
    sent = await lane.send(topic, 'Make 20 separate sequential calls of the obs-agent session_info tool. '
                           'Keep going even if interrupted by a message, include any requested word, and finish with TWENTY.')
    start = await lane.wait('turn_start', match={'trigger_message_id': sent.message_id})
    await _until_tool(lane, sid, float(start['ts']), 'mcp__obs-agent__session_info')
    later = await lane.send(topic, f'Include this word in the final answer: MID-{n}. Continue to twenty calls.')
    await _seen(lane, topic, 'MID-'+n, later, 240)
    await lane.wait('turn_end', match={'trigger_message_id': sent.message_id}, after=start, timeout=240)
    rows = await _rows(lane, sid)
    [mid] = [i for i,r in enumerate(rows) if r['type'] == 'user' and 'MID-'+n in str(r.get('message'))]
    tools = [i for i,r in enumerate(rows) if r['type'] == 'assistant' for b in r['message']['content']
             if b.get('type') == 'tool_use' and b.get('name','').endswith('session_info')]
    assert len(tools) >= 20 and tools[0] < mid < tools[-1], (mid, tools)
    sent = await lane.send(topic, 'Call obs-agent session_info 30 times, sequentially, then say DONE.')
    start = await lane.wait('turn_start', match={'trigger_message_id': sent.message_id})
    await _until_tool(lane, sid, float(start['ts']), 'mcp__obs-agent__session_info')
    await lane.command(topic, '/stop')
    await lane.wait('turn_end', match={'trigger_message_id': sent.message_id}, after=start, timeout=30)
    after = await _say(lane, topic, 'Reply exactly AFTER.', 'AFTER')
    assert on_core(after) == sid
    assert any(r.get('how') == 'stopped' for r in await _rows(lane, sid))


async def test_rollout_media(lane):
    topic = await lane.new_topic()
    first = await _say(lane, topic, 'Reply exactly READY.', 'READY')
    on_core(first)
    for kind, caption, expected in [('document','Read the attached file and reply only with its test code.', 'OAK741'),
                                    ('photo','Which solid color is the image? Answer in English uppercase.', 'RED')]:
        sent = await lane._rpc.call('POST', '/rollout-fixture', dict(lane=lane.name, topic_id=topic.topic_id,
                                                                     kind=kind, text=caption))
        await _seen(lane, topic, expected, sent['message_id'], 120)


async def test_rollout_inbox_and_timer(lane):
    topic, n = await lane.new_topic(), _nonce()
    first = await _say(lane, topic, f'Call obs-agent CronCreate once, schedule_mode interval, interval_seconds 10, '
                       f'max_runs 1, description "[obs-137.11] smoke", prompt "Reply exactly TIMER-{n}". '
                       'After creation answer only ARMED.', 'ARMED')
    on_core(first)
    await lane.wait('schedule_fired', agent=topic, after=first.start, timeout=90)
    await _seen(lane, topic, 'TIMER-'+n, first.sent, 120)
    mark = lane.events.mark()
    launch = await _say(lane, topic, 'Use AgentTask with fork=false, model luna, display_name ping, '
                        'notify_parent_on_completion=false, prompt "Call session_lineage to find your parent. '
                        f'Send it PING-{n} using SendInboxMessage and end with CHILD-DONE." '
                        f'After launching reply LAUNCHED. When you get the ping, answer PONG-{n}.', 'LAUNCHED')
    on_core(launch)
    await lane.wait('inbox_delivered', agent=topic, after=mark, timeout=150)
    await _seen(lane, topic, 'PONG-'+n, launch.sent, 150)


async def test_rollout_checkpoint(lane):
    topic, n = await lane.new_topic(), _nonce()
    first = await _say(lane, topic, f'Remember K{n}. Reply exactly NOTED.', 'NOTED')
    sid = on_core(first)
    await _door(lane, first, 'continue_from', 'Keep the earlier word.')
    for _ in range(90):
        if any(r.get('state') == 'continued' for r in await _rows(lane, sid)):
            break
        await asyncio.sleep(0.5)  # obs-e2e-lint: allow (continuation has no tap event)
    else:
        raise AssertionError('checkpoint never reached the file')
    again = await _say(lane, topic, 'Reply with the word I asked you to remember.', 'K'+n)
    assert on_core(again) != sid
    await command(lane, topic, '/effort high', 'effort selected')
    changed = await _say(lane, topic, 'Repeat that same word.', 'K'+n)
    rows = await _rows(lane, on_core(changed))
    assert rows[0]['launch']['effort'] == 'high'
