"""Exercise the normal host, Telegram, SDK and both executables in one disposable lane."""
import json
import time
import uuid

import pytest

from .test_cold_switch import _Probe, _wait_reaped

pytestmark = [pytest.mark.suite("production-runtime"), pytest.mark.needs(all_lanes=True, credential=("dev", "sub"))]


async def loopback(lane, mode):
    import asyncio
    from pathlib import Path
    from ..inotify import Inotify

    assert lane.profile.name == 'production-local-fixture'
    state = lane.lane_dir / 'state'
    (state / 'obs137-synthetic').write_text('isolated-test-only')
    python = '/workspace/obs/.venv/bin/python'
    resolved = await lane.exec(python, '-c', 'from obs_agent.config import resolve_model_context; print(resolve_model_context("glm").model)',
                               env={'PYTHONPATH': lane.info['code_dir']+'/src'})
    assert resolved['rc'] == 0
    model = resolved['stdout'].strip()
    assert model.startswith('local-sparks-glm-')
    fixture = str(Path(lane.manifest['harness_root'])/'tests/e2e/harness/obs137_loopback.py')
    watch = Inotify()
    loop = asyncio.get_running_loop()
    changed = asyncio.Event()
    try:
        watch.add_watch(str(state))
        def ready():
            watch.read()
            changed.set()
        loop.add_reader(watch.fileno(), ready)
        await lane._ctl.call('POST','/exec',{'argv':['/usr/bin/env','-i','PATH=/usr/bin:/bin',python,fixture,model,mode],
                                             'background':True},timeout=15)
        async with asyncio.timeout(30):
            while not (state/'obs137-ready').exists():
                changed.clear()
                await changed.wait()
    finally:
        loop.remove_reader(watch.fileno())
        watch.close()
    return model


async def test_memory_workloads(lane):
    model = await loopback(lane, 'measure')
    p = _Probe(lane)
    assert p.canary
    p.write(percentage=100, models=[model], routes=['local'], new_sessions_only=False)
    # The root is reasoning-only. Launch actual workers for the file tools.
    root = await lane.turn(await lane.new_topic('Probe owner'), 'Local fixture ready')
    team, parent = root.end['team'], root.end['agent_name']
    state = lane.lane_dir / 'state'
    for tag in ('small', 'medium', 'large', 'pair', 'history'):
        await _wait_reaped(lane)
        mark = lane.events.mark()
        launch = await lane.control('--json', '--as', 'e2e137', 'launch', '--parent-team', team, '--parent', parent,
                                    '--name', 'Fixture '+tag, '--fresh', '--model', 'glm', '--no-notify-parent',
                                    '--prompt', 'SYNTH_'+tag)
        assert launch['rc'] == 0, launch
        response = json.loads(launch['stdout'])
        assert response['ok'], response
        child = next(s.split(':',1)[1].strip() for s in response['text'].splitlines() if s.startswith('agent_name:'))
        turn = await lane.wait('turn_end',agent=child,after=mark,timeout=120)
        assert turn.get('cli_path') == p.canary and not turn['failed']
        result = json.loads((state/'obs137-memory.jsonl').read_text().splitlines()[-1])
        assert result['label'] == tag and result['success'], result
    await _wait_reaped(lane)
    mark = lane.events.mark()
    sent = await lane.control('--json','--as','e2e137','message','--team',team,'--to',child,'--text','SYNTH_replay')
    assert sent['rc'] == 0 and json.loads(sent['stdout'])['ok']
    replay = await lane.wait('turn_end',agent=child,after=mark,timeout=120)
    assert replay['session_id'] == turn['session_id'] and replay.get('cli_path') == p.canary
    assert not replay['failed']
    samples = [json.loads(x) for x in (state/'obs137-memory.jsonl').read_text().splitlines()]
    assert [s['label'] for s in samples] == ['small','medium','large','pair','history']
    assert all(s['success'] and s['samples'] >= 2 for s in samples)
    assert json.loads((state/'obs137-replay.json').read_text())['ok']


async def test_glob_exact_parity(lane):
    model = await loopback(lane, 'parity')
    p = _Probe(lane)
    assert p.canary
    p.write(percentage=100, models=[model], routes=['local'], new_sessions_only=False)
    root = await lane.turn(await lane.new_topic('Glob parity owner'), 'Local fixture ready')
    team, parent = root.end['team'], root.end['agent_name']
    state = lane.lane_dir / 'state'
    for tag in ('ties', 'missing', 'filelink', 'dirlink', 'nested', 'lowfd'):
        await _wait_reaped(lane)
        mark = lane.events.mark()
        launch = await lane.control('--json', '--as', 'e2e138', 'launch', '--parent-team', team, '--parent', parent,
                                    '--name', 'Parity '+tag, '--fresh', '--model', 'glm', '--no-notify-parent',
                                    '--prompt', 'PARITY_'+tag)
        assert launch['rc'] == 0, launch
        response = json.loads(launch['stdout'])
        assert response['ok'], response
        child = next(s.split(':',1)[1].strip() for s in response['text'].splitlines() if s.startswith('agent_name:'))
        turn = await lane.wait('turn_end', agent=child, after=mark, timeout=120)
        assert turn.get('cli_path') == p.canary and not turn['failed']
    records = [json.loads(x) for x in (state/'obs138-parity.jsonl').read_text().splitlines()]
    assert [r['tag'] for r in records] == ['ties', 'missing', 'filelink', 'dirlink', 'nested', 'lowfd']
    assert all(not r['rg'] for r in records)
    def text(content):
        if isinstance(content, str):
            return content
        return ''.join(x['text'] for x in content if x.get('type') == 'text')
    result = {r['tag']: text(r['content']) for r in records}
    base = '/tmp/obs137/parity/'
    expected_ties = [base+'.hidden.txt', base+'filelink.txt'] + [base+f'n{i:03}.txt' for i in range(98)]
    expected_ties.append('(Results are truncated. Consider using a more specific path or pattern.)')
    lowfd = json.loads((state/'obs138-lowfd.json').read_text())
    assert lowfd['soft'] == lowfd['max_fd_before'] + 9 and lowfd['depth'] == 40
    deep = '/tmp/obs137/lowfd'
    expected_deep = sorted(deep + '/d'*i + '/value.needle' for i in range(41))
    assert result == {'ties': '\n'.join(expected_ties), 'missing': 'No files found',
                      'filelink': base+'filelink.txt', 'dirlink': 'No files found',
                      'nested': base+'nested/only.needle', 'lowfd': '\n'.join(expected_deep)}, result


async def test_production_resume(lane):
    if lane.profile.name == 'production-local-fixture':
        await loopback(lane, 'resume')
    p = _Probe(lane)
    assert p.canary and not p.file.exists()
    target = lane.run_dir / "tests" / lane.name / "production-resume.json"
    target.parent.mkdir(parents=True, exist_ok=True)
    route = lane.profile.route
    cases = {}
    try:
        for variant in ("unrecorded", "recorded"):
            if variant == "recorded":
                p.write(percentage=0, models=[model], routes=[route])
            token = "L" + uuid.uuid4().hex[:8].upper()
            topic = await lane.new_topic(f"legacy {variant} {token}")
            born = await lane.turn(topic, f"Remember the codeword {token}. Reply only RECORDED.")
            assert not born.end["failed"] and "RECORDED" in born.text
            assert not born.end.get("cli_path")
            sid = born.end["session_id"]
            _, model = p.idle_seconds(sid)
            before = p.record(sid)
            if variant == "unrecorded":
                assert before is None
            else:
                assert before and before["cli_path"] is None
            cases[variant] = {"id": sid, "model": model, "runtime_before": born.end.get("cli_runtime")}
            config = dict(models=[model], routes=[route], percentage=100, existing_when_cold=False,
                          new_sessions_only=False)
            ask = "Reply with only the exact codeword I gave you, no tools."
            for step in ("move", "sticky", "rollback"):
                await _wait_reaped(lane)
                if step == "rollback":
                    config["percentage"] = 0
                p.write(**config)
                p.new_window()
                started = time.time()
                turn = await lane.turn(topic, ask)
                rec = p.record(sid)
                lines = p.lines(sid)
                actual = turn.end.get("cli_path")
                rows = [r for r in p.usage_rows(sid) if r["ts"] >= started - 1]
                cases[variant][step] = {"path": actual, "reason": lines[-1][1] if lines else None,
                                        "same_id": turn.end.get("session_id") == sid, "recall": token in turn.text,
                                        "usage": [{k: r.get(k) for k in ("total", "cache_read", "cache_rate")} for r in rows]}
                assert turn.end["session_id"] == sid and not turn.end["failed"]
                assert token in turn.text and lines and rec
                expected = None if step == "rollback" else p.canary
                assert actual == rec["cli_path"] == expected, cases[variant]
                if expected:
                    assert rec["assignment"] == "percentage" and rec["percentage"] == 100
                    assert lines[-1][0].startswith("obs-cli:")
                else:
                    assert lines[-1][0].startswith("bundled-")
        await _wait_reaped(lane)
        p.write(percentage=100, models=[model], routes=[route], new_sessions_only=False)
        fresh = await lane.turn(await lane.new_topic(), "Reply exactly FRESH_OK. No tools.")
        assert "FRESH_OK" in fresh.text and not fresh.end["failed"]
        assert fresh.end["cli_path"] == p.canary
        cases["new_session"] = fresh.end["cli_path"]
    finally:
        target.write_text(json.dumps(cases, indent=2) + "\n")
