#!/usr/bin/env python3
"""Synthetic Warsaw clock, real inbox MCP/route handler, SQLite and loopback Bot API."""
from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from functools import partial
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import sqlite3
import sys
import tempfile
from threading import Event, Thread
from types import SimpleNamespace
from urllib.parse import parse_qs

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from telegram import Bot

from obs_agent.hooks import HookState
from obs_agent.spark_morning import CHECK_INS, MorningInbox
from obs_agent.spark_night import CHECK_INS_ROOT_ROUTE, PI_RUNNER_ROUTE, phase
from obs_agent.telegram import TelegramBot, TelegramRoute
from obs_agent.tools import create_obs_tools

NOW = datetime(2026, 12, 16, 2, 0, tzinfo=timezone.utc)
DAY = '2026-12-16'
SOURCE = TelegramRoute(*PI_RUNNER_ROUTE)
ROOT = TelegramRoute(*CHECK_INS_ROOT_ROUTE)
PAYLOAD = 'Synthetic letters only, not a PI update.'


class Api(BaseHTTPRequestHandler):
    calls: list[dict] = []
    effects: list[dict] = []
    plans: list[str] = []
    accepted = Event()
    release = Event()

    def reply(self, status, packet):
        data = json.dumps(packet).encode()
        self.send_response(status)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_POST(self):
        if self.path.endswith('/getMe'):
            self.reply(200, {'ok': True, 'result': {'id': 42, 'is_bot': True, 'first_name': 'Fixture'}})
            return
        assert self.path.endswith('/sendMessage'), self.path
        args = {k: v[0] for k, v in parse_qs(self.rfile.read(int(self.headers['content-length'])).decode()).items()}
        Api.calls.append(args)
        plan = Api.plans.pop(0) if Api.plans else 'ok'
        if plan == 'reject':
            self.reply(400, {'ok': False, 'error_code': 400, 'description': 'Bad Request: fixture reject'})
            return
        Api.effects.append(args)
        if plan == 'lose_response':
            self.close_connection = True
            return
        if plan == 'hold':
            Api.accepted.set()
            assert Api.release.wait(5)
        self.reply(200, {'ok': True, 'result': {
            'message_id': 100 + len(Api.effects), 'date': 1797386400,
            'chat': {'id': int(args['chat_id']), 'type': 'supergroup'},
            'message_thread_id': int(args['message_thread_id']), 'is_topic_message': True,
        }})

    def log_message(self, *_):
        pass


def check(label, assertion):
    assert assertion, label
    print('PASS', label, flush=True)


def state(route, team, agent, depth=1):
    return SimpleNamespace(
        route=route, session_id='fixture', agent_lineage=('fixture',) * depth,
        session_manager=SimpleNamespace(model_override='local-fixture', sdk_env_overrides={
            'CLAUDE_CODE_TEAM_NAME': team, 'CLAUDE_CODE_AGENT_NAME': agent,
        }), pending_obs_bootstrap=None, spark_night_pi=route == SOURCE,
        busy=False, hook_state=HookState(), pending_messages=[object()],
    )


def fixture(folder, bot, *, arm=True):
    folder.mkdir()
    proof = folder / 'fixture-proof'
    proof.mkdir()
    daemon = object.__new__(TelegramBot)
    daemon._spark_morning = MorningInbox(folder)
    daemon._spark_morning.submit = partial(daemon._spark_morning.submit, now=NOW)
    daemon._config = SimpleNamespace(vault_path=folder)
    root = state(ROOT, CHECK_INS, CHECK_INS)
    child_route = TelegramRoute(ROOT.chat_id, ROOT.thread_id + 1)
    routes = {ROOT: root, SOURCE: state(SOURCE, 'fixture-pi', 'fixture-source'),
              child_route: state(child_route, CHECK_INS, 'fixture-child', 2)}
    daemon._get_state = lambda route, **_: routes.get(route)
    daemon._route_locks = {}
    daemon._bot_for_state = lambda _: bot
    async def slot(_):
        pass
    daemon._wait_for_chat_send_slot = slot
    daemon._note_chat_send_success = lambda _: None
    if arm:
        daemon._spark_morning.enable.touch()
    def tool(sender=SOURCE):
        hooks = HookState(inbox_message_notifier=daemon._make_inbox_message_notifier(sender))
        tools = create_obs_tools(daemon._config, lambda: None, hook_state=hooks, return_tools=True)
        return next(t.handler for t in tools if t.name == 'SendInboxMessage')
    return daemon, root, proof, child_route, tool


async def send(tool, *, retry=False, content=PAYLOAD, tag='no', day=DAY):
    result = await tool({'recipient': CHECK_INS, 'team_name': CHECK_INS,
                         'summary': f'PI morning {"recovery" if retry else "update"} {day}',
                         'content': f'morning-update {day} tag: {tag} team: fixture holder: fixture runner: none\n{content}'})
    return result['tool_use_result']


async def run(folder, port):
    async with Bot('42:fixture', base_url=f'http://127.0.0.1:{port}/bot') as bot:
        daemon, root, proof, child, tool = fixture(folder / 'one', bot)
        inbox = daemon._spark_morning
        check('Warsaw synthetic clock is in PI phase', phase(NOW, enable=inbox.enable, proof=proof) == 'pi')
        before = len(Api.calls)
        check('caller-provided names cannot impersonate the PI sender',
              (await send(tool(child)))['outcome'] == 'pi_handoff_refused' and len(Api.calls) == before)
        check('another Warsaw date has no wake or disarm',
              (await send(tool(), day='2026-12-15'))['outcome'] == 'pi_handoff_refused' and inbox.enable.exists())
        Api.plans[:] = ['hold']
        pending = list(root.pending_messages)
        first = asyncio.create_task(send(tool(), tag='yes'))
        assert await asyncio.to_thread(Api.accepted.wait, 5)
        in_flight = await send(tool())
        Api.release.set()
        one = await first
        check('concurrent duplicate did not claim a second wake',
              in_flight['outcome'] == 'pi_handoff_pending' and one['wake_claims'] == 1)
        check('one acceptance, one exact-root post and immediate Telegram ACK',
              one['outcome'] == 'pi_handoff_one' and len(Api.calls) == before + 1
              and one['telegram_message_ids'] == [101]
              and Api.effects[-1]['message_thread_id'] == str(ROOT.thread_id)
              and Api.effects[-1]['text'].count('tg://user?id=') == 1 and PAYLOAD in Api.effects[-1]['text'])
        check('pending root work and reservation were preserved', root.pending_messages == pending and inbox.enable.exists())
        daemon._spark_morning = MorningInbox(inbox.directory.parent)
        daemon._spark_morning.recover_interrupted(now=NOW)
        daemon._spark_morning.submit = partial(daemon._spark_morning.submit, now=NOW)
        check('daemon ledger reload and replay return the same receipt without a send',
              await send(tool(), retry=True) == one and len(Api.calls) == before + 1)
        check('metadata ledger does not contain payload; acknowledged spool is removed',
              PAYLOAD.encode() not in inbox.db.read_bytes() and not (inbox.directory / one['key']).exists())

        daemon, root, proof, _, tool = fixture(folder / 'zero', bot)
        inbox = daemon._spark_morning
        Api.plans[:] = ['reject', 'ok']
        effects_before = len(Api.effects)
        zero = await send(tool())
        check('explicit rejection proves zero and disarms now',
              zero['outcome'] == 'pi_handoff_zero' and zero['recovery_allowed'] and not zero['telegram_message_ids']
              and phase(NOW, enable=inbox.enable, proof=proof) == 'off' and len(Api.effects) == effects_before)
        check('ordinary resubmission is not a recovery wake', await send(tool()) == zero)
        recovered = await send(tool(), retry=True, content='replacement text that must not post')
        check('one explicit recovery uses the same key and the original local payload',
              recovered['outcome'] == 'pi_handoff_one' and recovered['key'] == zero['key']
              and recovered['wake_claims'] == 2 and PAYLOAD in Api.effects[-1]['text'])
        check('repeating recovery is a receipt read', await send(tool(), retry=True) == recovered
              and len(Api.effects) == effects_before + 1)

        daemon, root, proof, _, tool = fixture(folder / 'zero-twice', bot)
        Api.plans[:] = ['reject', 'reject']
        before = len(Api.calls)
        await send(tool())
        zero_twice = await send(tool(), retry=True)
        check('even two positive zeroes cannot claim a third wake',
              zero_twice['outcome'] == 'pi_handoff_zero' and zero_twice['wake_claims'] == 2
              and not zero_twice['recovery_allowed'] and await send(tool(), retry=True) == zero_twice
              and len(Api.calls) == before + 2)

        daemon, root, proof, _, tool = fixture(folder / 'lost-response', bot)
        Api.plans[:] = ['lose_response']
        before = len(Api.calls)
        effects_before = len(Api.effects)
        ambig = await send(tool())
        check('accepted request with lost response disarms without either kind of resend',
              ambig['outcome'] == 'pi_handoff_ambiguous' and not ambig['recovery_allowed']
              and not daemon._spark_morning.enable.exists() and await send(tool(), retry=True) == ambig
              and len(Api.calls) == before + 1 and len(Api.effects) == effects_before + 1)

        daemon, root, proof, _, tool = fixture(folder / 'partial', bot)
        Api.plans[:] = ['ok', 'reject']
        before = len(Api.calls)
        partial_result = await send(tool(), content='\n\n'.join([PAYLOAD] * 120))
        check('partial Telegram publication is ambiguous, not recoverable zero',
              partial_result['outcome'] == 'pi_handoff_ambiguous' and len(partial_result['telegram_message_ids']) == 1
              and not daemon._spark_morning.enable.exists() and not partial_result['recovery_allowed']
              and await send(tool(), retry=True) == partial_result and len(Api.calls) == before + 2)

        daemon, root, proof, _, tool = fixture(folder / 'duplicate', bot)
        inbox = daemon._spark_morning
        async def double_ack(route, text, tag, plan, ack):
            plan(1)
            ack(0, 900)
            ack(0, 900)
            ack(0, 901)
        daemon._wake_spark_morning_root = double_ack
        dup = await send(tool())
        check('same ID is idempotent; another ID for the same slot disarms and forbids recovery',
              dup['outcome'] == 'pi_handoff_duplicate' and dup['telegram_message_ids'] == [900]
              and not dup['recovery_allowed'] and await send(tool(), retry=True) == dup and not inbox.enable.exists())

        daemon, root, proof, _, tool = fixture(folder / 'crash', bot)
        inbox = daemon._spark_morning
        start = asyncio.Event()
        async def paused_wake(*_):
            start.set()
            await asyncio.Event().wait()
        daemon._wake_spark_morning_root = paused_wake
        abandoned = asyncio.create_task(send(tool()))
        await start.wait()
        new = MorningInbox(inbox.directory.parent)
        new.recover_interrupted(now=NOW)
        with sqlite3.connect(new.db) as db:
            row = db.execute('SELECT state,wakes,ack FROM inbox').fetchone()
        check('restart disarms and never resumes an abandoned claimed hand-off',
              row == ('ambiguous', 1, '[]') and not inbox.enable.exists())
        abandoned.cancel()
        await asyncio.gather(abandoned, return_exceptions=True)

        daemon, root, proof, _, tool = fixture(folder / 'root-check', bot)
        root.agent_lineage *= 2
        before = len(Api.calls)
        check('root-looking child binding is not permitted to publish',
              (await send(tool()))['outcome'] == 'pi_handoff_zero' and len(Api.calls) == before)

        daemon, _, _, _, _ = fixture(folder / 'unarmed', bot, arm=False)
        result = await daemon._receive_spark_morning(SOURCE, f'morning-update {DAY} tag: no team: fixture holder: fixture runner: none\n{PAYLOAD}', None)
        check('without a marker or prior receipt, native unarmed behavior is unchanged',
              result is None and not daemon._spark_morning.directory.exists())


if __name__ == '__main__':
    with tempfile.TemporaryDirectory() as loc, ThreadingHTTPServer(('127.0.0.1', 0), Api) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            asyncio.run(run(Path(loc), server.server_port))
        finally:
            server.shutdown()
