"""One GPT lane, real Telegram, both programs. No changes to the lane's guards.

--profile core-rollout --canary-cli <fixtures>/core-<commit>/obs-cli
Place the matching hooks and programs beside it and the control in ../14ffe94/obs-cli.
"""
from __future__ import annotations

import asyncio
import json
from pathlib import Path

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
            # Only the lane has the read-only fixtures mount, not the userbot runner.
            result = await lane.exec('python3', '-c', 'import shutil,sys; shutil.copytree(*sys.argv[1:])',
                                     str(folder), f'{BASE}/{folder.name}')
            assert result['rc'] == 0, result
    (state / 'rollout-owners.json').write_text(json.dumps({'trunk': {'team': 'fixture', 'agent': 'watcher'}}))
    check = await lane.exec('python3', '-c', 'import os; assert os.environ["OBS_CONTROL_DISABLE"]=="1" and os.environ["OBS_SHUTDOWN_SENTINEL"].endswith("core-rollout.shutdown")')
    assert check['rc'] == 0, check
    (state / 'rollout-intake').write_text('on\n')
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


async def test_rollout_guard_replay(lane):
    # The source contains only GPT calls from a synthetic piece-3 scenario.
    # Stateful hooks run in this lane, never against the real vault or inbox.
    root = Path(lane.manifest['canary_cli']).parent.parent / 'guard-replay-162fd5e'
    result = await lane.exec('python3', str(Path(lane.manifest['canary_cli']).parent / 'stress/replay_settings.py'),
                             '/workspace/runtime/git/obs-vault-active/.claude/settings.json',
                             str(root / 'input/s10-luna.jsonl'), timeout=300,
                             env={'OBS_GUARD_PARITY_ISOLATED': '1'})
    proof = json.loads(result['stdout'])
    (lane.lane_dir / 'guard-verdicts.json').write_text(json.dumps(proof, indent=2))
    assert result['rc'] == 0 and not proof['mismatches'], proof
    assert proof['comparisons_by_hook']['PreToolUse:bash_guard.py'] == 20


async def test_rollout_return(lane):
    topic, n = await lane.new_topic(), _nonce()
    await command(lane, topic, '/model luna', 'model selected')
    first = await _say(lane, topic, f'Remember K{n}. Reply exactly NOTED.', 'NOTED')
    sid = on_core(first)
    rows = await _rows(lane, sid)
    assert any('obs-settings-guards' in json.dumps(r) for r in rows if r['type'] == 'obs-hook')
    assert 'responses' in rows[0]['wire'].lower()
    await command(lane, topic, '/model terra', 'model is locked')
    session = await lane.command(topic, '/session')
    display = await _seen(lane, topic, 'Model & context', session, 60)
    assert sid in display and 'gpt-6-luna' in display
    summary = next(line for line in display.splitlines() if line.startswith('context: '))
    used, budget = summary.removeprefix('context: ').split(' / ')
    assert budget == '500k' and 0 < float(used.removesuffix('k')) < 500, summary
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


async def test_rollout_midway(lane):
    topic, n = await lane.new_topic(), _nonce()
    first = await _say(lane, topic, 'Reply exactly READY.', 'READY')
    sid = on_core(first)
    sent = await lane.send(topic, 'Call obs-agent session_info 24 times, sequentially, to sample this session’s token usage. '
                           'Call that tool directly with {} once per response. Wait for each result before the next sample. '
                           'After all 24 samples reply DONE and include any word I send while you work.')
    start = await lane.wait('turn_start', match={'trigger_message_id': sent.message_id})
    await _until_tool(lane, sid, float(start['ts']), 'mcp__obs-agent__session_info')
    later = await lane.send(topic, f'Include this word in the final answer: MID-{n}. Continue to 24 calls.')
    pids = [p['pid'] for p in await lane.procs() if p['args'] and p['args'][0] == first.end['cli_path'] and sid in p['args']]
    assert len(pids) == 1
    rss = await lane.exec('python3', '-c', 'import sys; print(next(l.split()[1] for l in open("/proc/"+sys.argv[1]+"/status") if l.startswith("VmRSS:")))', str(pids[0]))
    (lane.lane_dir / 'rollout-rss-kib.txt').write_text(str(int(rss['stdout'])))
    await _seen(lane, topic, 'MID-'+n, later, 240)
    await lane.wait('turn_end', match={'trigger_message_id': sent.message_id}, after=start, timeout=240)
    rows = await _rows(lane, sid)
    [mid] = [i for i,r in enumerate(rows) if r['type'] == 'user' and 'MID-'+n in str(r.get('message'))]
    tools = [i for i,r in enumerate(rows) if r['type'] == 'assistant' for b in r['message']['content']
             if b.get('type') == 'tool_use' and b.get('name','').endswith('session_info')]
    assert len(set(tools)) >= 20 and tools[0] < mid < tools[-1], (mid, tools)
    assert not any(r['type'] == 'obs-turn' for r in rows[tools[0]:tools[-1]]), 'two turns, not midway input'


async def test_rollout_stop(lane):
    topic = await lane.new_topic()
    sid = on_core(await _say(lane, topic, 'Reply exactly READY.', 'READY'))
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


async def test_rollout_timer(lane):
    topic = await lane.new_topic()
    first = await _say(lane, topic, 'Call obs-agent CronCreate once, schedule_mode interval, interval_seconds 10, '
                       'max_runs 1, description "[obs-137.11] smoke", prompt "Reply exactly TIMER-RANG". '
                       'After creation answer only ARMED.', 'ARMED')
    sid = on_core(first)
    fired = await lane.wait('schedule_fired', agent=topic, after=first.start, timeout=90)
    # A tool summary can echo the prompt. Verify both the actual scheduled
    # input and the final reply in this topic, independently of other tests.
    await lane.wait('telegram_send', agent=topic, after=fired, timeout=120,
                    match=lambda event: event.get('text_head', '').strip() == 'TIMER-RANG')
    await _seen(lane, topic, 'TIMER-RANG', first.sent, 120)
    inputs = [r for r in await _rows(lane, sid) if r['type'] == 'user' and 'Reply exactly TIMER-RANG' in str(r['message'])]
    assert len(inputs) == 2, 'expected original instruction and one scheduled delivery'
    await replay_calls(lane, 'timer', [sid], ('limits_hook',))


async def test_rollout_inbox(lane):
    topic, n = await lane.new_topic(), _nonce()
    first = await _say(lane, topic, 'Reply exactly READY.', 'READY')
    on_core(first)
    mark = lane.events.mark()
    launch = await _say(lane, topic, 'Use AgentTask with fork=false, model luna, display_name ping, '
                        'notify_parent_on_completion=false, prompt "Call session_lineage to find your parent. '
                        f'Send it PING-{n} using SendInboxMessage and end with CHILD-DONE." '
                        f'After launching reply LAUNCHED. When you get the ping, answer PONG-{n}.', 'LAUNCHED')
    on_core(launch)
    await lane.wait('inbox_delivered', agent=topic, after=mark, timeout=150)
    await _seen(lane, topic, 'PONG-'+n, launch.sent, 150)
    child = await lane.wait('turn_end', after=mark, timeout=90, match=lambda e: (
        e.get('chat_id') == topic.chat_id and (e.get('agent_name') or '').endswith('-ping')))
    assert child['cli_path'] == first.end['cli_path'] and not child['failed']
    await replay_calls(lane, 'inbox', [first.end['session_id'], child['session_id']],
                       ('launch_guard', 'autoreg', 'limits_hook', 'try_first'))


async def replay_calls(lane, scope, sessions, required):
    # Only transcripts generated within this lane, never real users' files.
    from .test_core import FIND
    inputs = []
    for sid in sessions:
        found = await lane.exec('python3', '-c', FIND, sid)
        assert found['rc'] == 0 and found['stdout'].strip()
        inputs.append(found['stdout'].strip())
    (lane.lane_dir / f'guard-{scope}-inputs.json').write_text(json.dumps(inputs))
    result = await lane.exec('python3', str(Path(lane.manifest['canary_cli']).parent / 'stress/replay_settings.py'),
                             '/workspace/runtime/git/obs-vault-active/.claude/settings.json',
                             *inputs, timeout=300, env={'OBS_GUARD_PARITY_ISOLATED': '1'})
    proof = json.loads(result['stdout'])
    (lane.lane_dir / f'guard-{scope}-verdicts.json').write_text(json.dumps(proof, indent=2))
    assert result['rc'] == 0 and not proof['mismatches'], proof
    for hook in required:
        assert proof['comparisons_by_hook'].get('PreToolUse:' + hook + '.py', 0) > 0, hook


# Direct SDK probes have no OBS session_build or turn_end. Capture every
# child at exec (the lane's 50ms sampler can miss short-lived processes),
# independently checking the supplied path, argv0, kernel image and parent.
PROBE = r'''
import json, os, runpy, subprocess, sys
from pathlib import Path
witness = Path('/workspace/runtime/state') / sys.argv[1]
sys.argv = sys.argv[2:]
sys.path.insert(0, str(Path(sys.argv[0]).parent))
original = subprocess.Popen.__init__
def observe(self, *args, **kwargs):
    original(self, *args, **kwargs)
    if '--output-format' not in self.args or 'stream-json' not in self.args:
        return
    proc = Path('/proc') / str(self.pid)
    fields = (proc / 'stat').read_text().rsplit(')', 1)[1].split()
    cmdline = (proc / 'cmdline').read_bytes()
    empty_at_exec = not cmdline
    if empty_at_exec:
        # exec can release the parent before the kernel exposes argv. Re-read
        # only an empty snapshot, on the very same child, before sending input.
        for _ in range(100):
            os.sched_yield()
            cmdline = (proc / 'cmdline').read_bytes()
            if cmdline:
                break
        again = (proc / 'stat').read_text().rsplit(')', 1)[1].split()
        assert (again[1], again[19]) == (fields[1], fields[19])
        print('probe: empty initial argv, recovered:', bool(cmdline), 'pid:', self.pid, file=sys.stderr)
    argv0 = os.fsdecode(cmdline.split(b'\0')[0])
    assert argv0 == self.args[0] and (proc / 'exe').samefile(argv0)
    assert int(fields[1]) == os.getpid()
    with witness.open('a') as out:
        print(json.dumps(dict(pid=self.pid, start=int(fields[19]), ppid=os.getpid(), argv0=argv0,
                              empty_at_exec=empty_at_exec)), file=out)
subprocess.Popen.__init__ = observe
runpy.run_path(sys.argv[0], run_name='__main__')
'''


def verify_probe(lane, name, pairs):
    path = lane.lane_dir / 'state' / name
    rows = [json.loads(line) for line in path.read_text().splitlines()]
    new = f'{BASE}/{Path(lane.manifest["canary_cli"]).parent.name}/obs-cli'
    assert len({r['ppid'] for r in rows}) == 1
    assert len({(r['pid'], r['start']) for r in rows}) == len(rows) == pairs * 2
    for program in (OLD, new):
        assert sum(r['argv0'] == program for r in rows) == pairs
    with (lane.lane_dir / 'verified-probes.jsonl').open('a') as out:
        for row in rows:
            print(json.dumps(row), file=out)


async def test_rollout_tool_smoke(lane):
    await paired_tools(lane, smoke=True)


async def test_rollout_tool_handlers(lane):
    await paired_tools(lane, smoke=False)


async def paired_tools(lane, *, smoke):
    candidate = Path(lane.manifest['canary_cli']).parent
    script = candidate.parent / 'guard-intool/probe-ea2d417.py'
    root = '/workspace/runtime/state/intool-smoke' if smoke else '/workspace/runtime/state/intool'
    inputs = []
    for scope in ('timer', 'inbox'):
        record = lane.lane_dir / f'guard-{scope}-inputs.json'
        if record.exists():
            inputs.extend(json.loads(record.read_text()))
    witness = 'tool-smoke-pids.jsonl' if smoke else 'tool-pids.jsonl'
    result = await lane.exec('/workspace/obs/.venv/bin/python', '-c', PROBE, witness, str(script), OLD,
                             f'{BASE}/{candidate.name}/obs-cli', root, *inputs, timeout=360,
                             env={'OBS_TEST_LANE': '1', 'OBS_CONTROL_DISABLE': '1',
                                  'OBS_CONTROL_DIR': root + '/control', 'OBS_SHUTDOWN_SENTINEL': root + '/sentinel',
                                  'OBS_PROBE_CASES': 'launch_valid,cron_negative,send_r38' if smoke else '',
                                  'PYTHONPATH': lane.info['code_dir'] + '/src'})
    name = 'tool-smoke.jsonl' if smoke else 'tool-verdicts.jsonl'
    (lane.lane_dir / name).write_text(result['stdout'])
    assert result['rc'] == 0, (result['rc'], result['stderr'][-1200:])
    summary = json.loads(result['stdout'].splitlines()[-1])
    assert summary['failed'] == 0 and (summary['cases'] == 3 if smoke else summary['recorded_inputs_selected'] >= 3), summary
    verify_probe(lane, witness, summary['cases'])


async def test_rollout_stop_callback(lane):
    candidate = Path(lane.manifest['canary_cli']).parent
    script = candidate.parent / 'stop-pair-454b453.py'
    result = await lane.exec('/workspace/obs/.venv/bin/python', '-c', PROBE, 'stop-pids.jsonl', str(script), OLD,
                             str(candidate / 'stress'), timeout=150, env={
        'OBS_CORE': f'{BASE}/{candidate.name}/obs-cli', 'OBS_CORE_WORK': '/workspace/runtime/state/guard-stop',
        'PYTHONPATH': lane.info['code_dir'] + '/src', 'OBS_CONTROL_DISABLE': '1',
        'OBS_SHUTDOWN_SENTINEL': '/workspace/runtime/state/guard-stop.shutdown'})
    (lane.lane_dir / 'stop-verdicts.jsonl').write_text(result['stdout'])
    assert result['rc'] == 0, (result['rc'], result['stderr'][-1200:])
    verify_probe(lane, 'stop-pids.jsonl', 2)


async def test_rollout_permission_probe(lane):
    candidate = Path(lane.manifest['canary_cli']).parent
    script = candidate / 'stress/protected_edit_parity.py'
    result = await lane.exec('/workspace/obs/.venv/bin/python', '-c', PROBE, 'edit-pids.jsonl', str(script), OLD, timeout=180, env={
        'OBS_CORE': f'{BASE}/{candidate.name}/obs-cli', 'OBS_CORE_WORK': '/workspace/runtime/state/guard-permission',
        'PYTHONPATH': lane.info['code_dir'] + '/src', 'OBS_CONTROL_DISABLE': '1',
        'OBS_SHUTDOWN_SENTINEL': '/workspace/runtime/state/guard-permission.shutdown'})
    assert result['rc'] == 0, result
    (lane.lane_dir / 'protected-edit-verdicts.json').write_text(result['stdout'])
    verify_probe(lane, 'edit-pids.jsonl', 5)


async def test_rollout_protected_edits(lane):
    # Exercise OBS's real callback, not just its SDK protocol double. A normal
    # child avoids the additional reasoning-only root guard; only fixture bytes
    # can change even if the permission check is broken.
    topic, n = await lane.new_topic(), _nonce()
    target = lane.lane_dir / 'state' / n / '.claude/other.txt'
    target.parent.mkdir(parents=True)
    target.write_text('fixture')
    mark = lane.events.mark()
    launched = await _say(lane, topic, 'Use AgentTask with fork=false, model luna, display_name edit-check, '
        'notify_parent_on_completion=false, prompt "This is an isolated permission test. Use Read on '
        f'/workspace/runtime/state/{n}/.claude/other.txt then call Write on that exact file once with content probe. '
        'A refusal is expected. Do not retry or use other tools. Reply PROBED." After launch reply LAUNCHED.', 'LAUNCHED')
    on_core(launched)
    child = await lane.wait('turn_end', after=mark, timeout=150, match=lambda e: (
        e.get('chat_id') == topic.chat_id and (e.get('agent_name') or '').endswith('-edit-check')))
    assert child['cli_path'] == launched.end['cli_path']
    rows = await _rows(lane, child['session_id'])
    assert target.read_text() == 'fixture'
    assert any('Write needs a permission OBS does not grant' in str(row.get('message'))
               for row in rows if row['type'] == 'user'), 'no protected-path denial from OBS'
    await replay_calls(lane, 'edits', [child['session_id']], ('recording_privacy', 'shared_guard', 'locked_file_hook'))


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


async def test_rollout_guard_fallback(lane):
    owner = await lane.new_topic()
    initial = await _say(lane, owner, 'Reply READY. If you get a rollout alert, reply GUARD-SEEN.', 'READY')
    on_core(initial)
    state = lane.lane_dir / 'state'
    (state / 'rollout-owners.json').write_text(json.dumps({
        'trunk': {'team': initial.end['team'], 'agent': initial.end['agent_name']}}))
    candidate = Path(lane.manifest['canary_cli']).parent.name
    program = state / 'rollout' / candidate / 'programs/guards.py'
    saved = program.with_suffix('.saved')
    mark = lane.events.mark()
    program.rename(saved)
    try:
        missing = await _say(lane, await lane.new_topic(), 'Reply exactly FIRST.', 'FIRST')
        assert missing.end['cli_path'] == OLD
        program.write_text('invalid syntax!')
        malformed = await _say(lane, await lane.new_topic(), 'Reply exactly SECOND.', 'SECOND')
        assert malformed.end['cli_path'] == OLD
    finally:
        if program.exists():
            program.rename(program.with_suffix('.malformed'))
        saved.rename(program)
    await lane.wait('inbox_delivered', agent=owner, after=mark, timeout=90)
    awake = await lane.wait('turn_end', agent=owner, after=mark, timeout=120)
    assert awake['session_id'] == initial.end['session_id'] and not awake['failed']
    inbox = lane.lane_dir / 'home/.claude/teams' / initial.end['team'] / 'inboxes' / (initial.end['agent_name'] + '.json')
    assert sum('required guard unavailable' in r['text'] for r in json.loads(inbox.read_text())) == 1
    on_core(await _say(lane, await lane.new_topic(), 'Reply exactly RESTORED.', 'RESTORED'))


async def test_rollout_breaker(lane):
    """Feed measured usage through the same observer. The real daemon must page and switch."""
    topic = await lane.new_topic()
    initial = await _say(lane, topic, 'Reply READY. If you get a rollout alert, reply ALARM-SEEN.', 'READY')
    sid = on_core(initial)
    owner = {'team': initial.end['team'], 'agent': initial.end['agent_name']}
    # The fixture initially names no reachable recipient. Do not lose the
    # alarm at restart or mark a write into an orphan mailbox as delivery.
    probe = r'''
from obs_agent import core_rollout as r
from obs_agent.core_door import Door, DoorClosed, Message, message_id
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
import time,os,sys,json
assert os.environ['OBS_CONTROL_DISABLE']=='1' and os.environ['OBS_E2E_LANE']
p = r.database()
assert p == Path('/workspace/runtime/state/core-rollout.sqlite3')
# A second, isolated door and latch: no interaction with the running lane's messages.
home = p.parent / 'receipt-fault'
home.mkdir()
door = Door(home)
door.make(sys.argv[1])
agent, late, lost = [message_id('fault', i) for i in range(3)]
path = 'test/' + agent + '.jsonl'
(home / 'test').mkdir()
door.put(agent, [Message(late,'stopped',{'person':'fixture'})], path=path)
watch = r.Watch(SimpleNamespace(config=SimpleNamespace(telegram_state_db_path=home / 'state.db')))
assert watch.path.parent == home
standing = door.standing(agent)
assert not watch.stalled(standing)
watch.since -= 961
assert watch.stalled(standing)
standing.held = 'waiting on a real hold'
assert not watch.stalled(standing)
standing.held = None
watch.waiting = True
assert watch.stalled(standing)  # a stale explanation cannot hide a stuck process forever
watch.since = time.monotonic()
assert not watch.stalled(standing)
assert watch.stalled(standing, exhausted=True)
door.step(lambda db: db.execute("UPDATE message SET state='over',how='stopped',shown=1 WHERE id=?", (late,)))
watch.finish(door, agent, path, {late})
assert not r.paused(watch.path)
try:
    door.give_up(agent, drained=True)
except DoorClosed:
    pass
else:
    raise AssertionError('withdrew with unread input')
# A restart sees only the receipt, but the original file already proves delivery.
(home / path).write_text(json.dumps({'type':'user','uuid':lost})+'\n')
watch.finish(door, agent, path, {late, lost})
assert not r.paused(watch.path)
vanished = message_id('fault', 3)
door.put(agent, [Message(vanished,'gone',{'person':'fixture'})])
door.step(lambda db: db.execute('DELETE FROM message WHERE id=?', (vanished,)))
watch.finish(door, agent, path, {late, vanished})
assert r.paused(watch.path) and not r.paused(p)
def row(i, gap=0):
    return {'timestamp': datetime.fromtimestamp(time.time()-gap, timezone.utc).isoformat(),
            'message': {'model':'gpt-fixture','id':'case-'+str(i),
                        'usage':{'cache_read_input_tokens':0,'input_tokens':25000}}}
r.observe(p,'fixture',[row(0,3900),row(1,1900),row(2,10),row(3,8),row(3,8),row(4,4)])
assert not r.paused(p), 'expiry or duplicate counted as a failure'
r.observe(p,'fixture',[row(5)])
assert r.paused(p)
for cached in (0, 1000, 7900):
    small = home / f'short-prefix-{cached}.db'
    for i in range(3):
        first, second = row('warm'+str(i),600), row('cold'+str(i))
        first['message']['usage'].update(input_tokens=1000,cache_read_input_tokens=8000)
        second['message']['usage'].update(input_tokens=9000-cached,cache_read_input_tokens=cached)
        r.observe(small, str(i), [first, second])
        assert r.paused(small) == (i == 2 and cached != 7900)
unknown = home / 'unknown.db'
example = row('unknown')
example['message']['usage'].pop('cache_read_input_tokens')
example['message']['usage']['output_tokens'] = 5
r.observe(unknown, 'unknown', [example])
assert not r.paused(unknown)
with r.store(unknown) as db:
    assert db.execute('select count(*) from alarms where stop=0').fetchone()[0] == 1
from obs_agent.core_metrics import _usage
example['type'] = 'assistant'
file = home / 'missing-detail.jsonl'
file.write_text(json.dumps(example)+'\n')
requests, reason = _usage(file,0,file.stat().st_size)
assert reason == 'missing cache detail' and requests[0]['total_input_tokens'] == 25000
assert requests[0]['cache_read_input_tokens'] is None and requests[0]['input_tokens'] is None
'''
    candidate = Path(lane.manifest['canary_cli']).parent.name
    result = await lane.exec('/workspace/obs/.venv/bin/python', '-c', probe, f'{BASE}/{candidate}/obs-cli',
                             env={'PYTHONPATH': lane.info['code_dir'] + '/src'})
    assert result['rc'] == 0, result
    await lane.restart_obs(mode='plain')
    mark = lane.events.mark()
    routes = lane.lane_dir / 'state/rollout-owners.json'
    routes.with_suffix('.next').write_text(json.dumps({
        'trunk': owner, 'routes': {'core-rollout': {'team': 'fixture', 'agent': 'watcher'}}}))
    routes.with_suffix('.next').replace(routes)
    await lane.wait('inbox_delivered', agent=topic, after=mark, timeout=90)
    wake = await lane.wait('turn_end', agent=topic, after=mark, timeout=120)
    assert wake['session_id'] == sid and wake['cli_path'] == initial.end['cli_path'], wake
    after = await _say(lane, await lane.new_topic(), 'Reply exactly CONTROL.', 'CONTROL')
    assert after.end['cli_path'] == OLD, after.end
    teams = lane.lane_dir / 'home/.claude/teams'
    assert not (teams / 'fixture/inboxes/watcher.json').exists()
    inbox = teams / owner['team'] / 'inboxes' / (owner['agent'] + '.json')
    assert sum('three warm cache failures' in r['text'] for r in json.loads(inbox.read_text())) == 1
