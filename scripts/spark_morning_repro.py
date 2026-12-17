#!/usr/bin/env python3
"""Synthetic Warsaw clock, real inbox MCP/route handler, SQLite and loopback Bot API."""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from functools import partial
from hashlib import sha256
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
from threading import Event, Thread
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from urllib.parse import parse_qs

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from telegram import Bot

from obs_agent import spark_morning_fallback as fallback
from obs_agent.config import OBSConfig
from obs_agent.spark_morning import CHECK_INS, MorningInbox
from obs_agent.spark_night import CHECK_INS_ROOT_ROUTE, PI_RUNNER_ROUTE, PI_TEAM, phase
from obs_agent.telegram import TelegramBot, TelegramRoute
from obs_agent.tools import create_obs_tools

NOW = datetime(2026, 12, 16, 2, 0, tzinfo=timezone.utc)
DAY = '2026-12-16'
SOURCE = TelegramRoute(PI_RUNNER_ROUTE[0], PI_RUNNER_ROUTE[1] + 1)
ROOT = TelegramRoute(*CHECK_INS_ROOT_ROUTE)
PAYLOAD = '  **Synthetic letters** only, not a PI update.\n\nSecond line.\n'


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
        raw = self.rfile.read(int(self.headers['content-length'])).decode()
        args = (json.loads(raw) if self.headers.get_content_type() == 'application/json'
                else {k: v[0] for k, v in parse_qs(raw).items()})
        Api.calls.append(args)
        plan = Api.plans.pop(0) if Api.plans else 'ok'
        if plan == 'reject':
            self.reply(400, {'ok': False, 'error_code': 400, 'description': 'Bad Request: fixture reject'})
            return
        if plan == 'rate_limit':
            self.reply(429, {'ok': False, 'error_code': 429, 'description': 'Too Many Requests',
                             'parameters': {'retry_after': 3}})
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
            'text': args['text'].strip() if plan == 'trim_text' else args['text'],
            'entities': (json.loads(args['entities']) if isinstance(args.get('entities'), str)
                         else args.get('entities', [])),
        }})

    def log_message(self, *_):
        pass


def check(label, assertion):
    assert assertion, label
    print('PASS', label, flush=True)


async def fixture(folder, bot, *, arm=True):
    folder.mkdir()
    proof = folder / 'fixture-proof'
    proof.mkdir()
    config = OBSConfig(vault_path=folder, model='local-sparks-glm-5.3-flash-uncensored',
                       telegram_state_db_path=folder / 'state.sqlite3', telegram_temp_root=folder / 'tg-tmp')
    daemon = TelegramBot(config, enable_background_poller=False)
    daemon._state_store.initialize()
    daemon._spark_morning = MorningInbox(folder)
    daemon._spark_morning.submit = partial(daemon._spark_morning.submit, now=NOW)
    daemon._send_task_launch_notice = AsyncMock(return_value=[])
    daemon._send_system_message = AsyncMock(return_value=None)
    daemon._send_system_html_message = AsyncMock(return_value=[])
    daemon._bot_for_state = lambda _: bot
    daemon._wait_for_chat_send_slot = AsyncMock()

    async def allocate(parent, thread):
        daemon._enqueue_create_topic = AsyncMock(return_value=SimpleNamespace(message_thread_id=thread))
        return await daemon._create_child_fork_topic(
            parent_state=parent, bot=bot, source_session_id=None, source_uuid=None,
            source_route=parent.route, source_message_id=None, topic_name=f'Fixture worker {thread}',
            child_service_html='Synthetic launch', notify_on_completion=False, is_fork=False,
            team_name=PI_TEAM, lineage_name=f'fixture-worker-{thread}', inherit_schedules=False,
        )

    pi_runner = daemon._get_state(TelegramRoute(*PI_RUNNER_ROUTE))
    holder = (await allocate(pi_runner, SOURCE.thread_id + 1))['child_state']
    source = (await allocate(holder, SOURCE.thread_id))['child_state']
    root = daemon._get_state(ROOT)
    root.agent_lineage = ('Check-ins',)
    root.session_manager.set_sdk_env_overrides({'CLAUDE_CODE_TEAM_NAME': CHECK_INS,
                                                 'CLAUDE_CODE_AGENT_NAME': CHECK_INS})
    daemon._upsert_route_inbox_target(root)
    wrong_source = (await allocate(root, ROOT.thread_id + 1))['child_state']
    assert source.route == SOURCE and source.spark_night_pi and not wrong_source.spark_night_pi
    if arm:
        daemon._spark_morning.enable.touch()

    def tool(sender=SOURCE):
        hooks = daemon._get_state(sender, create=False).hook_state
        tools = create_obs_tools(config, lambda: None, hook_state=hooks, return_tools=True)
        return next(t.handler for t in tools if t.name == 'SendInboxMessage')

    return daemon, root, proof, wrong_source.route, tool


async def send(tool, *, retry=False, content=PAYLOAD, tag='no', day=DAY):
    result = await tool({'recipient': CHECK_INS, 'team_name': CHECK_INS,
                         'summary': f'PI morning {"recovery" if retry else "update"} {day}',
                         'content': f'morning-update {day} tag: {tag} team: fixture holder: fixture runner: none\n{content}'})
    return result['tool_use_result']


async def run(folder, port):
    async with Bot('42:fixture', base_url=f'http://127.0.0.1:{port}/bot') as bot:
        daemon, root, proof, child, tool = await fixture(folder / 'one', bot)
        inbox = daemon._spark_morning
        check('Warsaw synthetic clock is in PI phase', phase(NOW, enable=inbox.enable, proof=proof) == 'pi')
        before = len(Api.calls)
        check('caller-provided names cannot impersonate the PI sender',
              (await send(tool(child)))['outcome'] == 'pi_handoff_refused' and len(Api.calls) == before)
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
              and Api.effects[-1]['text'] == 'Daniel\n\n' + PAYLOAD
              and len(json.loads(Api.effects[-1]['entities'])) == 1)
        private = inbox.private_inbox / one['key']
        ordinary = daemon._team_inbox_path(CHECK_INS, CHECK_INS)
        records = json.loads(ordinary.read_text())
        check('root inbox poll finds one post-ACK non-posting notice and can recover the original locally',
              len(records) == 1 and '[101]' in records[0]['text'] and 'Do not repost' in records[0]['text']
              and str(private) in records[0]['text'] and records[0]['read'] is False
              and daemon._latest_unread_team_inbox_message(team_name=CHECK_INS, agent_name=CHECK_INS)[2] == records[0]['text']
              and json.loads(private.read_text()) == [True, PAYLOAD] and private.stat().st_mode & 0o777 == 0o600)
        check('pending root work and reservation were preserved', root.pending_messages == pending and inbox.enable.exists())
        daemon._run_and_send = AsyncMock()
        await daemon._poll_team_worker_inbox_wakes()
        await asyncio.gather(*list(daemon._detached_wake_tasks))
        await daemon._poll_team_worker_inbox_wakes()
        received = daemon._run_and_send.await_args.kwargs
        check('native poll schedules one exact-root background-eligible wake, with no report text to repost',
              daemon._run_and_send.await_count == 1 and received['state'] is root
              and daemon._spark_night_role(root) == 'check-ins-root' and 'Do not repost' in received['user_text']
              and '**Synthetic letters**' not in received['user_text'] and len(Api.calls) == before + 1)
        daemon._spark_morning = MorningInbox(inbox.directory.parent)
        daemon._spark_morning.recover_interrupted(now=NOW)
        daemon._spark_morning.submit = partial(daemon._spark_morning.submit, now=NOW)
        check('daemon ledger reload and replay return the same receipt without a send',
              await send(tool(), retry=True) == one and len(Api.calls) == before + 1)
        check('receipts and root wake inbox contain no payload; replay adds no notice',
              b'**Synthetic letters**' not in inbox.db.read_bytes() and b'**Synthetic letters**' not in ordinary.read_bytes()
              and json.loads(ordinary.read_text()) == records)

        daemon, root, proof, _, tool = await fixture(folder / 'wrong-day', bot)
        inbox = daemon._spark_morning
        before = len(Api.calls)
        wrong_day = await send(tool(), day='2026-12-15')
        check('non-exact attested date refusal disarms and cannot fall back to a normal post',
              wrong_day['outcome'] == 'pi_handoff_refused' and not inbox.enable.exists()
              and not wrong_day['recovery_allowed'] and await send(tool(), day='2026-12-15') == wrong_day
              and len(Api.calls) == before)

        daemon, root, proof, _, tool = await fixture(folder / 'zero', bot)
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

        daemon, root, proof, _, tool = await fixture(folder / 'zero-twice', bot)
        Api.plans[:] = ['reject', 'reject']
        before = len(Api.calls)
        await send(tool())
        zero_twice = await send(tool(), retry=True)
        check('even two positive zeroes cannot claim a third wake',
              zero_twice['outcome'] == 'pi_handoff_zero' and zero_twice['wake_claims'] == 2
              and not zero_twice['recovery_allowed'] and await send(tool(), retry=True) == zero_twice
              and len(Api.calls) == before + 2)

        daemon, root, proof, _, tool = await fixture(folder / 'rate-limited', bot)
        inbox = daemon._spark_morning
        Api.plans[:] = ['rate_limit', 'rate_limit']
        before = len(Api.calls)
        zero = await send(tool())
        check('rate-limited first send retains PI and allows one known-zero recovery',
              zero['outcome'] == 'pi_handoff_zero' and zero['reservation_retained']
              and zero['recovery_allowed'] and not zero['telegram_message_ids']
              and phase(NOW, enable=inbox.enable, proof=proof) == 'pi' and await send(tool()) == zero)
        before_terminal = datetime.now(timezone.utc)
        zero_twice = await send(tool(), retry=True)
        check('second rate limit retains PI but permits no third keyed send',
              zero_twice['outcome'] == 'pi_handoff_zero' and zero_twice['reservation_retained']
              and not zero_twice['recovery_allowed'] and await send(tool(), retry=True) == zero_twice
              and len(Api.calls) == before + 2 and inbox.enable.exists())
        with sqlite3.connect(inbox.db) as db:
            finished = db.execute('SELECT finished_utc FROM inbox WHERE day=?', (DAY,)).fetchone()[0]
        check('retained second zero preserves original and terminal UTC for separate fallback',
              before_terminal <= datetime.fromisoformat(finished) <= datetime.now(timezone.utc)
              and json.loads((inbox.private_inbox / zero_twice['key']).read_text()) == [False, PAYLOAD])

        daemon, root, proof, _, tool = await fixture(folder / 'lost-response', bot)
        Api.plans[:] = ['lose_response']
        before = len(Api.calls)
        effects_before = len(Api.effects)
        ambig = await send(tool())
        check('accepted request with lost response retains PI but permits no keyed resend',
              ambig['outcome'] == 'pi_handoff_ambiguous' and not ambig['recovery_allowed']
              and ambig['reservation_retained'] and daemon._spark_morning.enable.exists()
              and await send(tool(), retry=True) == ambig
              and len(Api.calls) == before + 1 and len(Api.effects) == effects_before + 1)
        inbox = daemon._spark_morning
        daemon._spark_morning = MorningInbox(inbox.directory.parent)
        daemon._spark_morning.recover_interrupted(now=NOW)
        daemon._spark_morning.submit = partial(daemon._spark_morning.submit, now=NOW)
        check('classified transport ambiguity survives a daemon reload without a keyed replay',
              inbox.enable.exists() and await send(tool(), retry=True) == ambig and len(Api.calls) == before + 1)
        daemon._run_and_send = AsyncMock()
        notice = await tool()({'recipient': CHECK_INS, 'team_name': CHECK_INS,
                               'content': f'pi-handoff-check {DAY} retained'})
        await asyncio.gather(*list(daemon._detached_wake_tasks))
        received = daemon._run_and_send.await_args.kwargs
        check('ordinary status notice wakes only the background-eligible Check-ins root while armed',
              notice['tool_use_result']['delivered'] and received['state'] is root
              and daemon._spark_night_role(root) == 'check-ins-root' and 'pi-handoff-check' in received['user_text']
              and phase(NOW, enable=inbox.enable, proof=proof) == 'pi' and len(Api.calls) == before + 1)

        for name, owned_timeout in (('send-deadline', True), ('external-cancellation', False)):
            daemon, _, _, _, tool = await fixture(folder / name, bot)
            entered = asyncio.Event()

            async def block_send(**_):
                entered.set()
                await asyncio.Event().wait()

            daemon._bot_for_state = lambda _: SimpleNamespace(send_message=block_send)
            trusted_timeout = asyncio.timeout
            if owned_timeout:
                with patch('obs_agent.telegram.asyncio.timeout', side_effect=lambda n: trusted_timeout(0 if n == 120 else n)):
                    stopped = await send(tool())
                check('handler-owned deadline during send retains PI as delivery uncertainty',
                      entered.is_set() and stopped['outcome'] == 'pi_handoff_ambiguous'
                      and stopped['reservation_retained'] and daemon._spark_morning.enable.exists()
                      and await send(tool(), retry=True) == stopped)
            else:
                request = asyncio.create_task(send(tool()))
                await entered.wait()
                request.cancel()
                await asyncio.gather(request, return_exceptions=True)
                stopped = await send(tool(), retry=True)
                check('external cancellation remains ambiguous and disarms',
                      stopped['outcome'] == 'pi_handoff_ambiguous' and not stopped['reservation_retained']
                      and not daemon._spark_morning.enable.exists())

        daemon, root, proof, _, tool = await fixture(folder / 'partial', bot)
        Api.plans[:] = ['ok', 'reject']
        before = len(Api.calls)
        partial_result = await send(tool(), content='\n\n'.join([PAYLOAD] * 120))
        check('partial Telegram publication is ambiguous, not recoverable zero',
              partial_result['outcome'] == 'pi_handoff_ambiguous' and len(partial_result['telegram_message_ids']) == 1
              and not daemon._spark_morning.enable.exists() and not partial_result['recovery_allowed']
              and await send(tool(), retry=True) == partial_result and len(Api.calls) == before + 2)

        daemon, root, proof, _, tool = await fixture(folder / 'trimmed-display', bot)
        Api.plans[:] = ['trim_text']
        before = len(Api.effects)
        trimmed = await send(tool())
        check('Telegram changed returned text: no exact receipt, retain PI but never replay the key',
              trimmed['outcome'] == 'pi_handoff_ambiguous' and len(trimmed['telegram_message_ids']) == 1
              and trimmed['reservation_retained'] and daemon._spark_morning.enable.exists()
              and await send(tool(), retry=True) == trimmed
              and len(Api.effects) == before + 1)

        for name, plans, expected_calls, stage, error, retain in (
            ('second-readback', ['ok', 'trim_text'], 2, 'text_readback', 'PublicationUncertain', True),
            ('third-rejected', ['ok', 'ok', 'reject'], 3, 'send', 'BadRequest', False),
            ('third-response-lost', ['ok', 'ok', 'lose_response'], 3, 'send', 'NetworkError', True),
        ):
            daemon, _, _, _, tool = await fixture(folder / name, bot)
            Api.plans[:] = plans
            before = len(Api.calls)
            with patch('obs_agent.telegram.logger.warning') as warn, patch('obs_agent.telegram.logger.info') as info:
                outcome = await send(tool(), content='a' * 7800 + '\n' * 300 + 'c' * 800)
            check(f'{name}: same incomplete receipt, distinct content-free per-chunk evidence',
                  outcome['outcome'] == 'pi_handoff_ambiguous' and len(outcome['telegram_message_ids']) == 2
                  and len(Api.calls) == before + expected_calls and outcome['reservation_retained'] is retain
                  and daemon._spark_morning.enable.exists() is retain
                  and info.call_args_list[-1].args == (
                      'Spark PI morning chunk attempt: day=%s slot=%d total=%d', DAY, expected_calls, 3,
                  ) and warn.call_args.args == (
                      'Spark PI morning chunk failed: day=%s slot=%d stage=%s class=%s',
                      DAY, expected_calls, stage, error,
                  ))

        daemon, _, _, _, tool = await fixture(folder / 'fallback-original-present', bot)
        first_effect = len(Api.effects)
        complete_text = PAYLOAD * 167
        Api.plans[:] = ['ok', 'ok', 'lose_response']
        ambiguous = await send(tool(), content=complete_text, tag='yes')
        assert ambiguous['reservation_retained'] and len(ambiguous['telegram_message_ids']) == 2
        assert ''.join(x['text'] for x in Api.effects[first_effect:]) == 'Daniel\n\n' + complete_text
        after_original = len(Api.calls)
        decision = {'recipient': CHECK_INS, 'team_name': CHECK_INS,
                    'content': f"pi-direct-fallback {DAY} {ambiguous['key']} present"}
        with sqlite3.connect(daemon._spark_morning.db) as db:
            db.execute('UPDATE inbox SET finished_utc=? WHERE day=?', ((NOW - timedelta(minutes=31)).isoformat(), DAY))
        with patch.object(fallback, 'deliver', partial(fallback.deliver, clock=lambda: NOW)):
            with patch.object(fallback, '_bot_send', side_effect=AssertionError('present has no transport')):
                no_send = (await tool(ROOT)(decision))['tool_use_result']
        veto = daemon._spark_morning.directory / 'fallback' / f'{DAY}.claim'
        check('verified complete original vetoes fallback even when the last response was lost',
              no_send == {'status': 'original_present'} and len(Api.calls) == after_original
              and json.loads(veto.read_text())['status'] == 'original_present')

        daemon, root, proof, child, tool = await fixture(folder / 'direct-fallback', bot)
        inbox = daemon._spark_morning
        text = PAYLOAD * 470
        envelope = f'morning-update {DAY} tag: yes team: fixture holder: fixture runner: none\n{text}'
        pin_root = folder / 'direct-pin'
        index = pin_root / 'managed-morning-index'
        index.mkdir(parents=True)
        source = pin_root / 'morning.md'
        source.write_text(f'## Sent to the trunk (synthetic)\n\n{envelope}\n')
        (index / f'{DAY}.json').write_text(json.dumps({
            'delivery_date': DAY, 'morning_md': str(source), 'start_line': 3,
            'end_line': 3 + envelope.count('\n'), 'sha256': sha256(envelope.encode()).hexdigest(),
        }))
        first_effect = len(Api.effects)
        Api.plans[:] = ['ok', 'ok', 'lose_response']
        incomplete = await send(tool(), content=text, tag='yes')
        assert incomplete['reservation_retained'] and len(incomplete['telegram_message_ids']) == 2
        assert ''.join(x['text'] for x in Api.effects[first_effect:]) != 'Daniel\n\n' + text
        command = {'recipient': CHECK_INS, 'team_name': CHECK_INS,
                   'content': f"pi-direct-fallback {DAY} {incomplete['key']} unresolved"}
        readback = dict(command, content=f"pi-direct-fallback {DAY} {incomplete['key']} receipt")
        with sqlite3.connect(inbox.db) as db:
            db.execute('UPDATE inbox SET finished_utc=? WHERE day=?',
                       ((NOW - timedelta(minutes=31)).isoformat(), DAY))
        transport = partial(fallback._bot_send, interval=0,
                            connect=lambda _host, *, timeout: HTTPConnection('127.0.0.1', port, timeout=timeout))
        delivery = partial(fallback.deliver, pin_root=pin_root, clock=lambda: NOW)
        before = len(Api.calls)
        saved_receipt = partial(fallback.posted_receipt, clock=lambda: NOW)
        with (patch.object(fallback, '_bot_send', transport), patch.object(fallback, 'deliver', delivery),
              patch.object(fallback, 'posted_receipt', saved_receipt)):
            refused = (await tool(child)(dict(command, sender=CHECK_INS)))['tool_use_result']
            refused_pi = (await tool()(command))['tool_use_result']
            root.hook_state.pause_queue_delivery = True
            paused = (await tool(ROOT)(command))['tool_use_result']
            root.hook_state.pause_queue_delivery = False
            premature = (await tool(ROOT)(readback))['tool_use_result']
            check('wrong callers and paused root cannot send; pending receipt lookup cannot post',
                  refused == refused_pi == {'status': 'ineligible'} and paused == {'status': 'unavailable'}
                  and premature == {'status': 'not_verified'} and len(Api.calls) == before)
            with patch('obs_agent.tools.append_inbox_entry_once', side_effect=OSError('synthetic failure')):
                posted = (await tool(ROOT)(command))['tool_use_result']
            check('exact local root decision posts the sealed original once while armed',
                  posted['status'] == 'posted' and posted['check_ins_notice'] is False
                  and posted['planned'] == posted['accepted'] == len(Api.calls) - before
                  and ''.join(x['text'] for x in Api.calls[before:]) == 'Daniel\n\n' + text
                  and phase(NOW, enable=inbox.enable, proof=proof) == 'pi')
            repeat = (await tool(ROOT)(command))['tool_use_result']
            check('repeat command finds the shared durable claim and sends nothing',
                  repeat == {'status': 'already_claimed'} and len(Api.calls) == before + posted['planned'])
            with patch.object(fallback, '_bot_send', side_effect=AssertionError('notice-only')):
                repaired = (await tool(ROOT)(readback))['tool_use_result']
                again = (await tool(ROOT)(readback))['tool_use_result']
            check('durable posted receipt repairs the failed notice without another send',
                  repaired == again and repaired['status'] == 'posted' and repaired['check_ins_notice'] is True
                  and repaired['telegram_message_ids'] == posted['telegram_message_ids']
                  and len(Api.calls) == before + posted['planned'])
        records = json.loads(daemon._team_inbox_path(CHECK_INS, CHECK_INS).read_text())
        notices = [r for r in records if 'by direct fallback' in r['text']]
        check('Check-ins receives one non-posting notice containing IDs but not the original or key',
              len(notices) == 1 and str(posted['telegram_message_ids']) in notices[0]['text']
              and 'Do not repost' in notices[0]['text'] and 'Synthetic letters' not in notices[0]['text']
              and incomplete['key'] not in notices[0]['text'])

        daemon, root, proof, _, tool = await fixture(folder / 'many-chunks', bot)
        before = len(Api.effects)
        long_text = PAYLOAD * 95
        parts = await send(tool(), content=long_text)
        check('long update is one logical publication with exact text and an ACK for every chunk',
              parts['outcome'] == 'pi_handoff_one' and len(parts['telegram_message_ids']) > 1
              and len(parts['telegram_message_ids']) == len(Api.effects) - before
              and ''.join(x['text'] for x in Api.effects[before:]) == long_text)

        daemon, root, proof, _, tool = await fixture(folder / 'notice-write-failure', bot)
        before = len(Api.effects)
        with patch('obs_agent.tools.append_inbox_entry_once', side_effect=OSError('synthetic failure')):
            without_notice = await send(tool())
        check('post without the root inbox record disarms and cannot repeat the known Telegram effect',
              without_notice['outcome'] == 'pi_handoff_ambiguous' and len(without_notice['telegram_message_ids']) == 1
              and not daemon._spark_morning.enable.exists() and await send(tool(), retry=True) == without_notice
              and len(Api.effects) == before + 1)

        daemon, root, proof, _, tool = await fixture(folder / 'duplicate', bot)
        inbox = daemon._spark_morning
        async def double_ack(route, private_path, day, text, tag, plan, ack):
            plan(1)
            ack(0, 900)
            ack(0, 900)
            ack(0, 901)
        daemon._wake_spark_morning_root = double_ack
        dup = await send(tool())
        check('same ID is idempotent; another ID for the same slot disarms and forbids recovery',
              dup['outcome'] == 'pi_handoff_duplicate' and dup['telegram_message_ids'] == [900]
              and not dup['recovery_allowed'] and await send(tool(), retry=True) == dup and not inbox.enable.exists())

        daemon, root, proof, _, tool = await fixture(folder / 'crash', bot)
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

        daemon, _, _, _, tool = await fixture(folder / 'legacy-ledger', bot)
        inbox = daemon._spark_morning
        inbox.directory.mkdir()
        with sqlite3.connect(inbox.db) as db:
            db.execute("""CREATE TABLE inbox (day TEXT PRIMARY KEY, key TEXT UNIQUE NOT NULL,
                chat INTEGER NOT NULL, thread INTEGER NOT NULL, state TEXT NOT NULL, wakes INTEGER NOT NULL,
                planned INTEGER NOT NULL DEFAULT 0, ack TEXT NOT NULL DEFAULT '[]')""")
            db.execute("INSERT INTO inbox VALUES (?, 'fixture-legacy-key', ?, ?, 'ambiguous', 1, 3, '[800, 801]')",
                       (DAY, *CHECK_INS_ROOT_ROUTE))
        inbox.recover_interrupted(now=NOW)
        before = len(Api.calls)
        legacy = await send(tool(), retry=True)
        check('old ledger migrates without treating old ambiguity as retained or reopening it',
              legacy['outcome'] == 'pi_handoff_ambiguous' and legacy['telegram_message_ids'] == [800, 801]
              and not legacy['reservation_retained'] and not inbox.enable.exists() and len(Api.calls) == before)

        daemon, root, proof, _, tool = await fixture(folder / 'root-check', bot)
        root.agent_lineage *= 2
        before = len(Api.calls)
        check('root-looking child binding is not permitted to publish',
              (await send(tool()))['outcome'] == 'pi_handoff_zero' and len(Api.calls) == before)

        daemon, _, _, _, _ = await fixture(folder / 'unarmed', bot, arm=False)
        result = await daemon._receive_spark_morning(SOURCE, f'morning-update {DAY} tag: no team: fixture holder: fixture runner: none\n{PAYLOAD}', None)
        check('without a marker or prior receipt, native unarmed behavior is unchanged',
              result is None and not daemon._spark_morning.directory.exists())


if __name__ == '__main__':
    with tempfile.TemporaryDirectory() as loc, ThreadingHTTPServer(('127.0.0.1', 0), Api) as server:
        os.environ['HOME'] = str(Path(loc) / 'fixture-home')
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            asyncio.run(run(Path(loc), server.server_port))
        finally:
            server.shutdown()
