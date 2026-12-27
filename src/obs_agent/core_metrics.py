"""Opt-in, content-free rollout measurements (obs-137.11).

The caller opts in by calling begin; OBS_CORE_METRICS_PATH overrides the private
ledger beside OBS's state database. Never use these records
for request reconstruction or cache decisions: timestamps and transcript usage
are observations, not evidence that the provider billed them. Only numeric
usage and model identifiers leave the transcript reader. A process killed after
begin has a durable, unmatched begin; it must not be counted as success.

begin/finish perform disk I/O: callers must run them outside the event loop.
wait/progress measure only waits visibly reported by the runner, not queue time.
A session change within a turn is deliberately unmeasured rather than guessing
which of a copied transcript's rows were billed. For a fresh session every
measured assistant row must name that session; copied histories name their origin.
"""
from __future__ import annotations

import fcntl
import json
import logging
import os
import time
import uuid
from pathlib import Path

log = logging.getLogger(__name__)


def _append(path: str, record: dict) -> None:
    data = (json.dumps(record, separators=(',', ':'), allow_nan=False) + '\n').encode()
    fd = os.open(path, os.O_CREAT | os.O_WRONLY | os.O_APPEND | os.O_CLOEXEC, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        n = os.write(fd, data)
        if n != len(data):
            raise OSError('short metrics write')
        os.fsync(fd)
    finally:
        os.close(fd)


def _session_path(state, session):
    if not session:
        return None
    from obs_agent.context_jsonl import find_session_jsonl
    return find_session_jsonl(session_id=session, cwd=Path(state.session_manager.config.vault_path))


def _usage(path: Path, start: int, end: int, fresh_session: str | None = None) -> tuple[list[dict], str | None]:
    """Return only usage fields. Duplicate streamed assistant blocks count once.

    Previous rows supply adjusted-cache context; historical rows are never
    included in the turn cost. Incomplete lines and partial/missing usage make
    the turn unmeasured, not zero. A core receipt precedes its projection in
    one committed batch; provider message ids can repeat across paid retries.
    """
    messages = {}
    receipts = set()
    names = ('input_tokens', 'cache_read_input_tokens', 'cache_creation_input_tokens', 'output_tokens')
    with path.open('rb') as f:
        while f.tell() < end:
            pos = f.tell()
            line = f.readline()
            if not line.startswith(b'{') or not line.endswith(b'\n') or f.tell() > end:
                raise ValueError('incomplete transcript row')
            row = json.loads(line)
            kind = row.get('type')
            if kind not in ('assistant', 'obs-attempt', 'obs-usage'):
                continue
            rid = row.get('requestId')
            if kind in ('obs-attempt', 'obs-usage'):
                if not rid or not row.get('sessionId'):
                    raise ValueError('unidentified usage receipt')
                receipts.add(rid)
                if row['sessionId'] != (fresh_session or path.stem):
                    continue  # copied history, not a call in this session
                if kind == 'obs-attempt':
                    # No assistant projection or later retry can settle this id.
                    messages.setdefault(rid, {'pos': pos, 'model': (row.get('message') or {}).get('model'),
                                              **dict.fromkeys(names)})
                    continue
            elif rid in receipts:
                continue
            message = row.get('message') or {}
            usage = message.get('usage')
            mid = rid or message.get('id')
            if not isinstance(usage, dict) or not mid:
                continue
            if fresh_session and row.get('sessionId') != fresh_session:
                raise ValueError('fresh transcript contains unowned or unidentified usage')
            if kind == 'obs-usage' and usage.get('input_tokens') is None and 'total_input_tokens' in usage:
                usage['input_tokens'] = usage['total_input_tokens'] - (usage.get('cache_creation_input_tokens') or 0)
            # Native Responses omits cache writes: absent means the uncached
            # input field already includes them. A provisional GPT row can be
            # incomplete; validate only after the final row has replaced it.
            if (message.get('model') or '').startswith('gpt-'):
                usage.setdefault('cache_creation_input_tokens', 0)
            first = messages[mid]['pos'] if mid in messages else pos
            messages[mid] = {'pos': first, 'model': message.get('model'), **{k: usage.get(k) for k in names}}
    requests = list(messages.values())
    if not requests or not any(r['pos'] >= start for r in requests):
        return [], 'no usage rows'
    incomplete = False
    for r in requests:
        for k in names:
            if k == 'cache_read_input_tokens' and r[k] is None and (r['model'] or '').startswith('gpt-'):
                continue
            if r[k] is None:
                incomplete |= r['pos'] >= start
                r['partial'] = True
            elif type(r[k]) is not int or r[k] < 0:
                raise ValueError('invalid usage')
    baseline_candidates = [r['cache_read_input_tokens'] for r in requests[1:] if r['cache_read_input_tokens']]
    baseline = min(baseline_candidates) if baseline_candidates else 0
    out = []
    for i, r in enumerate(requests):
        if r['pos'] < start:
            continue
        adjusted = hit = None
        if i and all(not x.get('partial') and x['cache_read_input_tokens'] is not None for x in requests[i-1:i+1]):
            prev = requests[i - 1]
            denom = prev['input_tokens'] + prev['cache_read_input_tokens'] + prev['cache_creation_input_tokens'] - baseline
            if denom > 0 and prev['model'] == r['model']:
                read = r['cache_read_input_tokens'] - baseline
                adjusted = read / denom
                # jsonl-analysis/cache_hit.py: rates can be negative or >1.
                # Compare HIT frequencies, not the unbounded raw ratios.
                hit = adjusted >= .95 or (abs(denom - read) < 2000 and adjusted >= .5)
        measured = {k: r[k] for k in ('model', *names)}
        if r['cache_read_input_tokens'] is None and r['input_tokens'] is not None and r['cache_creation_input_tokens'] is not None:
            # Native Responses supplies the total less any known writes here,
            # not a measured count of uncached tokens.
            measured['total_input_tokens'] = r['input_tokens'] + r['cache_creation_input_tokens']
            measured['input_tokens'] = None
        out.append(measured | {'adjusted_cache': adjusted, 'adjusted_cache_hit': hit})
    if incomplete:
        return out, 'missing usage counters'
    missing = any(r['cache_read_input_tokens'] is None for r in out)
    return out, 'missing cache detail' if missing else None


class Tracker:
    def __init__(self, path, state, core):
        self.path = path
        self.turn = uuid.uuid4().hex
        self.core = bool(core)
        self.started = time.time()
        self.session = getattr(state, 'session_id', None)
        self.start_size = 0
        self.identity = None
        self.waited = 0.0
        self.wait_since = None
        if not path:
            return
        try:
            source = _session_path(state, self.session)
            if source and source.exists():
                st = source.stat()
                self.identity = (st.st_dev, st.st_ino)
                self.start_size = st.st_size
            from obs_agent.config import resolve_model_context
            intended = resolve_model_context(state.session_manager.effective_model).model
            _append(path, {'kind': 'begin', 'turn_id': self.turn, 'started_at': self.started,
                           'runtime': 'core' if self.core else 'today', 'session_id': self.session,
                           'intended_model': intended})
        except Exception as exc:
            log.warning('rollout metrics begin failed: %s', type(exc).__name__)
            self.path = None

    def wait(self):
        if self.path and self.wait_since is None:
            self.wait_since = time.monotonic()

    def progress(self):
        if self.wait_since is not None:
            self.waited += max(0.0, time.monotonic() - self.wait_since)
            self.wait_since = None

    def finish(self, state, status):
        if not self.path:
            return
        self.progress()
        end = time.time()
        session = getattr(state, 'session_id', None)
        requests, reason = [], None
        manager = state.session_manager
        model = getattr(manager, '_built_model', None)
        try:
            if self.session and self.session != session:
                raise ValueError('session changed')
            source = _session_path(state, session)
            if not source or not source.exists():
                raise ValueError('no transcript')
            st = source.stat()
            if self.identity and self.identity != (st.st_dev, st.st_ino):
                raise ValueError('transcript replaced')
            if st.st_size < self.start_size:
                raise ValueError('transcript shortened')
            requests, reason = _usage(source, self.start_size, st.st_size,
                                      fresh_session=session if self.session is None else None)
            models = {r['model'] for r in requests if r['model']}
            if len(models) == 1:
                model = next(iter(models))
            elif len(models) > 1:
                reason = 'multiple models'
        except Exception as exc:
            reason = str(exc) if isinstance(exc, ValueError) else type(exc).__name__
        try:
            _append(self.path, {'kind': 'end', 'turn_id': self.turn, 'ended_at': end,
                                'session_id': session, 'model': model, 'status': status,
                                'visible_wait_seconds': self.waited, 'requests': requests,
                                'usage_unknown': reason})
        except Exception as exc:
            log.warning('rollout metrics finish failed: %s', type(exc).__name__)


def begin(state, core: bool) -> Tracker:
    path = os.environ.get('OBS_CORE_METRICS_PATH')
    if not path:
        path = str(Path(state.session_manager.config.telegram_state_db_path).parent / 'core-metrics.jsonl')
    return Tracker(path, state, core)
