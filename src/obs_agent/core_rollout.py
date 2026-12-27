"""An optional overlay on today's obs-cli pin (obs-137.11).

Only new conversations draw. Forks, copies and restarts keep both the release and
its original qualifying rule: changing the binary changes the cache prefix. A
withdrawn rule drains at an idle boundary, never while the door owns input.
No percentage under `core` ever selects a different provider or custom endpoint.
"""
from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import logging
import os
import re
import sqlite3
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

from obs_agent import cli_runtime as cli
from obs_agent.core_door import DoorClosed, is_core_binary

WITHDRAW = object()  # only a valid pin can make this decision

log = logging.getLogger(__name__)


def database(state=None):
    return cli.runtime_db_path(state).with_name('core-rollout.sqlite3')


@contextlib.contextmanager
def store(path):
    # Separate from both Telegram and the door: a fault in either must still be reportable.
    with contextlib.closing(sqlite3.connect(path, timeout=5)) as db, db:
        db.executescript('''
            CREATE TABLE IF NOT EXISTS inventory(project TEXT PRIMARY KEY, digest TEXT);
            CREATE TABLE IF NOT EXISTS misses(id TEXT PRIMARY KEY, at REAL);
            CREATE TABLE IF NOT EXISTS alarms(id INTEGER PRIMARY KEY, at REAL, reason TEXT,
                session TEXT, stop INTEGER, sent INTEGER DEFAULT 0, cleared INTEGER DEFAULT 0);
            CREATE TABLE IF NOT EXISTS previous(session TEXT PRIMARY KEY, model TEXT, at REAL, id TEXT, tokens INTEGER, cached INTEGER);
            CREATE TABLE IF NOT EXISTS returns(key TEXT, team TEXT, agent TEXT, at REAL, text TEXT, sent INTEGER DEFAULT 0,
                PRIMARY KEY(key, team, agent));
        ''')
        db.execute('BEGIN IMMEDIATE')
        yield db


def _alarm(db, reason, session, stop):
    now = time.time()
    if stop and db.execute('SELECT 1 FROM alarms WHERE stop AND NOT cleared').fetchone():
        return
    if not stop and db.execute('SELECT 1 FROM alarms WHERE reason=? AND at>?', (reason, now-3600)).fetchone():
        return
    db.execute('INSERT INTO alarms(at,reason,session,stop) VALUES(?,?,?,?)', (now, reason, session, stop))
    log.warning('Core rollout: %s session=%s stop=%s', reason, session, stop)


def alarm(path, reason, session='', *, stop=True):
    with store(path) as db:
        _alarm(db, reason, session, stop)


async def warning(state, reason, session=''):
    # A full disk must not make reporting the fault consume the input.
    try:
        await asyncio.to_thread(alarm, database(state), reason, session or '', stop=False)
    except (sqlite3.Error, OSError):
        log.exception('Core alarm storage failed: %s session=%s', reason, session)


def paused(path):
    if not path.exists():
        return False
    with store(path) as db:
        return bool(db.execute('SELECT 1 FROM alarms WHERE stop AND NOT cleared').fetchone())


def return_notice(state, key, senders, text):
    with store(database(state)) as db:
        db.executemany('INSERT OR IGNORE INTO returns(key,team,agent,at,text) VALUES(?,?,?,?,?)',
                       [(key, team, agent, time.time(), text) for team, agent in senders])


def _pending(path):
    if not path.exists():
        return []
    with contextlib.closing(sqlite3.connect(f'{path.as_uri()}?mode=ro', uri=True)) as db:
        rows = db.execute('SELECT id,at,reason,session,stop FROM alarms WHERE NOT sent ORDER BY id LIMIT 8').fetchall()
        notices = []
        if db.execute("SELECT 1 FROM sqlite_master WHERE name='returns'").fetchone():
            for n, team, agent, at, text in db.execute('SELECT rowid,team,agent,at,text FROM returns WHERE NOT sent'):
                sender = {'team': team, 'agent': agent}
                notices.append((sender, sender, -n, at, text, '', False))
    if not rows:
        return notices
    try:
        routes = json.loads(Path(os.environ.get('OBS_ALERT_ROUTES', '/workspace/runtime/state/alert-routes.json')).read_bytes())
        owners = routes.get('routes', {})
        owner = owners.get('core-rollout') or owners.get('cache-health') or routes['trunk']
        return notices + [(owner, routes['trunk'], *row) for row in rows]
    except (OSError, ValueError, KeyError, AttributeError):
        log.exception('No rollout alarm route; will retry')
        return notices


def _sent(path, n):
    with store(path) as db:
        if n < 0:
            db.execute('UPDATE returns SET sent=1 WHERE rowid=?', (-n,))
        else:
            db.execute('UPDATE alarms SET sent=1 WHERE id=?', (n,))


async def deliver(state, route_status, notify):
    # The daemon owns inbox locks. A hook process only leaves an alarm here;
    # a crash after the inbox write is harmless thanks to the delivery id.
    from obs_agent.tools import append_inbox_entry_once
    path = database(state)
    try:
        for primary, trunk, n, at, reason, session, stop in await asyncio.to_thread(_pending, path):
            summary = 'Core rollout stopped' if stop else 'Core rollout warning'
            detail = 'New conversations use the previous binary. ' if stop else ''
            text = f'{summary}: {reason}. {detail}Session: {session or "n/a"}. See Moving agents, alarm {n}.'
            if n < 0:
                summary, text = 'Message delivery notice', reason
            stamp = datetime.fromtimestamp(at, timezone.utc).isoformat()
            for owner in ([primary] if primary == trunk else [primary, trunk]):
                if not isinstance(owner, dict) or not owner.get('team') or not owner.get('agent'):
                    continue
                team, agent = owner['team'], owner['agent']
                try:
                    if not route_status(team_name=team, agent_name=agent).get('deliverable'):
                        continue
                    await append_inbox_entry_once(team, agent, {
                        'from': 'OBS', 'summary': summary, 'read': False, 'text': text, 'timestamp': stamp,
                    }, delivery_id=f'core-rollout:{at}:{n}')
                    # After restart the alarm can predate the inbox poller's wake floor.
                    # Reuse its exact fingerprint so either path can win, but not both.
                    result = await notify({'team_name': team, 'recipient': agent, 'sender': 'OBS',
                                           'summary': summary, 'content': text, '_inbox_timestamp': stamp,
                                           '_direct_send': True})
                except Exception:
                    log.exception('Could not reach core rollout alarm destination for alarm %s', n)
                    continue
                if result and result.get('delivered'):
                    await asyncio.to_thread(_sent, path, n)
                    break
            else:
                log.error('Core notice %s has no reachable destination; will retry', n)
                if n < 0:
                    await warning(state, 'cannot deliver notice to original sender')
    except Exception:
        log.exception('Could not deliver core rollout alarm; will retry')


def _rule(pin, family, agent, team, prior):
    if not isinstance(pin, dict) or set(pin) - {'release', 'routes', 'agents', 'teams', 'percentage', 'exclude_agents', 'exclude_teams'}:
        raise ValueError('unknown core pin field')
    for key in ('routes', 'agents', 'teams', 'exclude_agents', 'exclude_teams'):
        names = pin.get(key, [])
        if not isinstance(names, list) or not all(isinstance(n, str) and n.strip() for n in names):
            raise ValueError('bad core selector')
    pct = pin.get('percentage', 0)
    if (type(pct) not in (int, float) or not 0 <= pct <= 100 or not isinstance(pin.get('release'), str)
            or not re.fullmatch('[a-f0-9]{7,40}', pin['release'])):
        raise ValueError('bad core release or percentage')
    if 'routes' not in pin or not set(pin['routes']) <= {'gpt', 'claude', 'local'}:
        raise ValueError('bad family')
    if not family or family not in pin.get('routes', []) or agent in pin.get('exclude_agents', []) or team in pin.get('exclude_teams', []):
        return None
    if prior:
        # Do not let a percentage silently re-enrol a withdrawn named cohort.
        kind, _, key = prior.removeprefix('core:').partition(':')
        if kind == 'draw':
            return prior if pct else None
        return prior if kind in ('agents', 'teams') and key in pin.get(kind, []) else None
    if agent in pin.get('agents', []):
        return 'core:agents:' + agent
    if team in pin.get('teams', []):
        return 'core:teams:' + team
    if pct and cli._draw(pct):
        return 'core:draw'
    return None


def choose(sessions, canary, record, *, draining=False):
    """A busy withdrawal may keep its old assignment, never skip the guard checks."""
    from obs_agent.config import resolve_model_context
    from obs_agent.session import _is_cache_proxy_url
    from obs_agent.cache_proxy_lifecycle import should_use_proxy
    config = sessions.config
    state = config.telegram_state_db_path
    path = database(state)
    sid = sessions.session_id
    env = sessions.sdk_env_overrides
    agent = env.get('CLAUDE_CODE_AGENT_NAME', '').strip()
    team = env.get('CLAUDE_CODE_TEAM_NAME', '').strip()
    prior = record.assignment if record and (record.assignment or '').startswith('core:') else None
    sessions.core_compare = bool(canary.core or prior)
    sessions.core_assignment = prior
    if sid and not prior:  # no cold draws, including forks of today's chats
        return None
    reason = 'core pin unavailable or invalid'
    try:
        if canary.state != 'valid' or is_core_binary(canary.cli_path):
            raise ValueError(reason)
        family = resolve_model_context(sessions.effective_model).model.split('-', 1)[0]
        if prior and family not in ('gpt', 'claude', 'local'):
            raise ValueError('unknown model family')
        rule = prior if draining else None
        if not draining and canary.core is not None:
            rule = _rule(canary.core, family, agent, team, prior)
        if not rule:
            return WITHDRAW if prior else None
        if not prior and paused(path):
            return None
        reason = 'core proxy or model route unavailable'
        base = env.get('ANTHROPIC_BASE_URL')
        if (any(k in env for k in ('CLAUDE_CODE_OAUTH_TOKEN_FILE_DESCRIPTOR', 'OBS_CLI_PROXY_BASE_URL', 'OBS_CORE_ADDRESS'))
                or (base and not _is_cache_proxy_url(base, config.cache_proxy_port))
                or not should_use_proxy(cache_proxy_enabled=config.cache_proxy_enabled)):
            raise ValueError(reason)
        from obs_agent import update_table
        reason = 'core needs durable Telegram intake; check the update table mode'
        if not update_table.configured():
            raise ValueError(reason)
        reason = 'core release or capability probe unavailable'
        binary = record.cli_path if prior else str(Path(cli.RELEASES_ROOT) / ('core-' + canary.core['release']) / 'obs-cli')
        if not binary or not cli.is_release_path(binary) or not is_core_binary(binary) or not os.access(binary, os.X_OK):
            raise ValueError('core release unavailable')
        import subprocess
        from obs_agent.core_guards import ready
        folder = Path(binary).parent
        if folder.is_symlink() or Path(binary).is_symlink():
            raise ValueError('release must be pinned, not a symlink')
        probe = subprocess.run([binary, '--obs-capabilities'], timeout=5, stdin=subprocess.DEVNULL,
                               stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, check=True)
        required = {b'obs-settings-guards-v1', b'obs-protected-edits-v1', b'responses-v1'}
        if not required <= set(probe.stdout.split()):
            raise ValueError('required capabilities missing')
        reason = 'required guard unavailable'
        settings = config.vault_path / '.claude/settings.json'
        snapshot = settings.read_bytes()
        ok, why = ready(folder / 'hooks', settings, folder / 'programs/guards.py',
                        user_hooks=sessions.user_hooks, sdk_env=env, running=bool(prior))
        if not ok:
            log.error('Guard preflight failed: %s', why)
            raise ValueError(reason)
        if settings.read_bytes() != snapshot:
            raise ValueError('settings changed during guard preflight')
        if why.startswith('last-good:'):
            alarm(path, 'unknown settings event; retaining the last valid guards', sid or '', stop=False)
            digest = why.removeprefix('last-good:')
        else:
            digest = hashlib.sha256(json.dumps(json.loads(snapshot)['hooks'], sort_keys=True).encode()).hexdigest()
        reason = 'cannot record core guard inventory or binary'
        with store(path) as db:
            previous = db.execute('SELECT digest FROM inventory WHERE project=?', (str(settings),)).fetchone()
            if previous and previous[0] != digest:
                _alarm(db, 'settings hook inventory changed', sid or '', False)
            db.execute('INSERT OR REPLACE INTO inventory VALUES(?,?)', (str(settings), digest))
        sessions.core_guard_inventory = digest
        if not cli.mark_used(binary, state):
            raise ValueError('cannot persist core binary')
    except Exception as exc:
        log.warning('Core admission failed: %s', type(exc).__name__)
        try:
            alarm(path, reason, sid or '', stop=False)
        except (sqlite3.Error, OSError):
            log.exception('Could not persist core alarm: %s', reason)
        if prior:
            raise DoorClosed(f'{reason}; input retained') from exc
        return None
    sessions.core_assignment = rule
    if prior:
        return binary
    sessions._pending_cli_runtime = cli.Selection(
        cli.runtime_id_for_path(binary, db_path=cli.runtime_db_path(state)), binary, True,
        'core rollout', rule, canary.core.get('percentage', 0), agent, team)
    return binary


def configure(sessions, options):
    cfg = sessions.config
    model = options.model.split('[', 1)[0]
    folder = Path(sessions.core).parent
    options.env.update(OBS_CORE_HOOKS=str(folder / 'hooks'),
                       OBS_CORE_GUARDS_PROGRAM=str(folder / 'programs/guards.py'),
                       OBS_CORE_MEMORY_ENABLED='0',  # piece 5 replaces checkpoint_hook.py, not a child env
                       OBS_CORE_ADDRESS='',
                       OBS_CORE_GUARDS_SETTINGS=str(cfg.vault_path / '.claude/settings.json'),
                       OBS_CORE_GUARD_INVENTORY=sessions.core_guard_inventory,
                       OBS_CORE_ROLLOUT_DB=str(database(cfg.telegram_state_db_path)),
                       OBS_CORE_RESPONSES_MODELS=model if model.startswith('gpt-') else '',
                       OBS_CLI_PROXY_BASE_URL=cfg.cli_proxy_base_url,
                       OBS_CLI_PROXY_API_KEY=cfg.cli_proxy_api_key)


def observe(path, session, rows):
    """Use actual finalized usage, not the current prompt as the denominator.

    GPT has no guaranteed hit. Count only large losses of an already warm prefix,
    never the first request, an expired cache, a cut, missing usage, or a duplicate.
    """
    with store(path) as db:
        now = time.time()
        for row in rows:
            msg = row.get('message') or {}
            usage = msg.get('usage') or {}
            if row.get('sessionId') not in (None, session):
                continue
            model, mid = msg.get('model', ''), row.get('requestId') or msg.get('id')
            if not mid or not model.startswith(('gpt-', 'claude-')):
                continue
            read = usage.get('cache_read_input_tokens')
            if read is None or usage.get('input_tokens') is None:
                if row.get('type') == 'obs-usage' or usage.get('input_tokens'):
                    _alarm(db, 'provider did not report cache reads; cache coverage incomplete', session, False)
                continue
            total = read + (usage.get('input_tokens') or 0) + (usage.get('cache_creation_input_tokens') or 0)
            at = datetime.fromisoformat(row['timestamp'].replace('Z', '+00:00')).timestamp()
            prev = db.execute('SELECT model,at,id,tokens,cached FROM previous WHERE session=?', (session,)).fetchone()
            if not total or (prev and (at < prev[1] or mid == prev[2])):
                continue
            db.execute('INSERT OR REPLACE INTO previous VALUES(?,?,?,?,?,?)', (session, model, at, mid, total, read))
            from obs_agent.cache_readiness import DEFAULT_TTLS
            window = DEFAULT_TTLS['gpt'] if model.startswith('gpt-') else 270 if 'haiku' in model else 3300
            if not prev or prev[0] != model or at-prev[1] >= window or not now-3600 < at <= now+5:
                continue
            known = prev[3]
            # Even a short prefix is demonstrably cacheable once the provider has read it.
            lost_warm_prefix = prev[4] > 0 and (read == 0 or prev[4] - read > max(1024, .05 * prev[4]))
            if total < .9 * known or (not lost_warm_prefix and known-read <= max(10000, .05 * known)):
                continue
            db.execute('INSERT OR IGNORE INTO misses VALUES(?,?)', (mid, at))
            if db.execute('SELECT count(*) FROM misses WHERE at>?', (now-3600,)).fetchone()[0] >= 3:
                _alarm(db, 'three warm cache failures within one hour', session, True)


class Watch:
    """Follow the same durable rows as the UI; do not infer delivery from an SDK write."""

    def __init__(self, sessions):
        self.path = database(sessions.config.telegram_state_db_path)
        self.seen = set()
        self.waiting = False
        self.since = time.monotonic()
        self.reported = False
        self.calls = set()  # OBS's own tools that take long; the core says so once and waits

    def rows(self, home, agent, standing, batch):
        usage, metered = {}, set()
        for file, _, row in batch:
            kind = row.get('type')
            if kind == 'user':
                self.seen.add(row.get('uuid'))
                content = (row.get('message') or {}).get('content')
                self.calls -= {b.get('tool_use_id') for b in content if isinstance(b, dict)} if isinstance(content, list) else set()
            if kind == 'obs-state' and row.get('call'):
                self.calls.add(row['call'])
            if kind == 'obs-tool-child' and row.get('status') != 'started':
                self.calls.discard(row.get('id'))
            if kind == 'obs-turn':
                self.calls.clear()
            if kind == 'obs-usage':
                metered.add(row['requestId'])
            if kind == 'obs-usage' or (kind == 'assistant' and row.get('requestId') not in metered):
                usage.setdefault(Path(file).stem, []).append(row)
            if kind == 'obs-hook':
                for check in row.get('asked', []):
                    if check.get('hook') == 'obs-settings-guards' and check.get('note'):
                        reason = ('settings hook inventory changed' if check['note'] == 'settings hook inventory changed'
                                  else 'settings guard reported a fault; inspect the pinned hooks')
                        alarm(self.path, reason, Path(file).stem, stop=False)
            if kind == 'obs-alert':
                alarm(self.path, 'core hook reported a fault' if row.get('hook') else
                      'a tool of OBS is far past its time' if row.get('call') else
                      'the provider refuses every request of an agent; input kept' if row.get('affected') else
                      'core reported a fault', Path(file).stem, stop=False)
            if kind in ('obs-state', 'obs-tool', 'obs-tool-child', 'user', 'assistant', 'obs-request', 'obs-turn'):
                self.waiting = row.get('state') == 'waiting' and bool(row.get('why'))
                self.since = time.monotonic()
        for session, rows in usage.items():
            observe(self.path, session, rows)
        # The file precedes read=1. A resumed observer may start *after* the
        # input, so recheck the original chain before reporting a missing row.
        missing = {e['id'] for e in standing.ended if e['read'] and e['goes'] != 'work'
                   and e['how'] != 'dropped'} - self.seen
        self.verify(home, agent, standing.path, missing)

    def finish(self, door, agent, path, accepted):
        # An input can vanish without a terminal receipt. A retry already shown
        # before this run, a deliberate hook refusal or a stopped, unread input
        # still has to be accounted for. A stopped input stays for the next turn.
        missing = accepted - self.seen
        if not missing:
            return
        def deferred(db):
            return {mid for mid in missing if db.execute(
                "SELECT 1 FROM message WHERE agent=? AND id=? AND state='over' AND "
                "((read=0 AND how='stopped' AND content IS NOT NULL) OR how='dropped')",
                (agent, mid)).fetchone()}
        self.verify(door.home, agent, path, missing - door.step(deferred, write=False))

    def verify(self, home, agent, path, missing):
        if missing:
            file = (home / path).with_name(agent + '.jsonl')
            visited = set()
            while missing and file.is_file() and file not in visited:
                visited.add(file)
                next_file = None
                with file.open('rb') as stream:
                    for line in stream:
                        if not line.startswith(b'{') or not line.endswith(b'\n'):
                            break
                        row = json.loads(line)
                        if row.get('type') == 'user':
                            missing.discard(row.get('uuid'))
                        elif row.get('type') == 'obs-state' and row.get('in'):
                            next_file = file.with_name(row['in'] + '.jsonl')
                if next_file is None:
                    break
                file = next_file
            if missing:
                alarm(self.path, 'accepted input has no corresponding conversation row', agent)

    def stalled(self, now, exhausted=False):
        # Longer than the core's longest silent stream timeout. A process
        # that repeatedly dies cannot still be in a visible network wait.
        # A tool that OBS runs may take longer: the core has its own alarm for it.
        silent = time.monotonic() - self.since > 960 and not (self.calls and now.runs)
        return now.open and not self.reported and not now.held and (silent or (exhausted and not now.runs))


if __name__ == '__main__':
    if sys.argv[1:] == ['alert']:
        # Never put hook-supplied text, tool arguments or credentials into the owner's inbox.
        json.load(sys.stdin)
        alarm(Path(os.environ['OBS_CORE_ROLLOUT_DB']), 'core hook reported a fault', stop=False)
    elif len(sys.argv) == 3 and sys.argv[1] == 'rearm':
        with store(database()) as db:
            if not db.execute('UPDATE alarms SET cleared=1 WHERE id=? AND stop AND sent AND NOT cleared', (int(sys.argv[2]),)).rowcount:
                sys.exit('No such delivered, outstanding stop')
            db.execute('DELETE FROM misses')
    else:
        sys.exit('usage: python -m obs_agent.core_rollout alert | rearm ALARM_NUMBER')
