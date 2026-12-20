"""Disposable lane only: deterministic Spark wire responses and bounded CLI memory samples."""
import json
import os
import re
import shutil
import sys
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path


STATE = Path('/workspace/runtime/state')
WORK = Path('/tmp/obs137')
SIZES = {'small': 2048, 'medium': 16384, 'large': 40960}
active = {}


def prepare():
    WORK.mkdir()
    seed = WORK / 'seed'
    seed.touch()
    for key, count in SIZES.items():
        root = WORK / key
        directory = root / ('d' * 180) / ('e' * 180) / ('f' * 180)
        directory.mkdir(parents=True)
        (root / 'found.needle').touch()
        for i in range(count):
            os.link(seed, directory / f'{i:06d}.txt')
    for i in range(8):
        (WORK / f'part{i}.txt').write_text((f'row{i} abcdefghijklmnopqrstuvwxyz\n') * 1536)


def prepare_parity():
    root = WORK / 'parity'
    (root / 'nested').mkdir(parents=True)
    files = [root / '.hidden.txt'] + [root / f'n{i:03}.txt' for i in range(120)]
    for path in files:
        path.write_text('fixture')
        os.utime(path, (1700000000, 1700000000))
    for size in (99, 100, 101):
        for i in range(size):
            path = root / f'n{i:03}.case{size}'
            path.touch()
            stamp = 1700000000 - i
            os.utime(path, (stamp, stamp))
    (root / 'nested' / 'only.needle').write_text('fixture')
    (root / 'filelink.txt').symlink_to(root / 'n000.txt')
    (root / 'dirlink').symlink_to(root / 'nested', target_is_directory=True)
    deep = WORK / 'lowfd'
    directories = [deep]
    for _ in range(40):
        directories.append(directories[-1] / 'd')
    directories[-1].mkdir(parents=True)
    for directory in directories:
        f = directory / 'value.needle'
        f.write_text('fixture')
        os.utime(f, (1700000000, 1700000000))


def memory():
    pids = []
    for proc in Path('/proc').glob('[0-9]*'):
        try:
            if (proc / 'comm').read_text().strip() != 'obs-cli':
                continue
            fields = (proc / 'status').read_text() + (proc / 'smaps_rollup').read_text()
            row = {k: int(v) for k, v in re.findall(r'^(VmHWM|RssAnon|Pss|SwapPss):\s+(\d+)', fields, re.M)}
            row.update(pid=int(proc.name), start=int((proc / 'stat').read_text().split()[21]))
            pids.append(row)
        except (OSError, ValueError, IndexError):
            continue
    return pids


def observe(stop, samples):
    while not stop.is_set():
        samples.extend(memory())
        stop.wait(.02)


def blocks(data):
    history = data['messages']
    body = json.dumps(history)
    last = json.dumps(history[-1]['content'])
    parity = re.search(r'PARITY_(ties|missing|filelink|dirlink|nested|lowfd|case99|case100|case101)', body)
    patterns = {'case99': '*.case99', 'case100': '*.case100', 'case101': '*.case101',
                'ties': '*.txt', 'missing': '*.missing', 'filelink': 'filelink.txt',
                'dirlink': 'dirlink/**/*.needle', 'nested': 'nested/**/*.needle', 'lowfd': '*.needle'}
    if parity and 'tool_result' in last:
        results = [b for b in history[-1]['content'] if b.get('type') == 'tool_result']
        assert len(results) == 1 and not results[0].get('is_error')
        record = {'tag': parity[1], 'content': results[0]['content'], 'rg': bool(shutil.which('rg'))}
        with (STATE/'obs138-parity.jsonl').open('a') as out:
            out.write(json.dumps(record)+'\n')
        return [{'type': 'text', 'text': 'PARITY_OK'}]
    if parity and 'PARITY_' in last:
        target = WORK/'parity'
        if parity[1] == 'lowfd':
            import resource
            target = WORK/'lowfd'
            initial, = memory()
            pid = initial['pid']
            fds = [int(p.name) for p in (Path('/proc')/str(pid)/'fd').iterdir()]
            soft, hard = resource.prlimit(pid, resource.RLIMIT_NOFILE)
            limit = max(fds) + 9
            assert limit < soft and limit <= hard
            resource.prlimit(pid, resource.RLIMIT_NOFILE, (limit, hard))
            measured, _ = resource.prlimit(pid, resource.RLIMIT_NOFILE)
            assert measured == limit
            (STATE/'obs138-lowfd.json').write_text(json.dumps({'pid': pid, 'start': initial['start'], 'max_fd_before': max(fds), 'soft': measured, 'depth': 40}))
        return [{'type': 'tool_use', 'name': 'Glob', 'id': 'toolu_'+uuid.uuid4().hex,
                 'input': {'path': str(target), 'pattern': patterns[parity[1]]}}]
    label = re.search(r'SYNTH_(small|medium|large|pair|history|replay)', body)
    if label and 'tool_result' in last and label[1] in active:
        name = label[1]
        stop, thread, samples, initial, started, count = active.pop(name)
        stop.set()
        thread.join()
        samples.extend(memory())
        initial_id = (initial['pid'], initial['start'])
        assert samples and all((s['pid'], s['start']) == initial_id for s in samples)
        expected = 'row0 abcdefghijklmnopqrstuvwxyz' if name == 'history' else 'found.needle'
        ok = last.count('tool_result') >= count and expected in last
        record = dict(label=name, count=count, success=ok, before=initial, after=samples[-1],
                      peaks={k:max(s[k] for s in samples) for k in ('Pss','RssAnon','VmHWM','SwapPss')},
                      samples=len(samples), elapsed=time.monotonic()-started, bytes=len(body), rg=bool(shutil.which('rg')))
        with (STATE/'obs137-memory.jsonl').open('a') as out:
            out.write(json.dumps(record)+'\n')
        text = 'PROBE_OK' if ok else 'BAD_RESULT'
    elif 'SYNTH_replay' in last:
        ok = all(f'row{i} abcdefghijklmnopqrstuvwxyz' in body for i in range(8))
        (STATE/'obs137-replay.json').write_text(json.dumps(dict(ok=ok, bytes=len(body), processes=memory())))
        text = 'HISTORY_OK' if ok else 'NO_HISTORY'
    elif label and 'SYNTH_' in last and label[1] not in active:
        name = label[1]
        if name == 'history':
            calls = [('Read', {'file_path':str(WORK/f'part{i}.txt')}) for i in range(8)]
        else:
            target = WORK / ('large' if name == 'pair' else name)
            calls = [('Glob', {'path':str(target), 'pattern':'**/*.needle'})]
            if name == 'pair':
                calls.append(('Glob', {'path':str(target), 'pattern':'**/found.*'}))
        before, = memory()
        samples, stop = [before], threading.Event()
        thread = threading.Thread(target=observe, args=(stop,samples), daemon=True)
        active[name] = stop,thread,samples,before,time.monotonic(),len(calls)
        thread.start()
        return [{'type':'tool_use','name':tool,'id':'toolu_'+uuid.uuid4().hex,'input':args} for tool,args in calls]
    elif 'Remember the codeword' in last:
        text = 'RECORDED'
    elif 'exact codeword' in last:
        match = re.search('Remember the codeword (L[A-F0-9]+)', body)
        text = match[1] if match else 'NO_HISTORY'
    elif 'FRESH_OK' in last:
        text = 'FRESH_OK'
    else:
        text = 'OK'
    return [{'type':'text','text':text}]


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def reply(self, body, mime='application/json'):
        self.send_response(200)
        self.send_header('Content-Type', mime)
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        self.reply(json.dumps({'data':[{'id':sys.argv[1],'context_length':1048576}]}).encode())

    def do_POST(self):
        if self.path.split('?')[0] != '/v1/messages':
            self.send_error(404)
            return
        raw = self.rfile.read(int(self.headers['Content-Length']))
        data = json.loads(raw)
        content = blocks(data)
        reason = 'tool_use' if content[0]['type']=='tool_use' else 'end_turn'
        message = dict(id='msg_'+uuid.uuid4().hex, type='message', role='assistant', model=data['model'],
                       content=[],stop_reason=None,stop_sequence=None,usage={'input_tokens':len(raw)//4,'output_tokens':1})
        if not data.get('stream'):
            self.reply(json.dumps(dict(message, content=content,stop_reason=reason)).encode())
            return
        events = [dict(type='message_start',message=message)]
        for i,item in enumerate(content):
            if item['type']=='tool_use':
                start = dict(item,input={})
                delta = dict(type='input_json_delta',partial_json=json.dumps(item['input']))
            else:
                start = dict(type='text',text='')
                delta = dict(type='text_delta',text=item['text'])
            events += [dict(type='content_block_start',index=i,content_block=start),
                       dict(type='content_block_delta',index=i,delta=delta),dict(type='content_block_stop',index=i)]
        events += [dict(type='message_delta',delta=dict(stop_reason=reason,stop_sequence=None),usage=dict(output_tokens=10)),
                   dict(type='message_stop')]
        self.reply(''.join('event: '+e['type']+'\ndata: '+json.dumps(e)+'\n\n' for e in events).encode(),'text/event-stream')


if __name__ == '__main__':
    assert (STATE/'obs137-synthetic').read_text() == 'isolated-test-only'
    if sys.argv[2] == 'measure':
        prepare()
    elif sys.argv[2] == 'parity':
        prepare_parity()
    server = ThreadingHTTPServer(('127.0.0.1',28931),Handler)
    (STATE/'obs137-ready').touch()
    server.serve_forever()
