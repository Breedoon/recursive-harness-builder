"""Combined OBS release smoke; run only in the isolated E2E harness.

One lane, after host-memory clearance:
    deploy/obs-e2e/obs-e2e run --code <candidate-worktree> --lanes 1 \\
        --lane-memory-mib 12288 --suite release-combined --profile release-smoke

The 20-active-agent queue test and actual CLI OOM mechanism must use the current
bundle candidate and host-approved run-owned isolation; the test vehicle is not
release-ready until both are included and tested.

Bash fixtures (cap holders, the OOM holder) run in executor children started through the
lane's control socket, never in root topics: the lane's default root guard is reasoning-only
and denies Bash, and it is left as it is.
"""
from __future__ import annotations

import asyncio
import contextlib
from datetime import datetime, timezone
import importlib.util
import json
import os
import re
import shutil
import time
import uuid
from pathlib import Path

import pytest

from tests.e2e.harness.events import FileTail, WaitTimeout
from tests.e2e.harness.identity import lane_identity
from tests.e2e.harness.inotify import Inotify
from tests.e2e.harness.suites import (test_child_routes, test_cli_cap_human, test_evc_lifecycle,
                                      test_obs22_agent_shapes)
from tests.e2e.harness.suites.test_tap_fail_open import _messages, _until_changed

pytestmark = [pytest.mark.suite("release-combined"), pytest.mark.needs(credential=("dev", "sub"))]
PYTHON = "/workspace/obs/.venv/bin/python"


def _assert_resumed_prefix(lane, session, previous_end):
    rows = sorted((r for r in lane.reqlog() if r.get("session_id") == session
                   and r.get("http_status") == 200 and "/count_tokens" not in r.get("path", "")),
                  key=lambda r: r.get("ts", 0))
    before = [r for r in rows if r.get("ts", 0) <= previous_end]
    after = [r for r in rows if r.get("ts", 0) > previous_end]
    assert before and after, "missing wire-request evidence across idle resume"
    spec = importlib.util.spec_from_file_location("release_prefix_diff", Path(lane.info["code_dir"]) / "scripts/prefix_diff.py")
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    log_dir = str(lane.lane_dir / "logs/cache-proxy/requests")
    left, right = before[-1], after[0]
    a = module.load_request(left["req_id"], "wire", log_dir)
    b = module.load_request(right["req_id"], "wire", log_dir)
    result = module.diff_requests(a, b, left.get("upstream_beta"), right.get("upstream_beta"))
    assert result["classification"] in {"identical", "append", "tail-block-append"}, result["classification"]


async def test_busy_tools_inbox_followup_and_stop(lane):
    nonce = uuid.uuid4().hex[:8].upper()
    root = lane.lane_dir / "vault" / ("release-tools-" + nonce)
    root.mkdir()
    for number in range(20):
        (root / f"{number:02d}.txt").write_text(f"fixture-{number}-{nonce}\n")
    topic = await lane.new_topic("release busy " + nonce)
    primed = await lane.turn(topic, f"Reply exactly READY-{nonce}; use no tools.")
    assert f"READY-{nonce}" in primed.text and primed.end.get("session_id"), primed.end
    session = primed.end["session_id"]
    paths = [f"/workspace/runtime/git/obs-vault-active/{root.name}/{number:02d}.txt" for number in range(20)]
    sent = await lane.send(topic, "Call Read exactly once on each path below, in order, one tool call at a time. "
                           "Do not combine calls, skip paths, or use another tool. Then reply DONE.\n" + "\n".join(paths))
    start = await lane.wait("turn_start", match={"trigger_message_id": sent.message_id})
    cursor = float(start["ts"])
    seen = set()
    followup = None
    inbox_at = None
    interrupted = False
    try:
        async with asyncio.timeout(240):
            while len(seen) < 18:
                event = await lane.wait("jsonl_append", match={"session_id": session, "type": "assistant"}, after=cursor)
                cursor = event
                blocks = (event["row"].get("message") or {}).get("content") or []
                calls = [block for block in blocks if isinstance(block, dict) and block.get("type") == "tool_use"
                         and block.get("name") == "Read" and (block.get("input") or {}).get("file_path") in paths]
                assert len(calls) <= 1, "fixture requires sequential, not parallel, Read calls"
                seen.update(block["input"]["file_path"] for block in calls)
                assert not lane.find("turn_end", agent=topic, after=start), "workload ended before injections"
                if len(seen) >= 4 and followup is None:
                    inbox_mark = lane.events.mark()
                    result = await lane.control("--json", "--as", "release-smoke", "message", "--team", primed.end["team"],
                                                "--to", primed.end["agent_name"], "--text", f"Record inbox token INBOX-{nonce}.")
                    response = json.loads(result.get("stdout") or "{}")
                    assert result["rc"] == 0 and response.get("ok"), response
                    notice = await lane.wait("inbox_delivered", agent=primed.end["agent_name"],
                                             after=inbox_mark, timeout=30)
                    assert notice.get("mode") != "post_stop", notice
                    inbox_at = len(seen)
                    followup = False
                if len(seen) >= 8 and followup is False:
                    followup = await lane.send(topic, f"Reply exactly USER-ACK-{nonce}.")
            assert followup and not lane.find("turn_end", agent=topic, after=start), "follow-up was not sent mid-turn"
            stop = await lane.command(topic, "/stop")
            interrupted = True
            end, cleanup = await asyncio.gather(
                lane.wait("turn_end", match={"trigger_message_id": sent.message_id}, after=start, timeout=120),
                lane.wait("stop_cleanup", agent=topic, after=start, timeout=120),
            )
            assert end["ts"] >= start["ts"] and cleanup.get("survivors") == 0, (end, cleanup)
            assert stop.message_id > followup.message_id
            known_failures = []
            try:
                await asyncio.wait_for(_until_changed(lane, lambda: _messages(lane, topic, followup, f"USER-ACK-{nonce}")), 90)
            except TimeoutError:
                messages = await lane.telegram.messages(topic, since=followup, from_bot=True)
                text = "\n".join(item.get("text") or "" for item in messages)
                if re.search(r"interrupted;\s+[1-9]\d*\s+queued messages discarded", text):
                    known_failures.append("stop reported discarded queued messages")
                else:
                    raise AssertionError("queued follow-up did not receive an acknowledgement")
            inbox = lane._jsonl_tail(session).log.find("jsonl_append", after=float(start["ts"]))
            if not any(f"INBOX-{nonce}" in json.dumps(row.get("row")) for row in inbox):
                assert inbox_at is not None and len(seen) >= inbox_at + 4, "insufficient tool boundaries to classify missing inbox delivery"
                known_failures.append("inbox remained undelivered across four tool boundaries")
            if known_failures:
                pytest.xfail("vault-b22t: " + "; ".join(known_failures))
    finally:
        if not interrupted:
            await lane.command(topic, "/stop")


async def test_inbox_reaches_agent_between_tool_calls(lane):
    nonce = uuid.uuid4().hex[:8].upper()
    root = lane.lane_dir / "vault" / ("release-inbox-" + nonce)
    root.mkdir()
    for number in range(20):
        (root / f"{number:02d}.txt").write_text(f"fixture-{number}-{nonce}\n")
    topic = await lane.new_topic("release inbox " + nonce)
    first = await lane.turn(topic, f"Reply exactly READY-{nonce}; use no tools.")
    assert f"READY-{nonce}" in first.text and first.end.get("session_id"), first.end
    session = first.end["session_id"]
    paths = [f"/workspace/runtime/git/obs-vault-active/{root.name}/{number:02d}.txt" for number in range(20)]
    sent = await lane.send(topic, "Call Read exactly once on each path in order, one tool call at a time; "
                           "then reply DONE. Do not use any other tool.\n" + "\n".join(paths))
    start = await lane.wait("turn_start", match={"trigger_message_id": sent.message_id})
    cursor = float(start["ts"])
    seen, queued_at = set(), None
    try:
        async with asyncio.timeout(240):
            while len(seen) < 18:
                event = await lane.wait("jsonl_append", match={"session_id": session, "type": "assistant"}, after=cursor)
                cursor = event
                blocks = (event["row"].get("message") or {}).get("content") or []
                calls = [block for block in blocks if isinstance(block, dict) and block.get("type") == "tool_use"
                         and block.get("name") == "Read" and (block.get("input") or {}).get("file_path") in paths]
                assert len(calls) <= 1, "fixture requires sequential, not parallel, Read calls"
                seen.update(block["input"]["file_path"] for block in calls)
                assert not lane.find("turn_end", agent=topic, after=start), "workload ended before the boundary check"
                if len(seen) >= 4 and queued_at is None:
                    mark = lane.events.mark()
                    result = await lane.control("--json", "--as", "release-smoke", "message", "--team", first.end["team"],
                                                "--to", first.end["agent_name"], "--text", f"Record inbox token INBOX-{nonce}.")
                    response = json.loads(result.get("stdout") or "{}")
                    assert result["rc"] == 0 and response.get("ok"), response
                    notice = await lane.wait("inbox_delivered", agent=first.end["agent_name"], after=mark, timeout=30)
                    assert notice.get("mode") != "post_stop", notice
                    queued_at = len(seen)
                if queued_at is not None:
                    rows = lane._jsonl_tail(session).log.find("jsonl_append", after=float(start["ts"]))
                    if any(f"INBOX-{nonce}" in json.dumps(row.get("row")) for row in rows):
                        return
                    if len(seen) >= queued_at + 4:
                        pytest.xfail("vault-b22t: inbox notice remained undelivered across four tool boundaries")
            raise AssertionError("no inbox boundary verdict after the tool workload")
    finally:
        if not lane.find("turn_end", agent=topic, after=start):
            await lane.command(topic, "/stop")


async def test_burst_child_routes(lane):
    mark = lane.events.mark()
    await test_child_routes.test_burst_of_children_all_routable_then_loud_teardown(lane)
    builds = lane.find("session_build", after=mark)
    children = {e.get("agent_name") for e in builds if "routing-child-" in str(e.get("agent_name"))
                or "explicit-name-" in str(e.get("agent_name"))}
    assert len(children) >= 10, children
    records = [json.loads(line) for line in (lane.lane_dir / "cli-processes.jsonl").read_text().splitlines() if line.strip()]
    captured = {r.get("agent_name") for r in records if r.get("agent_name") in children}
    identities = {(r["pid"], r["start"]) for r in records if r.get("agent_name") in children}
    assert children <= captured, {"missing_child_processes": sorted(children - captured)}
    deadline = asyncio.get_running_loop().time() + 30
    while True:  # obs-e2e-lint: allow (kernel process exits have no tap event)
        live = [r for r in await lane.procs() if (r["pid"], r["start"]) in identities and r["state"] not in {"Z", "X"}]
        if not live:
            break
        assert asyncio.get_running_loop().time() < deadline, {"idle_child_clis": live}
        await asyncio.sleep(1)  # obs-e2e-lint: allow (bounded process-identity poll)
    target = next(name for name in children if "routing-child-2-" in str(name))
    prior = lane.find("turn_end", agent=target, after=mark)[-1]
    session = prior.get("session_id")
    assert session, prior
    nonce = uuid.uuid4().hex[:8].upper()
    wake_mark = lane.events.mark()
    result = await lane.control("--json", "--as", "release-smoke", "message", "--team", prior["team"],
                                "--to", target, "--text", f"Reply in your topic exactly CHILD-RESUMED-{nonce}.")
    response = json.loads(result.get("stdout") or "{}")
    assert result["rc"] == 0 and response.get("ok"), response
    notice = await lane.wait("inbox_delivered", agent=target, after=wake_mark, timeout=120)
    assert notice.get("mode") == "wake", notice
    resumed = await lane.wait("turn_end", agent=target, after=notice, timeout=180)
    assert resumed.get("session_id") == session and not resumed.get("failed"), resumed
    await _until_changed(lane, lambda: _messages(lane, prior["topic_id"], None, f"CHILD-RESUMED-{nonce}"))
    _assert_resumed_prefix(lane, session, prior["ts"])


_CAP_HOLDER = r'''
import os, select, sys
root, index = sys.argv[1], int(sys.argv[2])
fd = os.open(f'{root}-{index}.fifo', os.O_RDWR | os.O_NONBLOCK)
try:
    with open(f'{root}-{index}.ready', 'w') as f: f.write('ready')
    ready, _, _ = select.select([fd], [], [], 600)
    if not ready: raise TimeoutError('cap fixture was not released')
    os.read(fd, 1)
finally:
    os.close(fd)
'''

_CAP_MONITOR = r'''
import os, sys, time
root = sys.argv[1]
limit = 10 * 1024**3 + 512 * 1024**2
while not os.path.exists(root + '.monitor-stop'):
    with open('/sys/fs/cgroup/memory.current') as f: current = int(f.read())
    with open('/sys/fs/cgroup/memory.peak') as f: peak = int(f.read())
    if current >= limit or peak >= limit:
        with open(root + '.abort', 'w') as f: f.write(f'current={current} peak={peak}')
        for i in range(20):
            try:
                fd = os.open(f'{root}-{i}.fifo', os.O_WRONLY | os.O_NONBLOCK)
                os.write(fd, b'x')
                os.close(fd)
            except OSError:
                pass
        break
    time.sleep(1)
'''


_EXECUTOR_HOOKS = {"PreToolUse": "Projects/Personal Projects/Agentic/Agentic Fractals/hooks/executor_guard.py::check"}


async def _parent(lane, label, nonce):
    topic = await lane.new_topic(f"{label} {nonce}")
    ready = await lane.turn(topic, f"Reply exactly READY-{nonce}; use no tools.")
    assert f"READY-{nonce}" in ready.text and ready.end.get("team") and ready.end.get("agent_name"), ready.end
    return ready.end


async def _launch_executor(lane, parent_end, name, prompt, launched):
    """Start a child with the executor guard through the lane's control socket; return its turn_start.

    Root topics run the lane's default reasoning-only PreToolUse guard (new_chat_guard), which denies
    Bash, so a Bash fixture sent to a root topic never runs (run 20261203T161000Z-855abc). The guard
    stays as it is; the fixture runs in an executor child instead, the launch test_evc_lifecycle
    already uses. A control launch needs no parent model turn, but the parent IS woken (trigger
    ``none``) once the child goes idle: run 20261203T180649Z-c6c22c shows it for the valve parent
    (15.2 s after the child's turn_end) and the OOM parent (4.9 s after). A case that restarts or
    measures the lane after a child finishes must allow for that wake (_settle_parent_wake,
    _no_live_cli). The child is recorded in ``launched`` as soon
    as the launch returns, before its turn_start is awaited, so cleanup also reaches a child that
    starts late or never reports a start.
    """
    mark = lane.events.mark()
    result = await lane.control("--json", "--as", "release-smoke", "launch", "--parent-team", parent_end["team"],
                                "--parent", parent_end["agent_name"], "--name", name, "--fresh", "--effort", "low",
                                "--hooks", json.dumps(_EXECUTOR_HOOKS), "--prompt", prompt)
    assert result["rc"] == 0, result
    response = json.loads(result["stdout"])
    assert response["ok"], response
    child = {key.strip(): value.strip() for line in response["text"].splitlines()
             for key, separator, value in [line.partition(":")] if separator}
    assert child.get("agent_name") and child.get("team_name"), child
    record = {"agent_name": child["agent_name"], "team_name": child["team_name"], "mark": mark, "start": None}
    launched.append(record)
    record["start"] = await lane.wait("turn_start", agent=child["agent_name"], after=mark, timeout=120)
    return record["start"]


def _fixture_prompt(task):
    return "Role: executor. Isolated E2E fixture only; no exploration, registration or helpers. " + task


def _hold_prompt(command, reply):
    return _fixture_prompt(f"Call Bash exactly once in the foreground with command `{command}` and timeout 600000. "
                           f"When it returns, reply exactly {reply}. Use no other tool.")


def _child_topic(lane, record):
    if record.get("start") is not None and record["start"].get("topic_id") is not None:
        return int(record["start"]["topic_id"])
    connection = lane.state_db()
    try:
        row = connection.execute("SELECT child_thread_id FROM team_worker_state WHERE team_name=? AND agent_name=?",
                                 (record["team_name"], record["agent_name"])).fetchone()
    finally:
        connection.close()
    return int(row[0]) if row and row[0] else None


async def _stop_unfinished(lane, launched, timeout=30):
    """Let launched fixture children finish after release; /stop those that do not, including
    children whose turn_start never arrived. Returns error descriptions."""
    def since(record):
        return record["start"] if record.get("start") is not None else record["mark"]
    await asyncio.gather(*(lane.wait("turn_end", agent=r["agent_name"], after=since(r), timeout=timeout)
                           for r in launched), return_exceptions=True)
    errors, pending = [], []
    for record in launched:
        if lane.find("turn_end", agent=record["agent_name"], after=since(record)):
            continue
        topic = _child_topic(lane, record)
        if topic is None:
            errors.append(f"no topic recorded for {record['agent_name']}")
        else:
            pending.append(topic)
    results = await asyncio.gather(*(lane.command(topic, "/stop") for topic in pending), return_exceptions=True)
    return errors + [type(result).__name__ for result in results if isinstance(result, Exception)]


async def _settle_parent_wake(lane, parent_end, after, *, required, start_timeout=90, quiet=45, end_timeout=180):
    """Let the parent's wakes for finished children run to their turn_end before OBS restarts or the
    lane is measured or torn down.

    A child whose launched turn ends wakes its parent (trigger ``none``, "queued updates arrived while
    idle"). Run 20261203T180649Z-c6c22c, every case where time allowed it:
    - valve iteration 2: the wake came 15.2 s after valve A's turn_end, waited for the cap-1 slot and
      was cut 2.6 s later by _lane_obs_env's restart, a session_build with no CLI or turn_end;
    - OOM priming: 4.9 s after the child's turn_end;
    - valve iteration 1 and the direct-human case: the restart came 0.5 s after the child's turn_end,
      before any wake could start, so those runs show nothing either way.
    The OOM child's later, message-triggered turn (18:27:05-14) was followed by no parent wake in the
    24 s before the test ended, so a wake is evidenced only for a launched child's turn ending.

    ``required=True`` (a launched child's turn just ended): no wake within ``start_timeout`` fails as
    a lost notification rather than passing. ``required=False`` (later child turns): absence is
    allowed, but a wake that does start is still settled and must succeed. After each wake's
    turn_end, a further wake starting within ``quiet`` seconds (several children's notices can
    arrive one after another) is settled too. Returns the last wake's turn_end, or None.
    """
    agent = parent_end["agent_name"]
    try:
        wake = await lane.wait("turn_start", agent=agent, match={"trigger": "none"}, after=after, timeout=start_timeout)
    except WaitTimeout:
        if required:
            raise AssertionError({"parent_not_woken": agent, "after_child_turn_end": after.get("ts"),
                                  "waited_s": start_timeout}) from None
        return None
    while True:
        end = await lane.wait("turn_end", agent=agent, after=wake, timeout=end_timeout)
        assert end.get("failed") is False, {"parent_wake_failed": end}
        try:
            wake = await lane.wait("turn_start", agent=agent, after=end, timeout=quiet)
        except WaitTimeout:
            return end


_RELEASE_ONE = ("import os,sys\ntry:\n f=os.open(sys.argv[1],os.O_WRONLY|os.O_NONBLOCK); os.write(f,b'x'); os.close(f)\n"
                "except OSError: pass")


async def test_twenty_active_agents_queue_and_idle_cleanup(lane):
    assert lane.profile.name == "release-smoke" and lane.profile.lane_env.get("OBS_CLAUDE_LIVE_PROCESS_CAP") == "20"
    assert lane.manifest["requested_lanes"] == 1 and lane.manifest["flags"]["lane_memory_mib"] == 12288
    preexisting = await _live_cli_identities(lane)
    nonce = uuid.uuid4().hex[:8].upper()
    name = "release-cap-" + nonce
    local = lane.lane_dir / "state" / name
    inside = "/workspace/runtime/state/" + name
    helper = lane.lane_dir / "state" / (name + ".py")
    helper.write_text(_CAP_HOLDER)
    make = ("import os,sys; p=sys.argv[1]; "
            "[os.mkfifo(f'{p}-{i}.fifo',0o600) for i in range(20)]")
    prepared = await lane.exec(PYTHON, "-c", make, inside)
    assert prepared["rc"] == 0, prepared
    guard = await lane._ctl.call("POST", "/exec", {"argv": [PYTHON, "-c", _CAP_MONITOR, inside], "background": True})
    assert guard.get("pid"), guard
    samples, holders, launched = [], [], []
    parent = None
    waiter_topic = None
    waiter = None
    completed = False
    tail = None
    release = ("import os,sys; p=sys.argv[1]; "
               "[(lambda fd:(os.write(fd,b'x'),os.close(fd)))(os.open(f'{p}-{i}.fifo',os.O_WRONLY|os.O_NONBLOCK)) "
               "for i in map(int,sys.argv[2:])]")
    release_all = ("import os,sys; p=sys.argv[1]\n"
                   "for i in range(20):\n"
                   " try:\n  fd=os.open(f'{p}-{i}.fifo',os.O_WRONLY|os.O_NONBLOCK); os.write(fd,b'x'); os.close(fd)\n"
                   " except OSError: pass\n")
    async def memory_sample(stage):
        command = ("import json,pathlib; p=pathlib.Path('/sys/fs/cgroup'); "
                   "print(json.dumps({k:int((p/k).read_text()) for k in "
                   "('memory.current','memory.peak','memory.max','memory.swap.max')}))")
        result = await lane.exec(PYTHON, "-c", command)
        assert result["rc"] == 0, result
        values = json.loads(result["stdout"])
        assert values["memory.max"] == 12288 * 1024 * 1024 and values["memory.swap.max"] == 0, values
        samples.append({"stage": stage, **values})
        assert max(values["memory.current"], values["memory.peak"]) < 10 * 1024**3 + 512 * 1024**2, values
        assert not Path(str(local) + ".abort").exists(), "lane memory guard aborted the ramp"
        assert any(p["pid"] == guard["pid"] and p["state"] not in {"Z", "X"} for p in await lane.procs()), "lane memory monitor stopped"
        return values
    try:
        parent = await _parent(lane, "release cap parent", nonce)
        # Baseline with no CLI alive, so per-holder growth is not understated by the parent's CLI.
        await _no_live_cli(lane, "a CLI was still live at the cap ramp baseline", preexisting=preexisting)
        baseline = await memory_sample(0)
        for upper in (5, 10, 20):
            for i in range(len(holders), upper):
                command = f"python3 {inside}.py {inside} {i}"
                holders.append(await _launch_executor(lane, parent, f"Release cap {i} {nonce}",
                                                      _hold_prompt(command, f"CAP-{nonce}-{i}"), launched))
            async def stage_ready():
                if Path(str(local) + ".abort").exists():
                    raise AssertionError("lane memory guard aborted the ramp")
                return all(Path(f"{local}-{i}.ready").exists() for i in range(upper))
            await _until_changed(lane, stage_ready)
            values = await memory_sample(upper)
            # Project from memory.current, not memory.peak: the lane's peak is cumulative since the
            # lane started, so earlier cases' spikes pollute both the baseline and each stage.
            # memory_sample still holds absolute current and peak under the threshold.
            current = values["memory.current"]
            per_holder = max(0, current - baseline["memory.current"]) / upper
            projected = current + per_holder * (20 - upper)
            samples[-1]["per_holder_current"] = per_holder
            samples[-1]["projected_current_at_20"] = projected
            assert projected < 10 * 1024**3 + 512 * 1024**2, {"stage": upper, "projected_current": projected}
        agents = {start["agent_name"] for start in holders}
        assert len(agents) == 20, agents
        captured = [json.loads(line) for line in (lane.lane_dir / "cli-processes.jsonl").read_text().splitlines() if line.strip()]
        identities = {(r["pid"], r["start"]) for r in captured if r.get("agent_name") in agents}
        live = [r for r in await lane.procs() if (r["pid"], r["start"]) in identities and r["state"] not in {"Z", "X"}]
        live_ids = {(r["pid"], r["start"]) for r in live}
        live_agents = {r.get("agent_name") for r in captured if (r["pid"], r["start"]) in live_ids}
        assert len(live) == 20 and live_agents == agents, {"live": live, "agents": live_agents}
        log = lane.lane_dir / "logs" / "telegram-prod.log"
        waiter_topic = await lane.new_topic("release cap waiter " + nonce)
        cap_wait = asyncio.get_running_loop().create_future()
        def line(text, _seen):
            if ("[cli_cap] cap=20 " in text and f"thread_id={waiter_topic.topic_id}" in text
                    and " waits" in text and not cap_wait.done()):
                cap_wait.set_result(text)
        tail = FileTail(log, line)
        tail.offset = log.stat().st_size
        tail.start()
        mark = lane.events.mark()
        waiter = await lane.send(waiter_topic, f"Reply exactly CAP-WAITER-{nonce}; use no tools.")
        waiter_start = await lane.wait("turn_start", match={"trigger_message_id": waiter.message_id}, after=mark)
        await asyncio.wait_for(cap_wait, 120)
        pre_release_records = [json.loads(line) for line in (lane.lane_dir / "cli-processes.jsonl").read_text().splitlines() if line.strip()]
        assert not any(row.get("agent_name") == waiter_start["agent_name"] for row in pre_release_records), "21st CLI started while cap was full"
        released_at = time.time()
        opened = await lane.exec(PYTHON, "-c", release, inside, "0")
        assert opened["rc"] == 0, opened
        waiter_end = await lane.wait("turn_end", match={"trigger_message_id": waiter.message_id}, after=mark, timeout=180)
        assert not waiter_end.get("failed") and waiter_end["ts"] >= released_at, waiter_end
        replies = await lane.telegram.messages(waiter_topic, since=waiter, from_bot=True)
        assert any(f"CAP-WAITER-{nonce}" in (m.get("text") or "") for m in replies), replies
        all_released = await lane.exec(PYTHON, "-c", release_all, inside)
        assert all_released["rc"] == 0, all_released
        holder_ends = []
        for start in holders:
            end = await lane.wait("turn_end", agent=start["agent_name"], after=start, timeout=180)
            assert not end.get("failed"), end
            holder_ends.append(end)
        # Each holder's launched turn ending wakes the parent; settle those wakes before the idle
        # check and before the next case's _lane_obs_env restart can cut one. Holder 0 was released
        # alone, earlier, so the batch starts at the first of holders 1-19 to end; notices arriving
        # while a wake runs can join it, hence no per-holder wake count, but some wake must follow.
        await _settle_parent_wake(lane, parent, min(holder_ends[1:], key=lambda e: e["_index"]), required=True)
        deadline = asyncio.get_running_loop().time() + 30
        while True:  # obs-e2e-lint: allow (kernel process exits have no tap event)
            survivors = [p for p in await lane.procs() if (p["pid"], p["start"]) in identities and p["state"] not in {"Z", "X"}]
            if not survivors:
                break
            assert asyncio.get_running_loop().time() < deadline, {"idle_cli_survivors": survivors}
            await asyncio.sleep(1)  # obs-e2e-lint: allow (bounded process-identity poll)
        after = await memory_sample("idle")
        assert after["memory.current"] < samples[-2]["memory.current"], {"stages": samples}
        completed = True
    finally:
        if tail is not None:
            tail.close()
        release_result = await lane.exec(PYTHON, "-c", release_all, inside)
        stop_errors = []
        if not completed:
            stop_errors = await _stop_unfinished(lane, launched)
            if parent is not None:
                with contextlib.suppress(AssertionError):  # the body's own failure is the one reported
                    await _settle_parent_wake(lane, parent, parent, required=False)
            if waiter is not None:
                try:
                    await lane.wait("turn_end", match={"trigger_message_id": waiter.message_id}, timeout=30)
                except Exception:
                    try:
                        await lane.command(waiter_topic, "/stop")
                    except Exception as exc:
                        stop_errors.append(type(exc).__name__)
        monitor_stop = await lane.exec(PYTHON, "-c", "import pathlib,sys; pathlib.Path(sys.argv[1]).touch()", inside + ".monitor-stop")
        proof = lane.run_dir / "tests" / lane.name / "active-cap-memory.json"
        proof.parent.mkdir(parents=True, exist_ok=True)
        proof.write_text(json.dumps({"samples": samples, "guard_abort": Path(str(local) + ".abort").exists(),
                                     "holders": [r["agent_name"] for r in launched],
                                     "cleanup_errors": stop_errors}, indent=2))
        assert release_result["rc"] == 0 and monitor_stop["rc"] == 0 and not stop_errors, "cap fixture cleanup failed"


_ENV_KEYS = ("OBS_CLAUDE_LIVE_PROCESS_CAP", "OBS_CLAUDE_KILL_ON_IDLE", "OBS_CLAUDE_CAP_OVERFLOW_AFTER_SECONDS",
             "OBS_CLAUDE_CAP_OVERFLOW_MIN_AVAILABLE_GIB", "OBS_DIRECT_HUMAN_USER_IDS")


async def _daemon_env(lane, pid):
    code = ("import json,pathlib,sys; p=pathlib.Path('/proc')/sys.argv[1]/'environ'; "
            "pairs=[x.partition(b'=') for x in p.read_bytes().split(b'\\0') if b'=' in x]; "
            "d={k.decode():v.decode() for k,_,v in pairs}; print(json.dumps({k:d.get(k) for k in sys.argv[2:]}))")
    result = await lane.exec(PYTHON, "-c", code, str(pid), *_ENV_KEYS)
    assert result["rc"] == 0, result
    return json.loads(result["stdout"])


async def _reload_lane_supervisor(lane, old_pid):
    config = str(lane.lane_dir / "supervisor/supervisord.conf")
    for args in (("reread",), ("update", "obs-telegram-prod")):
        result = await lane.exec("supervisorctl", "-c", config, *args, timeout=90)
        assert result["rc"] == 0, result
    async with asyncio.timeout(90):
        while True:
            ready = await lane.ready()
            if ready.get("obs") == "RUNNING" and ready.get("proxy_healthy") and ready.get("obs_pid") not in (None, old_pid):
                return ready["obs_pid"]
            await lane._ctl_wait_change()


@contextlib.asynccontextmanager
async def _lane_obs_env(lane, baseline, overrides):
    """Run this lane's OBS with extra environment, then restore and verify the original."""
    config = lane.lane_dir / "supervisor/supervisord.conf"
    original = config.read_bytes()
    prefix, section = original.decode().split("[program:obs-telegram-prod]\n", 1)
    extra = "".join(f',{key}="{value}"' for key, value in overrides.items())
    replaced, count = re.subn(r"(?m)^environment=[^\n]*", lambda m: m.group(0) + extra, section, count=1)
    assert count == 1, "missing lane OBS supervisor environment"
    written = False
    try:
        before_pid = (await lane.ready())["obs_pid"]
        config.write_text(prefix + "[program:obs-telegram-prod]\n" + replaced)
        written = True
        pid = await _reload_lane_supervisor(lane, before_pid)
        actual = await _daemon_env(lane, pid)
        assert {key: actual.get(key) for key in overrides} == overrides, actual
        yield pid
    finally:
        if written:
            current_pid = (await lane.ready()).get("obs_pid")
            config.write_bytes(original)
            restored_pid = await _reload_lane_supervisor(lane, current_pid)
            assert config.read_bytes() == original and await _daemon_env(lane, restored_pid) == baseline, \
                "lane configuration was not restored"


async def test_overflow_valve_open_and_shut_in_one_lane(lane):
    initial = await lane.ready()
    baseline = await _daemon_env(lane, initial["obs_pid"])
    assert baseline["OBS_CLAUDE_LIVE_PROCESS_CAP"] == "20" and baseline["OBS_CLAUDE_KILL_ON_IDLE"] == "1", baseline
    for floor, outcome in (("0", "admitting route="), ("99999", "keeps waiting")):
        nonce = uuid.uuid4().hex[:8].upper()
        name = "release-valve-" + nonce
        local = lane.lane_dir / "state" / name
        inside = "/workspace/runtime/state/" + name
        (lane.lane_dir / "state" / (name + ".py")).write_text(_CAP_HOLDER)
        fifo = await lane.exec(PYTHON, "-c", "import os,sys; os.mkfifo(sys.argv[1],0o600)", inside + "-0.fifo")
        assert fifo["rc"] == 0, fifo
        overrides = {"OBS_CLAUDE_LIVE_PROCESS_CAP": "1", "OBS_CLAUDE_KILL_ON_IDLE": "1",
                     "OBS_CLAUDE_CAP_OVERFLOW_AFTER_SECONDS": "5", "OBS_CLAUDE_CAP_OVERFLOW_MIN_AVAILABLE_GIB": floor}
        async with _lane_obs_env(lane, baseline, overrides):
            tail = None
            launched = []
            parent = end_a = None
            settled = False
            try:
                parent = await _parent(lane, "valve parent", nonce)
                start_a = await _launch_executor(lane, parent, f"Valve A {nonce}",
                                                 _hold_prompt(f"python3 {inside}.py {inside} 0", f"A-{nonce}"), launched)
                async def ready():
                    return Path(str(local) + "-0.ready").exists()
                await _until_changed(lane, ready)
                topic_b = await lane.new_topic("valve B " + nonce)
                log = lane.lane_dir / "logs/telegram-prod.log"
                event = asyncio.get_running_loop().create_future()
                def on_line(text, _seen):
                    if "[cli_cap] cap=1 " in text and f"thread_id={topic_b.topic_id}" in text and outcome in text and not event.done():
                        event.set_result(text)
                tail = FileTail(log, on_line)
                tail.offset = log.stat().st_size
                tail.start()
                mark = lane.events.mark()
                sent_b = await lane.send(topic_b, f"Reply exactly B-{nonce}; use no tools.")
                start_b = await lane.wait("turn_start", match={"trigger_message_id": sent_b.message_id}, after=mark)
                await asyncio.wait_for(event, 90)
                if floor == "0":
                    end_b = await lane.wait("turn_end", match={"trigger_message_id": sent_b.message_id}, after=start_b, timeout=120)
                    assert not end_b.get("failed") and not lane.find("turn_end", agent=start_a["agent_name"], after=start_a), end_b
                else:
                    assert not lane.find("turn_end", agent=topic_b, after=start_b), "closed valve admitted the waiting turn"
                release = await lane.exec(PYTHON, "-c", "import os,sys; f=os.open(sys.argv[1],os.O_WRONLY|os.O_NONBLOCK); os.write(f,b'x'); os.close(f)", inside + "-0.fifo")
                assert release["rc"] == 0, release
                end_a = await lane.wait("turn_end", agent=start_a["agent_name"], after=start_a, timeout=120)
                assert not end_a.get("failed"), end_a
                if floor != "0":
                    end_b = await lane.wait("turn_end", match={"trigger_message_id": sent_b.message_id}, after=start_b, timeout=120)
                    assert not end_b.get("failed") and end_b["ts"] > end_a["ts"], (end_a, end_b)
                replies = await lane.telegram.messages(topic_b, since=sent_b, from_bot=True)
                assert any(f"B-{nonce}" in (m.get("text") or "") for m in replies), replies
                # A's completion wakes the parent; under cap 1 that wake waits for B's CLI to idle out.
                # Leaving _lane_obs_env restarts OBS, so let the wake finish first.
                await _settle_parent_wake(lane, parent, end_a, required=True)
                settled = True
            finally:
                if tail is not None:
                    tail.close()
                await lane.exec(PYTHON, "-c", _RELEASE_ONE, inside + "-0.fifo")
                await _stop_unfinished(lane, launched)
                if parent is not None and not settled:
                    with contextlib.suppress(AssertionError):  # the body's own failure is the one reported
                        await _settle_parent_wake(lane, parent, end_a or parent, required=False)


async def test_direct_human_message_bypasses_full_active_cap(lane):
    """P0 2026-12-03: Daniel's own message never waits on a cap full of background agents.

    Cap 1 is held by a background executor child blocked in a Bash call; the lane's test user is
    listed in OBS_DIRECT_HUMAN_USER_IDS, as Daniel is in production. The check itself is the
    standalone cli-cap-human one (test_cli_cap_human.assert_human_message_bypasses_full_cap).
    """
    initial = await lane.ready()
    baseline = await _daemon_env(lane, initial["obs_pid"])
    assert baseline["OBS_DIRECT_HUMAN_USER_IDS"] is None, baseline
    human = str(int(lane.manifest["userbot_id"]))
    nonce = uuid.uuid4().hex[:8].upper()
    name = "release-human-" + nonce
    local = lane.lane_dir / "state" / name
    inside = "/workspace/runtime/state/" + name
    (lane.lane_dir / "state" / (name + ".py")).write_text(_CAP_HOLDER)
    fifo = await lane.exec(PYTHON, "-c", "import os,sys; os.mkfifo(sys.argv[1],0o600)", inside + "-0.fifo")
    assert fifo["rc"] == 0, fifo
    overrides = {"OBS_CLAUDE_LIVE_PROCESS_CAP": "1", "OBS_CLAUDE_KILL_ON_IDLE": "1", "OBS_DIRECT_HUMAN_USER_IDS": human}
    async with _lane_obs_env(lane, baseline, overrides):
        launched = []
        parent = end_a = None
        settled = False
        try:
            parent = await _parent(lane, "human cap parent", nonce)
            start_a = await _launch_executor(lane, parent, f"Human cap holder {nonce}",
                                             _hold_prompt(f"python3 {inside}.py {inside} 0", f"A-{nonce}"), launched)
            async def holding():
                return Path(str(local) + "-0.ready").exists()
            await _until_changed(lane, holding)
            await test_cli_cap_human.assert_human_message_bypasses_full_cap(lane, start_a["agent_name"], start_a)
            release = await lane.exec(PYTHON, "-c", _RELEASE_ONE, inside + "-0.fifo")
            assert release["rc"] == 0, release
            end_a = await lane.wait("turn_end", agent=start_a["agent_name"], after=start_a, timeout=120)
            assert not end_a.get("failed"), end_a
            # Same as the valve case: the holder's completion wakes the parent before OBS is restarted.
            await _settle_parent_wake(lane, parent, end_a, required=True)
            settled = True
        finally:
            await lane.exec(PYTHON, "-c", _RELEASE_ONE, inside + "-0.fifo")
            await _stop_unfinished(lane, launched)
            if parent is not None and not settled:
                with contextlib.suppress(AssertionError):  # the body's own failure is the one reported
                    await _settle_parent_wake(lane, parent, end_a or parent, required=False)


async def test_restart_mid_turn_resumes(lane):
    await test_obs22_agent_shapes.test_maintenance_restart_mid_tool_recovers_by_fork(lane)


async def test_idle_route_reaped_and_resumes(lane):
    nonce = uuid.uuid4().hex[:8].upper()
    topic = await lane.new_topic("release idle " + nonce)
    first = await lane.turn(topic, f"Remember code IDLE-{nonce}; reply exactly NOTED.")
    assert "NOTED" in first.text and first.end.get("session_id"), first.end
    session = first.end["session_id"]
    path = lane.lane_dir / "cli-processes.jsonl"
    records = [json.loads(line) for line in path.read_text().splitlines() if line.strip()]
    identities = {(r["pid"], r["start"]) for r in records
                  if r.get("team") == first.end["team"] and r.get("agent_name") == first.end["agent_name"]
                  and first.start["ts"] <= r.get("ts", 0) <= first.end["ts"]}
    assert identities, "no independent CLI process was recorded for the first turn"
    deadline = asyncio.get_running_loop().time() + 30
    while True:  # obs-e2e-lint: allow (kernel process exit has no test event)
        live = [p for p in await lane.procs() if (p["pid"], p["start"]) in identities and p["state"] not in {"Z", "X"}]
        if not live:
            break
        assert asyncio.get_running_loop().time() < deadline, "idle route CLI did not exit promptly"
        await asyncio.sleep(1)  # obs-e2e-lint: allow (bounded process-identity poll)
    second = await lane.turn(topic, "What was the code? Reply only with the code.")
    assert f"IDLE-{nonce}" in second.text and second.end.get("session_id") == session, second.messages
    _assert_resumed_prefix(lane, session, first.end["ts"])


async def _check_restart_identity_and_mutations(lane):
    """Use this live restart's own evidence; mutated copies must all fail closed."""
    lane_tests = lane.run_dir / "tests" / lane.name
    starts = [json.loads(line) for line in (lane_tests / "restart-start.jsonl").read_text().splitlines() if line.strip()]
    witness = starts[-1]
    await lane.wait("turn_end", agent=witness["agent_name"],
                    after=float(witness["restart_at"]), timeout=120)
    finishes = [json.loads(line) for line in (lane_tests / "restart-finish.jsonl").read_text().splitlines() if line.strip()]
    finish = next(row for row in finishes if row["id"] == witness["id"])
    events = [json.loads(line) for line in (lane.lane_dir / "events.jsonl").read_text().splitlines() if line.strip()]
    processes = [json.loads(line) for line in (lane.lane_dir / "cli-processes.jsonl").read_text().splitlines() if line.strip()]
    selected_events = [e for e in events if e.get("team") == witness["team"] and e.get("agent_name") == witness["agent_name"]]
    selected_processes = [p for p in processes if p.get("team") == witness["team"] and p.get("agent_name") == witness["agent_name"]]
    root = lane_tests / ("restart-identity-check-" + uuid.uuid4().hex[:8])
    fake_lane = root / "lanes" / "lane1"
    fake_tests = root / "tests" / "lane1"
    fake_lane.mkdir(parents=True)
    fake_tests.mkdir(parents=True)
    session_rel = Path("home/.claude/projects/-workspace-runtime-git-obs-vault-active") / (witness["old_session_id"] + ".jsonl")
    (fake_lane / session_rel).parent.mkdir(parents=True)
    shutil.copyfile(lane.lane_dir / session_rel, fake_lane / session_rel)
    def write_rows(path, rows):
        path.write_text("".join(json.dumps(row) + "\n" for row in rows))
    write_rows(fake_lane / "events.jsonl", selected_events)
    write_rows(fake_lane / "cli-processes.jsonl", selected_processes)
    write_rows(fake_tests / "restart-start.jsonl", [witness])
    write_rows(fake_tests / "restart-finish.jsonl", [finish])
    manifest = {"cli_path": lane.manifest.get("cli_path"), "canary_cli": lane.manifest.get("canary_cli")}
    valid = lane_identity(fake_lane, manifest)
    assert valid["status"] == "MATCH", valid["errors"]
    assert any(row.get("expected_restart") for row in valid["sessions"]), "no exact restart exception exercised"
    for key, changed in (("old_cli_pid", witness["old_cli_pid"] + 1000000),
                         ("old_cli_start", witness["old_cli_start"] + 1),
                         ("tool_use_id", "wrong-tool-id"), ("agent_name", "wrong-agent")):
        altered = dict(witness)
        altered[key] = changed
        write_rows(fake_tests / "restart-start.jsonl", [altered])
        invalid = lane_identity(fake_lane, manifest)
        assert invalid["status"] == "SETUP-INVALID", {"mutation": key, "status": invalid["status"]}
    write_rows(fake_tests / "restart-start.jsonl", [witness])
    write_rows(fake_tests / "restart-finish.jsonl", [dict(finish, after_processes=[])])
    assert lane_identity(fake_lane, manifest)["status"] == "SETUP-INVALID", "empty process snapshot was accepted"
    write_rows(fake_tests / "restart-finish.jsonl", [finish])
    resumed_build = next(e for e in selected_events if e.get("kind") == "session_build"
                         and e.get("pid") == finish["new_daemon_pid"] and e.get("source") == "resume")
    resumed_processes = [p for p in selected_processes if p.get("ts", 0) >= resumed_build["ts"]]
    assert resumed_processes, "no independently observed resumed CLI to mutate"
    wrong_argv = [dict(p, argv0="/incorrect-cli") if p in resumed_processes else p for p in selected_processes]
    write_rows(fake_lane / "cli-processes.jsonl", wrong_argv)
    assert lane_identity(fake_lane, manifest)["status"] == "SETUP-INVALID", "wrong resumed CLI was accepted"
    write_rows(fake_lane / "cli-processes.jsonl", selected_processes)
    without_completion = [e for e in selected_events if not (e.get("kind") == "turn_end" and e.get("pid") == finish["new_daemon_pid"])]
    write_rows(fake_lane / "events.jsonl", without_completion)
    assert lane_identity(fake_lane, manifest)["status"] == "SETUP-INVALID", "missing resumed completion was accepted"


async def test_restart_reaps_owned_background_tool(lane):
    survivor = None
    try:
        await test_evc_lifecycle._run(lane, "RC-alt", "S1", "P7", child_model="haiku", record_restart=True)
    except test_evc_lifecycle.RestartToolSurvived as exc:
        survivor = exc
    await _check_restart_identity_and_mutations(lane)
    if survivor is not None:
        pytest.xfail("vault-swyta: observed background tool survives maintenance restart")


async def _long_lived_lane_processes(lane):
    """Identities (lane pid, start ticks) of the lane processes that must outlive the CLI OOM.

    Roles: init (lane pid 1), supervisord, the lane-obs-wrapper.sh process supervisord started, and
    the OBS daemon (lanectl /ready obs_pid), which must be that wrapper's child. Fails closed if any
    role is missing or ambiguous. Short-lived processes are deliberately not included: the wrapper's
    health-check curl and sleep, and its own bash forks (subshells, command substitutions), which
    carry the wrapper's command line but come and go.
    """
    procs = await lane.procs()
    obs_pid = (await lane.ready()).get("obs_pid")
    live = [p for p in procs if p.get("state") not in {"Z", "X"}]
    def named(p, suffix):
        return any(str(arg).endswith(suffix) for arg in (p.get("args") or [])[:2])
    roles = {}
    init = [p for p in live if p["pid"] == 1]
    supervisors = [p for p in live if named(p, "supervisord")]
    wrappers = [p for p in live if named(p, "lane-obs-wrapper.sh")
                and len(supervisors) == 1 and p["ppid"] == supervisors[0]["pid"]]
    daemon = [p for p in live if p["pid"] == obs_pid]
    assert len(init) == 1 and len(supervisors) == 1 and len(wrappers) == 1 and len(daemon) == 1, \
        {"long_lived_roles_missing": {"init": len(init), "supervisord": len(supervisors),
                                      "wrapper": len(wrappers), "obs": len(daemon), "obs_pid": obs_pid}}
    assert daemon[0]["ppid"] == wrappers[0]["pid"], {"obs_not_under_wrapper": daemon[0]}
    roles["init"] = (1, init[0]["start"])
    roles["supervisord"] = (supervisors[0]["pid"], supervisors[0]["start"])
    roles["wrapper"] = (wrappers[0]["pid"], wrappers[0]["start"])
    roles["obs"] = (daemon[0]["pid"], daemon[0]["start"])
    return roles


async def _request_real_cli_oom(lane):
    nonce = os.environ.get("OBS_E2E_OOM_NONCE")
    assert nonce and len(nonce) >= 16, "reviewed host OOM broker is not provisioned"
    root = lane.run_dir / "oom"
    request, receipt = root / "request", root / "receipt"
    notifier = Inotify()
    notifier.add_watch(str(receipt))
    loop = asyncio.get_running_loop()
    changed = asyncio.Event()
    def wake():
        notifier.read()
        changed.set()
    loop.add_reader(notifier.fileno(), wake)
    try:
        tmp = request / "request.json.tmp"
        tmp.write_text(json.dumps({"run_id": lane.manifest["run_id"], "lane": lane.name, "nonce": nonce}))
        os.replace(tmp, request / "request.json")
        async with asyncio.timeout(90):
            while True:
                changed.clear()
                if list(receipt.glob("refusal-*.json")):
                    raise AssertionError("host OOM broker refused this run's request")
                path = receipt / "receipt.json"
                if path.exists():
                    return json.loads(path.read_text())
                await changed.wait()
    finally:
        loop.remove_reader(notifier.fileno())
        notifier.close()


_OOM_HOLDER = r'''
import json, os, select, signal, sys
root = sys.argv[1]
if os.path.exists(root + '.released'):
    print('fixture already released; not holding again')
    raise SystemExit(0)
fd = os.open(root + '.fifo', os.O_RDWR | os.O_NONBLOCK)
with open(root + '.ready', 'w') as f: f.write('ready')
ready, _, _ = select.select([fd], [], [], 600)
os.close(fd)
open(root + '.released', 'w').close()
if not ready: raise SystemExit('OOM fixture was not released')
# Hard deadline (Host Maintenance, 2026-12-03): 40 s from release, enforced by the kernel, not by a
# loop check. SIGALRM with the default action is fatal, so the kernel kills this holder's thread
# group (the holder process only, not its process group); that also ends a write blocked on the CLI's stdout pipe or in memory-cgroup reclaim/OOM waits; the
# process exit then closes the memfd, whose pages are freed with its last reference (MFD_CLOEXEC, no
# fork, never mapped).
signal.signal(signal.SIGALRM, signal.SIG_DFL)
signal.pthread_sigmask(signal.SIG_UNBLOCK, {signal.SIGALRM})  # an inherited block would defeat it
signal.alarm(40)
def refuse(why):
    print('OOM fixture refused: ' + why)
    raise SystemExit(3)
def oom_kills():
    with open('/sys/fs/cgroup/memory.events') as f:
        return int(next(l.split()[1] for l in f if l.startswith('oom_kill ')))
def limit():
    with open('/sys/fs/cgroup/memory.max') as f: return f.read().strip()
# Released only after the host helper lowered this lane's memory.max to memory.current + 16 MiB. The
# CLI is then mid tool call, reading this call's output, which keeps streaming below.
#
# Run 20261203T180649Z-c6c22c: 48 MiB of chunks kept in this process's heap did NOT cross that limit.
# memory.current counts reclaimable page cache, swap.max is 0, so the kernel evicted cache instead of
# killing anything (oom_kill delta 0; the 48 MB of output the CLI spilled to a file is cache too).
# So the pressure here is memory the kernel cannot reclaim and that does not count against this
# process: pages written into an unmapped memfd (shmem). With no swap, shmem cannot be evicted, so the
# lane runs out of cache to drop and the kernel OOM-kills; shmem a process has not mapped is not in its
# RSS, so this holder's OOM badness stays small. oom_score_adj is not changed anywhere.
#
# Refusals (exit 3, nothing allocated), each checked before the first block:
# - the test's cleanup already wrote .trigger-stop;
# - memory.max is not a number strictly below the original the trigger recorded, or above 2 GiB
#   (Host Maintenance ceiling; a cache-heavy lane above it is refused, not allocated against);
# - the target CLI recorded by the test (.target.json: pid, start ticks, resumed session) is not
#   this holder's ancestor with exactly that start time and --resume session;
# - any lane process's state cannot be read, or the target's conservative OOM badness (no RssFile)
#   does not lead every other eligible process's full badness by at least 64 MiB (below).
# While allocating: at most the lowered limit in total; stop at the first oom_kill rise, at
# .trigger-stop, at a memory.max change (the helper restored it) or at a write error.
stop = root + '.trigger-stop'
if os.path.exists(stop):
    refuse('cleanup already stopped the trigger')
original = json.load(open(root + '.trigger-armed'))['original_limit']
lowered = limit()
if not (lowered.isdigit() and original.isdigit() and int(lowered) < int(original)):
    refuse(f'memory.max={lowered} is not a lowered limit (original {original})')
budget = int(lowered)
if budget > 2 * 1024**3:
    refuse(f'lowered limit {budget} exceeds the 2 GiB ceiling')
try:
    target = json.load(open(root + '.target.json'))
    target_pid, target_start, target_session = int(target['pid']), int(target['start']), str(target['session'])
except (OSError, ValueError, KeyError, TypeError) as exc:
    refuse(f'no target identity: {exc!r}')
def stat_fields(pid):
    with open(f'/proc/{pid}/stat') as f: text = f.read()
    return text[text.rindex(')') + 2:].split()  # fields from 3 (state) on
def start_ticks(pid):
    return int(stat_fields(pid)[19])  # field 22
def parent_of(pid):
    return int(stat_fields(pid)[1])  # field 4
try:
    if start_ticks(target_pid) != target_start:
        refuse('target pid does not have the recorded start time')
    with open(f'/proc/{target_pid}/cmdline', 'rb') as f:
        argv = f.read().split(b'\0')
    if not any(argv[i] == b'--resume' and argv[i + 1] == target_session.encode() for i in range(len(argv) - 1)):
        refuse('target CLI is not resuming the recorded session')
    ancestor, seen = os.getpid(), set()
    while ancestor not in (0, 1, target_pid) and ancestor not in seen:
        seen.add(ancestor)
        ancestor = parent_of(ancestor)
    if ancestor != target_pid:
        refuse('target CLI is not an ancestor of this holder')
except (OSError, ValueError, IndexError) as exc:
    refuse(f'target identity unreadable: {exc!r}')
# Memory-cgroup OOM badness as the kernel computes it (oom_badness): rss + swap entries + page tables,
# plus oom_score_adj * totalpages / 1000, where totalpages is the memcg limit (memory.max; swap.max
# is 0). Processes with oom_score_adj -1000 and those without an mm (kernel threads, zombies) are
# not candidates. In bytes: (VmRSS + VmSwap + VmPTE) KiB * 1024 + adj * lowered / 1000.
def badness(pid, conservative=False):
    status = {}
    with open(f'/proc/{pid}/status') as f:
        for line in f:
            key, _, value = line.partition(':')
            status[key] = value.strip()
    if status.get('State', '').startswith(('Z', 'X')) or 'VmRSS' not in status:
        return None  # no mm: not an OOM candidate
    with open(f'/proc/{pid}/oom_score_adj') as f: adj = int(f.read())
    if adj == -1000:
        return None
    # conservative (the target only, Host Maintenance): RssFile is reclaimable and may shrink under
    # pressure, so count only RssAnon + RssShmem; every other process keeps its full VmRSS (upper bound)
    rss = ('RssAnon', 'RssShmem') if conservative else ('VmRSS',)
    if conservative and not all(key in status for key in rss):
        raise ValueError('RssAnon/RssShmem missing from status')  # fail closed
    kib = sum(int(status.get(key, '0 kB').split()[0]) for key in (*rss, 'VmSwap', 'VmPTE'))
    return kib * 1024 + adj * budget // 1000
scores = {}
for entry in os.listdir('/proc'):
    if not entry.isdigit():
        continue
    try:
        score = badness(int(entry))
    except FileNotFoundError:
        continue  # exited while listed
    except (OSError, ValueError) as exc:
        refuse(f'cannot score lane pid {entry}: {exc!r}')
    if score is not None:
        scores[int(entry)] = score
if target_pid not in scores:
    refuse('target CLI is not an OOM candidate')
try:
    target_conservative = badness(target_pid, conservative=True)
except (OSError, ValueError) as exc:
    refuse(f'cannot score target conservatively: {exc!r}')
if target_conservative is None:
    refuse('target CLI is not an OOM candidate')
others = {pid: score for pid, score in scores.items() if pid != target_pid}
lead = target_conservative - max(others.values(), default=0)
print('oom_badness_bytes=' + json.dumps({str(pid): score for pid, score in sorted(scores.items())}))
print(f'target_badness_full={scores[target_pid]} target_badness_conservative={target_conservative} lead_vs_others_full={lead}')
if lead < 64 * 1024**2:
    refuse(f'target CLI leads the next OOM candidate by {lead} bytes, under 64 MiB')
kills = oom_kills()
pressure = os.memfd_create('obs-e2e-oom-pressure', os.MFD_CLOEXEC)
block = b'\0' * (1024 * 1024)
chunk = b'0123456789abcdef' * 4095 + b'012345678901234\n'
written = 0
try:
    while written < budget:
        if oom_kills() != kills or limit() != lowered or os.path.exists(stop):
            break
        try:
            written += os.write(pressure, block)
            os.write(1, chunk)
        except OSError:
            break
finally:
    os.close(pressure)
signal.alarm(0)
print(f'pressure_written={written} target_lead={lead} oom_kills_before={kills} oom_kills_now={oom_kills()} memory.max={limit()}')
'''

_OOM_TRIGGER = r'''
import json, os, sys, time
root = sys.argv[1]
def limit():
    with open('/sys/fs/cgroup/memory.max') as f: return f.read().strip()
original = limit()
with open(root + '.trigger-armed.tmp', 'w') as f:
    json.dump({'original_limit': original, 'armed_at': time.time()}, f)
os.replace(root + '.trigger-armed.tmp', root + '.trigger-armed')
lowered = released = None
deadline = time.monotonic() + 120
while time.monotonic() < deadline and not os.path.exists(root + '.trigger-stop'):
    value = limit()
    if value != original:
        lowered = value
        break
    time.sleep(0.05)
if lowered is not None:
    fd = os.open(root + '.fifo', os.O_WRONLY | os.O_NONBLOCK)
    os.write(fd, b'x')
    os.close(fd)
    released = time.time()
with open(root + '.trigger.json.tmp', 'w') as f:
    json.dump({'original_limit': original, 'lowered_limit': lowered, 'released_at': released}, f)
os.replace(root + '.trigger.json.tmp', root + '.trigger.json')
'''


def _is_live_cli(process):
    return bool(process.get("args")) and process["args"][0].endswith("/claude") and process["state"] not in {"Z", "X"}


async def _live_cli_identities(lane):
    """(pid, start ticks) of every live Claude CLI in the lane now; take it when a test starts."""
    return {(p["pid"], p["start"]) for p in await lane.procs() if _is_live_cli(p)}


def _live_cli_owners(lane, alive, preexisting):
    """Describe each live CLI from independent evidence, without guessing whose test it belongs to.

    In run 20261203T180649Z-c6c22c the cap ramp's baseline failed as "parent CLI did not close", but
    the parent's CLI had been idle-killed 28 s before the deadline; the live CLI belonged (by its
    environment) to the previous test's deleted-topic child, an orphaned turn OBS no longer tracked.

    Fields, per (pid, start ticks), so a reused pid is never confused with another process:
    - ``alive_at_test_start``: the process was in the test-start snapshot (``preexisting``). This is
      the only "earlier test" evidence used; a CLI an earlier test's leak starts later (an orphaned
      turn reconnecting) is not in it and is reported as started during this test.
    - ``env_team`` / ``env_agent_name`` / ``env_resume``: the identity OBS put in the CLI's environment,
      as the lane's process observer read it (lanectl _observe_cli_processes). It names the agent the
      CLI runs for, not the test that caused it.
    - ``first_observed_at``: when that observer first saw the process (it polls), not the spawn time.
    """
    path = lane.lane_dir / "cli-processes.jsonl"
    records = {}
    if path.exists():
        for line in path.read_text().splitlines():
            if line.strip():
                record = json.loads(line)
                records.setdefault((record.get("pid"), record.get("start")), record)
    owners = []
    for process in alive:
        key = (process.get("pid"), process.get("start"))
        record = records.get(key)
        owners.append({"pid": key[0], "start_ticks": key[1],
                       "alive_at_test_start": None if preexisting is None else key in preexisting,
                       "observer_record": record is not None,
                       "env_team": (record or {}).get("team"), "env_agent_name": (record or {}).get("agent_name"),
                       "env_resume": (record or {}).get("resume"), "first_observed_at": (record or {}).get("ts")})
    return owners


async def _no_live_cli(lane, reason, preexisting=None):
    """Wait up to 30 s for no live Claude CLI in the lane; on failure, describe every live one.

    Any live CLI still fails the check: a CLI left by an earlier test is a leak too and is never
    excused. ``preexisting`` is the test-start snapshot from _live_cli_identities; when every live
    CLI was already alive then, the failure says so instead of blaming this test.
    """
    deadline = asyncio.get_running_loop().time() + 30
    while True:  # obs-e2e-lint: allow (idle CLI exit is observed via /proc)
        alive = [p for p in await lane.procs() if _is_live_cli(p)]
        if not alive:
            return
        if asyncio.get_running_loop().time() >= deadline:
            owners = _live_cli_owners(lane, alive, preexisting)
            headline = reason
            if preexisting is not None and all(o["alive_at_test_start"] for o in owners):
                headline = "every live CLI was already alive when this test started (left by earlier work): " + reason
            raise AssertionError({"reason": headline, "live_clis": owners})
        await asyncio.sleep(1)  # obs-e2e-lint: allow (bounded process-identity poll)


async def _real_cli_oom(lane, state):
    """Have the kernel OOM-kill the CLI of a route mid-turn, then check the route reports and recovers.

    Run 20261203T161000Z-855abc showed two faults in the earlier fixture: the model declined the long
    output and its turn ended 1.7 s into the helper's window, and nothing allocated in that window.
    Here an executor child's turn is held in a Bash call. A lane-side trigger is armed (it has read
    the lane's original memory.max) before the broker is asked; once the host helper lowers that
    limit, the trigger releases the call, and the lane crosses the limit while the CLI is mid tool
    call ingesting the call's streamed output (Host Maintenance, standing E2E rule 4: "Trigger it
    during a turn, while the CLI is allocating"). The kill is therefore of a CLI ingesting a tool
    result, not of a CLI generating model output.

    Run 20261203T180649Z-c6c22c: the call's output alone produced no OOM (the lowered limit counted
    reclaimable cache, which the kernel dropped instead). The holder now adds unreclaimable pressure
    in an unmapped memfd, bounded by the lowered limit, until the lane's oom_kill counter moves; see
    _OOM_HOLDER for why that pressure does not make the holder itself the kernel's candidate.
    """
    assert lane.manifest.get("oom_broker", {}).get("enabled"), "real CLI OOM broker is not provisioned"
    assert lane.manifest["requested_lanes"] == 1, "CLI OOM case requires one isolated lane"
    preexisting = await _live_cli_identities(lane)
    nonce = uuid.uuid4().hex[:8].upper()
    name = "release-oom-" + nonce
    local = lane.lane_dir / "state" / name
    inside = "/workspace/runtime/state/" + name
    (lane.lane_dir / "state" / (name + ".py")).write_text(_OOM_HOLDER)
    fifo = await lane.exec(PYTHON, "-c", "import os,sys; os.mkfifo(sys.argv[1],0o600)", inside + ".fifo")
    assert fifo["rc"] == 0, fifo
    state["inside"] = inside
    await _no_live_cli(lane, "unrelated CLI still active in OOM lane", preexisting=preexisting)
    parent = await _parent(lane, "release CLI OOM parent", nonce)
    state["parent"] = parent
    state["launched"] = []
    child_start = await _launch_executor(lane, parent, f"Release CLI OOM {nonce}",
                                         _fixture_prompt(f"Reply exactly CHILD-READY-{nonce}; do not call any tools."),
                                         state["launched"])
    primed = await lane.wait("turn_end", agent=child_start["agent_name"], after=child_start, timeout=180)
    assert not primed.get("failed") and primed.get("session_id"), primed
    agent, session, topic = child_start["agent_name"], primed["session_id"], int(child_start["topic_id"])
    # The child going idle wakes the parent (run 20261203T180649Z-c6c22c: 4.9 s later); let that wake
    # finish now, or its CLI can start during the held turn and break the single-target check below.
    await _settle_parent_wake(lane, parent, primed, required=True)
    # Let kill-on-idle close the parent's and the child's CLIs, so only the target is eligible.
    await _no_live_cli(lane, "priming CLIs did not become idle", preexisting=preexisting)
    mark = lane.events.mark()
    sent = await lane.send(topic, _hold_prompt(f"python3 {inside}.py {inside}", f"DONE-{nonce}"))
    start = await lane.wait("turn_start", match={"trigger_message_id": sent.message_id}, after=mark)
    state["launched"][0]["start"] = start  # cleanup must look for the end of the held turn
    await lane.wait("session_build", agent=agent, after=start, timeout=120)
    async def holding():
        return Path(str(local) + ".ready").exists()
    await _until_changed(lane, holding)
    async def active_target():
        records = [json.loads(line) for line in (lane.lane_dir / "cli-processes.jsonl").read_text().splitlines() if line.strip()]
        procs = [p for p in await lane.procs() if p.get("args") and p["args"][0].endswith("/claude") and p["state"] not in {"Z", "X"}]
        if len(procs) != 1:
            return None
        matches = [r for r in records if r.get("agent_name") == agent
                   and (r["pid"], r["start"]) == (procs[0]["pid"], procs[0]["start"])
                   and r.get("ts", 0) >= start["ts"]]
        if len(matches) != 1:
            return None
        args = procs[0]["args"]
        assert any(args[i] == "--resume" and args[i + 1] == session for i in range(len(args) - 1)), "target CLI does not independently identify the primed session"
        return matches[0]
    target = await _until_changed(lane, active_target)
    # Bind the holder to this exact CLI (lane pid, kernel start ticks, resumed session): it refuses to
    # allocate unless the target is its ancestor and leads every other OOM candidate by 64 MiB.
    target_file = Path(str(local) + ".target.json")
    target_file.with_suffix(".tmp").write_text(json.dumps({"pid": target["pid"], "start": target["start"],
                                                           "session": session, "agent_name": agent}))
    os.replace(target_file.with_suffix(".tmp"), target_file)
    assert not lane.find("turn_end", agent=topic, after=start), "target turn ended before the OOM request"
    daemon = (await lane.ready())["obs_pid"]
    zone_check = ("import os,pathlib,sys,time; "
                  "items=pathlib.Path('/proc',sys.argv[1],'environ').read_bytes().split(b'\\0'); "
                  "tz=next((x[3:].decode() for x in items if x.startswith(b'TZ=')),None); "
                  "os.environ.pop('TZ',None) if tz is None else os.environ.__setitem__('TZ',tz); "
                  "time.tzset(); print(time.strftime('%z'))")
    zone = await lane.exec(PYTHON, "-c", zone_check, str(daemon))
    assert zone["rc"] == 0 and zone["stdout"].strip() == "+0000", "OBS log timezone is not verified UTC"
    log = lane.lane_dir / "logs/telegram-prod.log"
    minus_nine_lines = asyncio.Queue()
    def on_line(text, _seen):
        match = re.match(r"^(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d,\d{3}) claude_agent_sdk\..*? ERROR .*exit code -9\b", text)
        if match:
            logged_at = datetime.strptime(match.group(1), "%Y-%m-%d %H:%M:%S,%f").replace(tzinfo=timezone.utc).timestamp()
            minus_nine_lines.put_nowait(logged_at)
    tail = FileTail(log, on_line)
    tail.offset = log.stat().st_size
    tail.start()
    try:
        # The fixture's own shell and holder end with the killed CLI, and the trigger exits once it
        # has released them; no other process may be OOM-killed, and the long-lived lane processes
        # must survive (see the survival check below).
        fixture_pids = {p["pid"] for p in await lane.procs() if any(inside in str(arg) for arg in p.get("args") or [])}
        assert fixture_pids, "the held Bash fixture is not running in the lane"
        trigger = await lane._ctl.call("POST", "/exec", {"argv": [PYTHON, "-c", _OOM_TRIGGER, inside], "background": True})
        assert trigger.get("pid"), trigger
        fixture_pids.add(trigger["pid"])
        armed_file = Path(str(local) + ".trigger-armed")
        async def armed():
            return armed_file.exists()
        await _until_changed(lane, armed)
        armed_proof = json.loads(armed_file.read_text())
        lane_limit = str(lane.manifest["flags"]["lane_memory_mib"] * 1024 * 1024)
        assert armed_proof.get("original_limit") == lane_limit, {"trigger_armed_with": armed_proof, "lane_limit": lane_limit}
        long_lived = await _long_lived_lane_processes(lane)
        receipt = await _request_real_cli_oom(lane)
        evidence = lane.run_dir / "tests" / lane.name / "cli-oom-receipt.json"
        evidence.parent.mkdir(parents=True, exist_ok=True)
        evidence.write_text(json.dumps(receipt, indent=2, sort_keys=True) + "\n")
        trigger_file = Path(str(local) + ".trigger.json")
        trigger_proof = json.loads(trigger_file.read_text()) if trigger_file.exists() else None
        (evidence.parent / "cli-oom-trigger.json").write_text(json.dumps(trigger_proof, indent=2) + "\n")
        broker, helper = receipt.get("broker") or {}, receipt.get("helper") or {}
        assert trigger_proof and trigger_proof.get("released_at"), {"allocation_not_triggered_in_helper_window": trigger_proof}
        # lowered_at is stamped just after the write returns; the trigger can see the new limit first.
        assert trigger_proof["released_at"] >= float(helper.get("lowered_at") or 0) - 1, "fixture released before the limit was lowered"
        assert broker.get("helper_exit") == 0 and helper.get("ok") and helper.get("oom_killed"), "host helper did not prove a CLI OOM kill"
        assert helper.get("victims_complete") is True and not helper.get("collateral"), "OOM victim evidence is incomplete or has collateral"
        assert helper.get("restore") == "restored", "lane memory limit was not restored"
        before, after = helper.get("lane_processes_before") or [], helper.get("lane_processes_after") or []
        mapped = [p for p in before if p.get("lane_pid") == target["pid"] and p.get("start_ticks") == target["start"] and p.get("comm") == "claude"]
        assert len(mapped) == 1 and (helper.get("top_candidate") or {}).get("pid") == mapped[0]["pid"], "target CLI host identity was not the selected candidate"
        assert [p.get("pid") for p in helper.get("victims") or []] == [mapped[0]["pid"]], "kernel killed a different process"
        # Kills: the victim list is complete (matched to the lane's oom_kill counter) and holds only the
        # target, with no collateral, so no other process was OOM-killed. Survival: the long-lived lane
        # processes, by identity, must still be there. Routine short-lived processes (the wrapper's
        # health-check curl and sleep) turn over in any 30 s window and are not required to survive;
        # requiring every pre-OOM process (as before) failed on that turnover, not on a kill.
        surviving = {(p.get("pid"), p.get("start_ticks")) for p in after}
        survival = {}
        for role, (lane_pid, start_ticks) in long_lived.items():
            host = [p for p in before if p.get("lane_pid") == lane_pid and p.get("start_ticks") == start_ticks]
            assert len(host) == 1, {"long_lived_not_in_helper_snapshot": role, "lane_pid": lane_pid}
            survival[role] = {"lane_pid": lane_pid, "start_ticks": start_ticks, "host_pid": host[0]["pid"],
                              "survived": (host[0]["pid"], host[0]["start_ticks"]) in surviving}
        departed = [p for p in before if (p.get("pid"), p.get("start_ticks")) not in surviving
                    and p.get("pid") != mapped[0]["pid"] and p.get("lane_pid") not in fixture_pids]
        (evidence.parent / "cli-oom-survival.json").write_text(json.dumps(
            {"required": survival, "departed_not_killed": departed}, indent=2, sort_keys=True) + "\n")
        assert all(item["survived"] for item in survival.values()), {"long_lived_lost": survival}
        victim = helper["victims"][0]
        killed_at = time.time() - time.monotonic() + victim["kernel_monotonic_usec"] / 1_000_000
        async with asyncio.timeout(max(0, killed_at + 60 - time.time())):
            while True:
                logged_at = await minus_nine_lines.get()
                if helper["lowered_at"] - 1 <= logged_at <= killed_at + 60:
                    break
        end = await lane.wait("turn_end", match={"trigger_message_id": sent.message_id}, after=start, timeout=180)
        assert end["ts"] >= killed_at, "target turn ended before the kernel kill"
        recovery = [event for event in lane.find("recovery", agent=topic, after=start)
                    if event["ts"] >= killed_at and event.get("outcome") == "forked"]
        visible_error = any(event["ts"] >= killed_at and "error" in (event.get("text_head") or "").lower()
                            for event in lane.find("telegram_send", agent=topic, after=start))
        assert (end.get("failed") and visible_error) or recovery, "target route neither visibly reported failure nor recovered after the kill"
        after_turn = await lane.turn(topic, f"Reply exactly RECOVERED-{nonce}; use no tools.", timeout=180)
        assert not after_turn.end.get("failed") and f"RECOVERED-{nonce}" in after_turn.text, after_turn.messages
        # A wake after the child's later, message-triggered turns is not evidenced (none followed the
        # held turn in run 20261203T180649Z-c6c22c), so it is not required; one that starts is settled.
        await _settle_parent_wake(lane, parent, after_turn.end, required=False)
    finally:
        tail.close()


async def test_real_cli_oom_is_reported_and_route_recovers(lane):
    state = {}
    complete = False
    try:
        await _real_cli_oom(lane, state)
        complete = True
    finally:
        inside = state.get("inside")
        if inside:
            await lane.exec(PYTHON, "-c", "import pathlib,sys; pathlib.Path(sys.argv[1]).touch()", inside + ".trigger-stop")
            await lane.exec(PYTHON, "-c", _RELEASE_ONE, inside + ".fifo")
        if not complete and state.get("launched"):
            await _stop_unfinished(lane, state["launched"])
        if not complete and state.get("parent") is not None:
            with contextlib.suppress(AssertionError):  # the body's own failure is the one reported
                await _settle_parent_wake(lane, state["parent"], state["parent"], required=False)
