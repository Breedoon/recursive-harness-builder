#!/usr/bin/env python3
"""Exercise the bundled Claude CLI's first Spark request in a networkless test container."""

import asyncio
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from spark_night_repro import serve


class Upstream(BaseHTTPRequestHandler):
    seen = []

    def do_POST(self):
        data = json.loads(self.rfile.read(int(self.headers['content-length'])))
        assert 'x-obs-turn-key' not in self.headers and 'x-obs-spark-route-key' not in self.headers
        if self.path.split('?', 1)[0].endswith('/count_tokens'):
            self.send_body(b'{"input_tokens":20}', 'application/json')
            return
        self.seen.append(data.get('priority'))
        msg = dict(id='msg_fixture', type='message', role='assistant', content=[],
                   model=data['model'], stop_reason=None, stop_sequence=None,
                   usage=dict(input_tokens=20, output_tokens=0))
        events = [
            dict(type='message_start', message=msg),
            dict(type='content_block_start', index=0, content_block=dict(type='text', text='')),
            dict(type='content_block_delta', index=0, delta=dict(type='text_delta', text='Fixture OK')),
            dict(type='content_block_stop', index=0),
            dict(type='message_delta', delta=dict(stop_reason='end_turn', stop_sequence=None),
                 usage=dict(output_tokens=2)),
            dict(type='message_stop'),
        ]
        body = ''.join(f'event: {event["type"]}\ndata: {json.dumps(event)}\n\n' for event in events).encode()
        self.send_body(body, 'text/event-stream')

    def send_body(self, body, content_type):
        self.send_response(200)
        self.send_header('Content-Type', content_type)
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_):
        pass


async def exercise(config, session_team):
    from obs_agent.runner import ConversationRunner, TextEvent
    from obs_agent.session import SessionManager
    from obs_agent.spark_night import CHECK_INS_ROOT_ROUTE, PI_RUNNER_ROUTE, PI_TEAM
    from obs_agent.telegram import TelegramBot, TelegramRoute, _ForkTaskRecord
    from obs_agent.turn_priority import spark_route_role

    runner_route = TelegramRoute(*PI_RUNNER_ROUTE)
    root = TelegramRoute(*CHECK_INS_ROOT_ROUTE)
    daemon = TelegramBot(config)
    daemon._state_store.initialize()

    async def allocate(bot, parent, thread_id):
        bot._enqueue_create_topic = AsyncMock(return_value=SimpleNamespace(message_thread_id=thread_id))
        bot._send_task_launch_notice = AsyncMock(return_value=[])
        bot._send_system_message = AsyncMock(return_value=None)
        return await bot._create_child_fork_topic(
            parent_state=parent, bot=object(), source_session_id=None, source_uuid=None,
            source_route=parent.route, source_message_id=None, topic_name=f'Fixture worker {thread_id}',
            child_service_html='Synthetic launch', notify_on_completion=False, is_fork=False,
            team_name=PI_TEAM, lineage_name=f'fixture-worker-{thread_id}', inherit_schedules=False,
        )

    holder_entry = await allocate(daemon, daemon._get_state(runner_route), 21)
    holder = holder_entry['child_state']
    unrelated = daemon._get_state(TelegramRoute(runner_route.chat_id, 99))
    forged = (await allocate(daemon, unrelated, 22))['child_state']
    assert daemon._spark_night_role(holder) == 'pi' and holder.session_id is None
    assert daemon._spark_night_role(forged) is None
    record = _ForkTaskRecord(task_id='fixture', parent_route=runner_route, parent_session_id_at_launch='',
                             parent_source_uuid='', child_route=holder.route, child_session_id='',
                             prompt='Synthetic launch', team_name=PI_TEAM, agent_name=holder_entry['agent_name'],
                             is_fork=False, status='completed')
    daemon._fork_tasks_by_id[record.task_id] = record
    daemon._fork_task_by_child_route[holder.route] = record.task_id
    daemon._send_system_html_message = AsyncMock(return_value=[])
    daemon._schedule_fork_task = AsyncMock()
    await daemon._start_idle_team_worker_wake(record=record, sender='fixture', summary='fixture', content='fixture')
    assert record.parent_route == holder.route and daemon._spark_night_role(holder) == 'pi'
    await daemon._wait_team_projections()
    daemon._state_store.close()

    restored = TelegramBot(config)
    restored._state_store.initialize()
    restored._restore_state_from_store()
    holder = restored._get_state(holder.route, create=False)
    forged = restored._get_state(forged.route, create=False)
    assert restored._spark_night_role(holder) == 'pi' and restored._spark_night_role(forged) is None
    grandchild = (await allocate(restored, holder, 23))['child_state']
    assert restored._spark_night_role(grandchild) == 'pi' and grandchild.session_id is None
    holder.session_manager.set_session_id('fixture-projected-id')
    restored._persist_state_for_route(holder.route)
    assert session_team('fixture-projected-id', db=config.telegram_state_db_path) == PI_TEAM
    print('PASS PI launch provenance survives actual helper wake and store reload; spoof denied', flush=True)

    async def turn(label, state, expected_priority, *, resume=None, fallback=False):
        before = len(Upstream.seen)
        manager = SessionManager(config=config)
        if resume is not None:
            manager.set_session_id(resume)
        attempts = 0
        original = manager.get_client
        async def connect():
            nonlocal attempts
            attempts += 1
            if fallback and attempts <= 2:
                raise ConnectionError('synthetic reconnect failure before any API call')
            if fallback:
                assert manager.session_id is None
            return await original()
        if fallback:
            manager.get_client = connect
        role = restored._spark_night_role(state)
        runner = ConversationRunner(manager, manager.hook_state, config, spark_night_role=role)
        try:
            answer = []
            async for event in runner.run('Reply with Fixture OK. No tools.'):
                if isinstance(event, TextEvent):
                    answer.append(event.text)
            assert 'Fixture OK' in ''.join(answer), label
            assert Upstream.seen[before:] and Upstream.seen[before] == expected_priority, label
            assert all(p == expected_priority for p in Upstream.seen[before:]), label
            assert manager.session_id and spark_route_role(manager._spark_route_key) is None, label
            if fallback:
                assert attempts == 3 and manager.session_id != resume, label
            print(f'PASS {label}: first request {expected_priority}; turn lease revoked', flush=True)
            return manager.session_id
        finally:
            await manager.disconnect()

    try:
        first = await turn('new PI grandchild after a restored helper wake', grandchild, 'foreground')
        await turn('PI child after real fresh-session fallback', holder, 'foreground', resume=first, fallback=True)
        root_state = restored._get_state(root)
        root_session = await turn('new Check-ins root without a projected session', root_state, 'background')
        await turn('same Check-ins route rebuilt with no turn bootstrap', root_state, 'background', resume=root_session)
    finally:
        restored._state_store.close()


def main():
    if {p.name for p in Path('/sys/class/net').iterdir()} != {'lo'} or os.getuid() == 0:
        raise SystemExit('Run as an unprivileged user in a networkless test container, never in the app container.')
    with tempfile.TemporaryDirectory() as loc, ThreadingHTTPServer(('127.0.0.1', 0), Upstream) as upstream:
        root = Path(loc)
        vault = root / 'vault'
        vault.mkdir()
        key_file = root / 'spark-key'
        key_file.write_text('fixture-only')
        os.environ.update(CACHE_PROXY_LOG_DIR=str(root / 'proxy'), CACHE_PROXY_SAVE_BODIES='0',
                          OBS_LOCAL_LLM_AUTH_TOKEN='fixture-only', OBS_SPARK_LLM_KEY_FILE=str(key_file),
                          OBS_LOCAL_LIVENESS_FILE=str(root / 'watchdog.json'),
                          OBS_LOCAL_LLM_BASE_URL=f'http://127.0.0.1:{serve(upstream)}')
        import cache_proxy
        from obs_agent import spark_night, turn_priority
        from obs_agent.config import OBSConfig
        guard_session_team = spark_night.session_team
        with patch.object(spark_night, 'phase', return_value='pi'), \
             patch.object(spark_night, 'session_team', side_effect=AssertionError('no session projection')), \
             patch.object(turn_priority, 'STATE_DIR', root / 'turn-keys'), \
             cache_proxy.ThreadedHTTPServer(('127.0.0.1', 28931), cache_proxy.ProxyHandler) as proxy:
            serve(proxy)
            try:
                config = OBSConfig(vault_path=vault, model='glm[200k]', telegram_state_db_path=root / 'state.sqlite3')
                asyncio.run(asyncio.wait_for(exercise(config, guard_session_team), timeout=80))
            finally:
                proxy.shutdown()
                upstream.shutdown()


if __name__ == '__main__':
    main()
