"""Text-only provider for the standalone dispatch executable, inside one disposable lane."""

from datetime import date
import hashlib
import http.client
import json
import os
from pathlib import Path
import re
import signal
import subprocess
import sys
import tempfile
import uuid


def require(condition, reason):
    if not condition:
        raise RuntimeError(reason)


def fixture(lane_dir):
    run = lane_dir.parent.parent
    require(run.parent == Path('/workspace/runtime/e2e/runs') and re.fullmatch(r'\d{8}T\d{6}Z-[0-9a-f]{6}', run.name),
            'invalid test run')
    require(lane_dir == run / 'lanes/lane1' and Path('/.dockerenv').exists()
            and (lane_dir / 'state').samefile('/workspace/runtime/state'), 'outside dedicated lane')
    manifest = json.loads((run / 'manifest.json').read_bytes())
    lane, = manifest['lanes']
    require(manifest['suite'] == 'dispatch-live' and manifest['run_id'] == run.name and not manifest['prod_send']
            and lane['profile'] == 'production-terra' and lane['route'] == 'gpt' and lane['proxy_port'] == 29925
            and lane['model'] == 'terra' and Path(lane['lane_dir']) == lane_dir, 'wrong lane')
    sys.path.insert(0, str(Path(lane['code_dir']) / 'src'))
    from obs_agent.config import resolve_model_context
    model = resolve_model_context('terra').model
    require(model.startswith('gpt-'), 'unexpected route')
    return manifest['dispatch'], model


def sha(raw):
    return hashlib.sha256(raw).hexdigest()


def witness(pid, target):
    proc = Path('/proc') / str(pid)
    exe = proc / 'exe'
    argv0 = os.fsdecode((proc / 'cmdline').read_bytes().split(b'\0', 1)[0])
    ticks = int((proc / 'stat').read_text().rsplit(')', 1)[1].split()[19])
    require(ticks > 0 and argv0 == target['path'] and exe.samefile(target['path']), 'wrong running image')
    with exe.open('rb') as binary:
        checksum = hashlib.sha256()
        for chunk in iter(lambda: binary.read(1 << 20), b''):
            checksum.update(chunk)
    require(checksum.hexdigest() == target['sha256'], 'running digest differs from manifest')
    return dict(pid=pid, ticks=ticks, sha256=checksum.hexdigest(), argv0=argv0)


def journal(folder):
    # Read actual committed files both before serving a request and after exit.
    store = folder / 'store'
    if not store.exists():
        return []
    previous, groups = '', []
    for number, path in enumerate(sorted(store.glob('*.jsonl')), 1):
        require(path.name == f'{number:020}.jsonl', 'wrong journal order')
        raw = path.read_bytes()
        data, footer = raw.splitlines(keepends=True)
        require(json.loads(footer) == {'commit': number, 'bytes': len(data), 'sha256': sha(data)}, 'damaged frame')
        g = json.loads(data)
        require(g['previous'] == previous and g['seq'] == number, 'wrong predecessor')
        groups.append(g)
        previous = sha(raw)
    if groups:
        require(json.loads((store / 'HEAD').read_bytes()) == [len(groups), previous], 'unsealed journal')
    return groups


def check_binding(groups, key, query):
    branch = [g for g in groups if g['key'] == key]
    records = [r for g in branch for r in g['changes']['records']]
    binding, = [r['value'] for r in records if r['name'] == 'binding']
    stamp, = [r['value'] for r in records if r['name'] == 'packet']
    body, = [g['fact']['body'] for g in branch if g['fact']['kind'] == 'input']
    xml, question = body.split('\n\n', 1)
    require(question == query and stamp == sha(xml.encode()), 'bootstrap or input mismatch')
    require(binding['start'] == key and binding['branch'] == branch[0]['branch'], 'incorrect binding')
    require(len([r for r in records if r['name'] == 'activation']) == 1, 'duplicate activation')
    return dict(identity=binding['agent'], creator=binding['created_by'], machine=binding['lineage'][-1]['machine'], packet=xml)


def provider(model, messages):
    """Use only the harness's subscription route and leave credentials with the lane."""
    trace = str(uuid.uuid4())
    require(messages and all(m['role'] in ('user', 'assistant') and isinstance(m['content'], str)
                             for m in messages) and messages[-1]['role'] == 'user', 'invalid text frames')
    request = {'model': model, 'messages': messages, 'stream': False, 'max_tokens': 1024,
               'metadata': {'user_id': 'dispatch_session_' + trace}}
    raw = json.dumps(request, separators=(',', ':')).encode()
    conn = http.client.HTTPConnection('127.0.0.1', 29925, timeout=100)
    try:
        conn.request('POST', '/v1/messages', raw, {'Content-Type': 'application/json', 'anthropic-version': '2023-06-01'})
        reply = conn.getresponse()
        require(reply.status == 200, f'lane provider HTTP {reply.status}')
        response = reply.read((1 << 20) + 1)
        require(len(response) <= (1 << 20), 'oversized provider response')
        body = json.loads(response)
    finally:
        conn.close()
    require(body.get('role') == 'assistant' and body.get('stop_reason') == 'end_turn', 'incomplete response')
    require(body['usage']['input_tokens'] > 0 and body['usage']['output_tokens'] > 0, 'missing live usage')
    parts = body['content']
    require(parts and all(b['type'] in ('text', 'thinking') for b in parts), 'unexpected response kind')
    text, = [b['text'] for b in parts if b['type'] == 'text']
    require(text and len(text) <= 128, 'missing or excessive answer')
    return text, {'trace': trace, 'model': model, 'body_sha256': sha(raw), 'reply_sha256': sha(text.encode())}


def opening(case, data):
    if case == 'extract':
        return {'key': 'extract', 'input': data['input']}
    child = case != 'root'
    key = 'child' if child else 'root'
    metadata = {'display': data['child']} if child else {
        'team': data['team'], 'display': data['display'], 'origin': 'trunk_start', 'session_known': False}
    start = dict(key=key, session=data['child_session'] if child else data['session'], branch=key,
                 mode='new', generation=0, launcher='root' if child else None, origin=None,
                 destination='remote' if case == 'deny' else 'local', metadata=metadata)
    return dict(start=start, turn=key + '-turn', input=dict(id=key + '-input', body=data['input']), tools=[])


def projection(data, child):
    # Independent host oracle; no XML is supplied in the opening job.
    from obs_agent.lineage import agent_name_for_lineage, build_obs_bootstrap_xml, format_root_display_name
    team = data['team']
    names = [data['display'], data['child']] if child else [data['display']]
    return build_obs_bootstrap_xml(
        lineage=names, origin='agent_task_fresh' if child else 'trunk_start', is_fork=False,
        session_id=None, root_team_key=team, agent_name=agent_name_for_lineage(names, team_key=team),
        parent_agent_name=team if child else None,
        parent_display_name=format_root_display_name(team, names[0]) if child else None)


def line(pipe):
    raw = pipe.readline((1 << 20) + 1)
    require(raw.endswith(b'\n') and len(raw) <= (1 << 20), 'missing or oversized line')
    return raw, json.loads(raw)


def wire(value):
    return json.dumps(value, separators=(',', ':')).encode() + b'\n'


def exchange(folder, case, data, target, model):
    bare = case == 'extract'
    profile = 'once' if bare else 'enrolled'
    job = opening(case, data)
    key = job['key'] if bare else job['start']['key']
    store = folder / 'store'
    store.mkdir(mode=0o700, exist_ok=case in ('deny', 'child', 'duplicate'))
    before = journal(folder)
    require(len(before) == {'extract': 0, 'root': 0, 'deny': 6, 'child': 6, 'duplicate': 12}[case],
            'unexpected test chronology')
    env = dict(PATH='/usr/bin:/bin', LANG='C.UTF-8', HOME=str(folder), TMPDIR=str(folder), SLICE_SYNC='1')
    args = [target['path'], 'exchange', 'store', profile]
    with subprocess.Popen(args, cwd=folder, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                          stderr=subprocess.PIPE) as proc:
        try:
            record = dict(case=case, **witness(proc.pid, target))
            proc.stdin.write(b'!' + wire(job))
            proc.stdin.flush()
            raw, first = line(proc.stdout)
            if case in ('deny', 'duplicate'):
                require('status' in first, 'unexpected outbound request')
                result = first
            else:
                pending = journal(folder)
                require(pending[:len(before)] == before and len(pending) == len(before) + 3,
                        'request before exactly one committed attempt')
                opened, consumed, requested = pending[-3:]
                require(all(g['key'] == key for g in pending[-3:]) and opened['fact']['kind'] == 'opened'
                        and opened['fact']['catalogue'] == [] and 'source' not in opened['fact']['job'],
                        'preloaded answer or tools')
                content = data['input']
                if not bare:
                    require(opened['fact']['job'] == job, 'opening job changed')
                    record.update(check_binding(pending, key, content))
                    require(record['packet'] == projection(data, case == 'child'), 'host projection mismatch')
                    content = record['packet'] + '\n\n' + content
                require(consumed['fact'] == dict(kind='input', body=content), 'input drift')
                correlation = first['correlation']
                require(re.fullmatch('[a-f0-9]{64}', correlation) and first == dict(
                    type='request', version=1, attempt=1, correlation=correlation, start_key=key,
                    turn='one' if bare else job['turn'], frames=[dict(role='user', body=content)], tools=[]),
                    'undeclared or incorrect model input')
                require(requested['fact'] == dict(kind='requested', attempt=1, correlation=correlation,
                        wire=raw.decode()) and proc.poll() is None, 'attempt not bound to live request')
                # INVARIANT(side-effects): never resubmit a request if the lane loses a response.
                # Doc: vault:Projects/Personal Projects/OBS Platform/CLI Runtime/Components/Protocol Capture#Scenarios
                answer, trace = provider(model, [{'role': f['role'], 'content': f['body']} for f in first['frames']])
                reply = wire(dict(type='response', correlation=correlation, text=answer))
                record.update(provider=trace, correlation=correlation, request_sha256=sha(raw), response_sha256=sha(reply))
                proc.stdin.write(reply)
                proc.stdin.flush()
                _, result = line(proc.stdout)
            proc.stdin.close()
            rc = proc.wait(timeout=10)
            require(not proc.stdout.read(1), 'unexpected second model request or result')
            events = [json.loads(row) for row in proc.stderr.read(65537).splitlines()]
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=5)
    groups = journal(folder)
    if case in ('deny', 'duplicate'):
        require(groups == before and not events, 'refusal or replay wrote state')
        if case == 'deny':
            require(rc == 2 and result == dict(status='held', reason='start_refused'), 'missing refusal')
            return dict(record, **result)
        record.update(check_binding(groups, key, data['input']))
        answer = groups[-2]['fact']['response']['text']
    else:
        require(groups[:-3] == pending, 'history changed while replying')
        response = dict(text=answer, calls=[])
        require([g['fact'] for g in groups[-3:]] == [
            dict(kind='received', correlation=correlation, wire=reply.decode(), response=response),
            dict(kind='planned', response=response, slots=[]), dict(kind='closed', status='complete', results=[])],
            'reply or result changed before commit')
        if bare:
            require(all(g['changes'] == dict(records=[], invocations=[]) for g in groups), 'implicit hook installed')
        require(events == [dict(event='commit', key=key, seq=g['seq'], phase=g['fact']['kind'],
                                digest=sha((store / f"{g['seq']:020}.jsonl").read_bytes())) for g in groups[-6:]],
                'unobserved commit or unexpected tool activity')
    seq, digest = json.loads((store / 'HEAD').read_bytes())
    require(rc == 0 and result == dict(status='complete', key=key, generation=1, replay=case == 'duplicate',
            cut=dict(branch='once' if bare else key, seq=seq, digest=digest), results=[], text=answer),
            'terminal answer, cut or replay mismatch')
    require(date.fromisoformat(answer).isoformat() == answer, 'not a canonical date')
    return dict(record, generation=result['generation'], answer=result['text'], replay=result['replay'], head=digest)


def deadline(*_):
    raise TimeoutError('dispatch exchange deadline')


def main():
    _, location, case = sys.argv
    require(case in ('extract', 'root', 'deny', 'child', 'duplicate'), 'unknown case')
    lane = Path(location).resolve(strict=True)
    target, model = fixture(lane)
    folder = lane / 'state/dispatch-140'
    data = json.loads((folder / 'proposal.json').read_bytes())
    require(re.fullmatch(r'Dispatch [a-f0-9]{8}', data['display']) and re.fullmatch(r'Reader [a-f0-9]{8}', data['child'])
            and re.fullmatch(r'\d{4}(?:-\d\d){4}-dispatch-[a-f0-9]{8}', data['team'])
            and re.fullmatch(r'The appointment is \d\d [A-Za-z]+ \d{4}\. Reply with its ISO date YYYY-MM-DD only\.',
                             data['input']), 'not synthetic test data')
    signal.signal(signal.SIGALRM, deadline)
    signal.alarm(140)
    if case == 'extract':
        # The protocol still commits an attempt. Keep this caller's store only in lane RAM.
        require(any(row.split()[1:3] == ['/dev/shm', 'tmpfs'] for row in Path('/proc/mounts').read_text().splitlines()),
                'missing volatile store')
        with tempfile.TemporaryDirectory(dir='/dev/shm') as tmp:
            record = exchange(Path(tmp), case, data, target, model)
        require(not Path(tmp).exists() and not (folder / 'store').exists(), 'extractor left a persistent session')
        record['store'] = 'tmpfs-discarded'
    else:
        record = exchange(folder, case, data, target, model)
    if case == 'child':
        with (folder / 'result.txt').open('x') as out:
            out.write(record['answer'] + '\n')
    with (folder / f'{case}.json').open('x') as out:
        json.dump(record, out)


if __name__ == '__main__':
    main()
