#!/usr/bin/env python3
"""Synthetic HTTP boundary replay; pass --proxy to run the same cases against the base."""

import argparse
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import importlib.util
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))

from obs_agent import spark_night as night, turn_priority

ROUTE_HEADER = 'x-obs-spark-route-key'
PI_KEY, ROOT_KEY = '2' * 32, '3' * 32
SID = dict(zip(('pi-live', 'pi-launch', 'other', 'conflict', 'unknown',
                'check-ins-root', 'check-ins-child', 'check-ins-stale', 'check-ins-wrong-route'),
               (f'{i:08x}' for i in range(1, 10))))


class Upstream(BaseHTTPRequestHandler):
    seen = []
    private_header_forwarded = False
    accepted = {p: threading.Event() for p in ('/v1/messages', '/v1/chat/completions')}
    cancelled = {p: threading.Event() for p in accepted}
    root_accepted = threading.Event()
    root_release = threading.Event()

    def do_POST(self):
        data = json.loads(self.rfile.read(int(self.headers['content-length'])))
        self.seen.append(data)
        if ROUTE_HEADER in self.headers or turn_priority.HEADER in self.headers:
            type(self).private_header_forwarded = True
        if data.get('max_tokens') == 2:
            self.connection.settimeout(4)
            self.accepted[self.path].set()
            try:
                if not self.connection.recv(1):
                    self.cancelled[self.path].set()
            except TimeoutError:
                pass
            return
        if data.get('max_tokens') == 3:
            self.root_accepted.set()
            if not self.root_release.wait(4):
                return
        reply = b'{"usage":{"input_tokens":1,"output_tokens":1}}'
        self.send_response(200)
        self.send_header('Content-Length', str(len(reply)))
        self.end_headers()
        self.wfile.write(reply)

    def log_message(self, *_):
        pass


def serve(server):
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server.server_port


def call(port, session_id='', max_tokens=1, model='glm[200k]', path='/v1/messages', key='', role_key=''):
    body = {'model': model, 'max_tokens': max_tokens,
            'messages': [{'role': 'user', 'content': 'fixture only'}],
            'metadata': {'user_id': 'fixture_session_' + SID.get(session_id, '')}}
    headers = {'Content-Type': 'application/json', 'Authorization': 'Bearer fixture'}
    if key:
        headers[turn_priority.HEADER] = key
    if role_key:
        headers[ROUTE_HEADER] = role_key
    request = Request(f'http://127.0.0.1:{port}{path}', method='POST',
                      data=json.dumps(body).encode(), headers=headers)
    try:
        with urlopen(request, timeout=6) as reply:
            reply.read()
            return reply.status
    except HTTPError as exc:
        return exc.code


def run(proxy_path):
    exits = []

    def check(name, passed):
        print(('PASS' if passed else 'FAIL') + ' ' + name, flush=True)
        exits.append(not passed)

    with tempfile.TemporaryDirectory() as loc, ThreadingHTTPServer(('127.0.0.1', 0), Upstream) as upstream:
        os.environ['CACHE_PROXY_LOG_DIR'] = loc
        os.environ['CACHE_PROXY_SAVE_BODIES'] = '0'
        os.environ['OBS_LOCAL_LLM_AUTH_TOKEN'] = 'fixture'
        os.environ['OBS_LOCAL_LIVENESS_FILE'] = str(Path(loc, 'missing-watchdog-verdict.json'))
        os.environ['OBS_LOCAL_LLM_BASE_URL'] = f'http://127.0.0.1:{serve(upstream)}'
        spec = importlib.util.spec_from_file_location('proxy_fixture', proxy_path)
        proxy = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(proxy)
        proxy.LOCAL_KEEPALIVE_SECONDS = .05
        proof = Path(loc, 'proof')
        marker = proof / '2026-12-14' / 'night.json'
        marker.parent.mkdir(parents=True)
        enable = Path(loc, 'enabled')
        enable.touch()
        clock = datetime(2026, 12, 15, 0, 29, 59, tzinfo=timezone.utc)
        read_phase = night.phase
        set_role = getattr(turn_priority, 'set_spark_route_role', lambda *_: None)
        # The previous code sees no current route/session projection at first query.
        with patch.object(night, 'phase', lambda: read_phase(clock, enable=enable, proof=proof)), \
             patch.object(night, 'session_team', return_value=None), \
             patch.object(night, 'checkins_root', return_value=False, create=True), \
             patch.object(turn_priority, 'STATE_DIR', Path(loc, 'turn-keys')), \
             proxy.ThreadedHTTPServer(('127.0.0.1', 0), proxy.ProxyHandler) as server:
            port = serve(server)
            set_role(PI_KEY, 'pi')
            set_role(ROOT_KEY, 'check-ins-root')
            check('before drain forwards with existing priority', call(port, 'other') == 200 and
                  Upstream.seen[-1]['priority'] == 'background')
            # Start slow calls on both API shapes, then cross the drain boundary.
            result = {}
            readers = {
                path: threading.Thread(target=lambda p=path: result.update({p: call(port, 'other', 2, path=p)}))
                for path in Upstream.accepted
            }
            for reader in readers.values():
                reader.start()
            check('both fixture upstream calls started', all(ev.wait(2) for ev in Upstream.accepted.values()))
            clock = clock.replace(minute=30, second=0)
            before = len(Upstream.seen)
            check('drain rejects new non-PI without upstream access',
                  call(port, 'other') == 403 and len(Upstream.seen) == before)
            check('drain still serves PI with its existing priority', call(port, 'pi-live', role_key=PI_KEY) == 200 and
                  Upstream.seen[-1]['priority'] == 'background')
            baseline = dict(Upstream.seen[-1])
            check('drain serves only the exact Check-ins root at background',
                  call(port, 'check-ins-root', role_key=ROOT_KEY) == 200 and Upstream.seen[-1]['priority'] == 'background')
            root_reader = threading.Thread(target=lambda: result.update(root=call(port, 'check-ins-root', 3, role_key=ROOT_KEY)))
            root_reader.start()
            check('Check-ins root began before cutoff', Upstream.root_accepted.wait(2))
            clock = clock.replace(minute=55)
            for path, ev in Upstream.cancelled.items():
                check(f'cutoff disconnects accepted non-PI {path}', ev.wait(3))
                readers[path].join(7)
                check(f'cutoff reports refusal to uncommitted {path} caller', result.get(path) == 403)
            Upstream.root_release.set()
            root_reader.join(7)
            check('ongoing Check-ins root survives cutoff', result.get('root') == 200)
            clock = clock.replace(hour=1, minute=0)
            check('Check-ins root stays background when PI is foreground',
                  call(port, 'check-ins-root', role_key=ROOT_KEY) == 200 and Upstream.seen[-1]['priority'] == 'background')
            before = len(Upstream.seen)
            check('Check-ins child, stale session and wrong route are refused',
                  all(call(port, sid) == 403 for sid in ('check-ins-child', 'check-ins-stale', 'check-ins-wrong-route'))
                  and len(Upstream.seen) == before)
            check('PI reservation denies unknown and conflicting IDs',
                  all(call(port, sid) == 403 for sid in ('', 'unknown', 'conflict')) and
                  len(Upstream.seen) == before)
            check('PI launch and fallback IDs get foreground before any session projection',
                  all(call(port, sid, role_key=PI_KEY) == 200 and Upstream.seen[-1]['priority'] == 'foreground'
                      for sid in ('pi-launch', 'unknown', '')))
            check('a request body claiming the PI session without a live capability is refused',
                  call(port, 'pi-live') == 403 and call(port, 'pi-live', role_key='pi') == 403)
            check('reservation leaves the normalized PI body unchanged except priority',
                  call(port, 'pi-live', role_key=PI_KEY) == 200 and Upstream.seen[-1] == {**baseline, 'priority': 'foreground'})
            before = len(Upstream.seen)
            check('authenticated Spark OpenAI-style POST cannot bypass reservation',
                  call(port, path='/v1/chat/completions') == 403 and len(Upstream.seen) == before)
            key = 'f' * 32
            turn_priority.set_foreground(key, True)
            try:
                check('live owner-turn capability permits one turn at background priority',
                      call(port, 'other', key=key) == 200 and Upstream.seen[-1]['priority'] == 'background')
                check('route and human capabilities cannot be exchanged',
                      call(port, 'other', role_key=key) == 403 and call(port, 'other', key=PI_KEY) == 403)
            finally:
                turn_priority.set_foreground(key, False)
            check('a revoked owner-turn capability cannot bypass the reservation',
                  call(port, 'other', key=key) == 403)
            check('RTX 3090 unchanged', call(port, 'other', model='qwen-27b') == 200 and
                  'priority' not in Upstream.seen[-1])
            set_role(ROOT_KEY, None)
            check('revoked Check-ins route role cannot admit another call',
                  call(port, 'check-ins-root', role_key=ROOT_KEY) == 403)
            set_role(PI_KEY, None)
            check('revoked PI role cannot admit another call', call(port, 'pi-live', role_key=PI_KEY) == 403)
            check('private turn and route capabilities never reached upstream', not Upstream.private_header_forwarded)
            with patch.object(night, 'phase', side_effect=OSError()):
                check('policy failure passes as before', call(port, 'other') == 200 and
                      Upstream.seen[-1]['priority'] == 'background')
            def health():
                with urlopen(f'http://127.0.0.1:{port}/health', timeout=3) as reply:
                    return json.load(reply)

            set_role(ROOT_KEY, 'check-ins-root')
            Upstream.root_accepted.clear()
            Upstream.root_release.clear()
            pending_root = threading.Thread(target=lambda: result.update(
                pending_root=call(port, 'check-ins-root', 3, role_key=ROOT_KEY)))
            pending_root.start()
            check('PI-phase health and denial verified with an admitted root call in flight',
                  Upstream.root_accepted.wait(2) and health()['spark_pi_night'] == 'pi' and call(port, 'other') == 403)
            before_disarm = health()
            control = Path(loc, 'unrelated-work')
            control.touch()
            night.disarm(enable=enable)
            after_disarm = health()
            check('one unlink changes only the marker and exposes phase off on the same socket',
                  not enable.exists() and control.exists() and after_disarm['spark_pi_night'] == 'off' and
                  before_disarm['source_sha256'] == after_disarm['source_sha256'] and pending_root.is_alive())
            check('disarm reopens both ordinary wire protocols without restarting the proxy',
                  call(port, 'other') == 200 and call(port, path='/v1/chat/completions') == 200)
            Upstream.root_release.set()
            pending_root.join(5)
            check('root work admitted before disarm completed on its existing connection', result.get('pending_root') == 200)
            enable.touch()
            marker.touch()
            check('existence of current proof releases reservation', call(port, 'other') == 200 and
                  Upstream.seen[-1]['priority'] == 'background')
            marker.unlink()
            clock = clock.replace(hour=7)
            check('08:00 Warsaw ends reservation even without proof', call(port, 'other') == 200)
            server.shutdown()
        check('summer Warsaw 01:30 drain', read_phase(datetime(2026, 6, 15, 23, 30, tzinfo=timezone.utc),
                                                     enable=enable, proof=proof) == 'drain')
        check('DST fallback covers both occurrences of Warsaw 02:30',
              all(read_phase(datetime(2026, 10, 25, hour, 30, tzinfo=timezone.utc),
                             enable=enable, proof=proof) == 'pi' for hour in (0, 1)))
        upstream.shutdown()
    return int(any(exits))


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--proxy', type=Path, default=Path(__file__).resolve().parents[1] / 'src/cache_proxy.py')
    sys.exit(run(parser.parse_args().proxy))
