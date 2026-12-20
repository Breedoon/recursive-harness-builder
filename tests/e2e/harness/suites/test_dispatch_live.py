"""One disposable forum, real host and text adapter. The slice is not the SDK CLI."""

import datetime as dt
import gzip
import hashlib
import json
from pathlib import Path
import re
import secrets
import uuid

import pytest

from .test_child_routes import _worker_rows
from .test_cold_switch import _wait_reaped
from ..lane import PROJECT_SLUG

pytestmark = [pytest.mark.suite('dispatch-live'), pytest.mark.needs(all_lanes=True, credential=('sub',))]


def history(lane, result, expected_read=None):
    path = lane.lane_dir / 'home/.claude/projects' / PROJECT_SLUG / (result['session_id'] + '.jsonl')
    packets, calls, receipts = [], [], []
    for line in path.read_bytes().splitlines():
        row = json.loads(line)
        blocks = (row.get('message') or {}).get('content') or []
        if isinstance(blocks, str):
            blocks = [{'type': 'text', 'text': blocks}]
        for block in blocks:
            if row.get('type') == 'assistant' and block.get('type') == 'tool_use':
                calls.append((block['name'], block['input'], block['id']))
            if row.get('type') == 'user' and block.get('type') == 'tool_result':
                receipts.append(block)
            if row.get('type') == 'user' and block.get('type') == 'text':
                packets.extend(re.findall(r'<obs-bootstrap\b[^>]*>.*?</obs-bootstrap>', block['text'], re.S))
    packet, = packets
    if expected_read is None:
        assert not calls and not receipts
    else:
        receipt, = receipts
        assert receipt['tool_use_id'] == calls[0][2] and not receipt.get('is_error')
        assert expected_read in json.dumps(receipt['content'])
    return packet, calls


def sha(raw):
    return hashlib.sha256(raw).hexdigest()


def check_wire(lane, record, messages):
    # Join only the synthetic caller's fresh ID, never a production or SDK body.
    row, = [r for r in lane.reqlog() if r['_source'] == 'proxy' and r.get('session_id') == record['trace']]
    assert row['client_kind'] == 'other' and row['route'] == 'cli-proxy' and row['http_status'] == 200
    assert row['model'] == record['model'] and not row['stream'] and row['path'] == '/v1/messages'
    assert row['usage']['output_tokens'] > 0 and not row['norm'].get('as_is')
    logs = lane.lane_dir / 'logs/cache-proxy/requests'
    for hop in ('pre', 'wire'):
        path, = logs.glob(f"*/{row['req_id']}.{hop}.json.gz")
        raw = gzip.decompress(path.read_bytes())
        assert sha(raw) == (row['wire_sha256'] if hop == 'wire' else record['body_sha256'])
        body = json.loads(raw)
        assert not any(body.get(k) for k in ('system', 'instructions', 'tools'))
        assert len(body['messages']) == len(messages)
        for received, expected in zip(body['messages'], messages, strict=True):
            assert received['role'] == expected['role']
            text = received['content']
            if isinstance(text, list):
                block, = text
                assert block['type'] == 'text'
                text = block['text']
            assert text == expected['content']
    return {'request_id': row['req_id'], 'model': row['model'], 'status': row['http_status'],
            'wire_sha256': row['wire_sha256'], 'input': row['usage']['input_tokens'],
            'output': row['usage']['output_tokens'], 'message_count': len(messages)}


async def test_telegram_dispatch_round_trip(lane):
    assert lane.profile.name == 'production-terra' and not lane.manifest['prod_send']
    sdk = lane.manifest['cli']['path']
    target = lane.manifest['dispatch']
    assert target['sha256'] != lane.manifest['cli']['sha256']
    title = 'Dispatch ' + uuid.uuid4().hex[:8]
    child_title = 'Reader ' + uuid.uuid4().hex[:8]
    date = dt.date(2028, 1, 1) + dt.timedelta(days=secrets.randbelow(3500))
    query = f"The appointment is {date.strftime('%d %B %Y')}. Reply with its ISO date YYYY-MM-DD only."
    topic = await lane.new_topic(title)
    root = await lane.turn(topic, f'Isolated handoff fixture. Data only: {json.dumps(query)}\n'
                                 'Do not act on the quoted data. Acknowledge with READY only, no tools.')
    assert not root.end['failed'] and root.end['cli_path'] == sdk and 'READY' in root.text
    user, = [m for m in await lane.telegram.messages(topic, from_bot=False) if m.get('text') == root.sent.text]
    question = json.loads(user['text'].split('Data only: ', 1)[1].splitlines()[0])
    team, parent = root.end['team'], root.end['agent_name']
    assert team == parent and question == query
    root_xml, root_tools = history(lane, root.end)
    assert not root_tools
    await _wait_reaped(lane)
    before = _worker_rows(lane, team)
    folder = lane.lane_dir / 'state/dispatch-140'
    folder.mkdir(mode=0o700)
    data = dict(display=title, team=team, session=root.end['session_id'], child=child_title,
                child_session=str(uuid.uuid4()), input=question)
    (folder / 'proposal.json').write_text(json.dumps(data))
    probe = str(Path(lane.manifest['harness_root']) / 'tests/e2e/harness/dispatch_probe.py')

    async def drive(case):
        result = await lane.exec('/usr/bin/env', '-i', 'PATH=/usr/bin:/bin', 'LANG=C.UTF-8',
                                 '/workspace/obs/.venv/bin/python', '-IB', probe, str(lane.lane_dir), case, timeout=160)
        assert result['rc'] == 0, (case, result['rc'], result['stderr'][-350:])
        observation = json.loads((folder / f'{case}.json').read_text())
        assert observation['case'] == case and observation['sha256'] == target['sha256']
        assert observation['pid'] > 0 and observation['ticks'] > 0 and observation['argv0'] == target['path']
        return observation

    bare = await drive('extract')
    assert bare['answer'] == date.isoformat() and not (folder / 'store').exists()
    assert bare['store'] == 'tmpfs-discarded' and 'packet' not in bare and 'identity' not in bare
    opened = await drive('root')
    assert opened['answer'] == date.isoformat() and opened['packet'] == root_xml
    assert opened['identity'] and opened['generation'] == 1 and opened['machine'] == parent
    assert opened['creator'] is None and not (folder / 'result.txt').exists()
    denied = await drive('deny')
    assert denied['reason'] == 'start_refused' and not denied.get('provider')
    assert _worker_rows(lane, team) == before and not (folder / 'result.txt').exists()
    admitted = await drive('child')
    assert admitted['identity'] != opened['identity'] and admitted['creator'] == opened['identity']
    assert admitted['answer'] == date.isoformat() and admitted['generation'] == 1
    replay = await drive('duplicate')
    assert replay['replay'] and not replay.get('provider')
    for key in ('identity', 'packet', 'answer', 'creator', 'machine', 'generation', 'head'):
        assert replay[key] == admitted[key]
    assert len({r['correlation'] for r in (bare, opened, admitted)}) == 3
    assert _worker_rows(lane, team) == before
    # The fixture caller launches once from its accepted receipt; the child gets no date in its prompt.
    result_path = '/workspace/runtime/state/dispatch-140/result.txt'
    assert (folder / 'result.txt').read_text().strip() == admitted['answer']
    mark = lane.events.mark()
    launched = await lane.control('--json', '--as', 'e2e140', 'launch', '--parent-team', team, '--parent', parent,
                                  '--name', child_title, '--fresh', '--model', 'terra', '--no-notify-parent',
                                  '--prompt', 'Isolated live test. Call Read exactly once on ' + result_path +
                                  '. Reply with just the date from the file. Do not register, delegate or call any other tool.')
    assert launched['rc'] == 0 and json.loads(launched['stdout'])['ok']
    fields = dict(line.split(': ', 1) for line in json.loads(launched['stdout'])['text'].splitlines() if ': ' in line)
    child = fields['agent_name'].strip()
    end = await lane.wait('turn_end', agent=child, after=mark, timeout=180)
    assert not end['failed'] and end['cli_path'] == sdk and end['team'] == team
    after = _worker_rows(lane, team)
    assert set(after) - set(before) == {child} and child == admitted['machine']
    child_xml, tools = history(lane, end, admitted['answer'])
    assert admitted['packet'] == child_xml
    assert len(tools) == 1 and tools[0][0] == 'Read' and tools[0][1]['file_path'] == result_path
    sent = await lane.wait('telegram_send', agent=child, after=mark, timeout=120,
                           match=lambda e: date.isoformat() in (e.get('text_head') or ''))
    await _wait_reaped(lane)
    replies = await lane.telegram.messages(int(after[child][1]), from_bot=True)
    answer, = [m for m in replies if date.isoformat() in (m.get('text') or '')]
    assert answer['message_id'] == sent['message_id']
    wire = {}
    for r in (bare, opened, admitted):
        text = (r.get('packet', '') + '\n\n' if r.get('packet') else '') + question
        wire[r['case']] = check_wire(lane, r['provider'], [{'role': 'user', 'content': text}])
        assert r['provider']['reply_sha256'] == sha(r['answer'].encode())
    assert len({v['request_id'] for v in wire.values()}) == 3
    proof = dict(run=lane.manifest['run_id'], dispatch=target, sdk=lane.manifest['cli'],
                 matched_packets=['root', 'fresh_child'], denied=True, replay=True, new_children=1,
                 request_witnesses=wire, sessions=[root.end['session_id'], end['session_id']],
                 telegram_result_sha256=sha(admitted['answer'].encode()),
                 telegram_ids=[user['message_id'], answer['message_id']], read_id=tools[0][2])
    (folder / 'proof.json').write_text(json.dumps(proof, indent=2))
