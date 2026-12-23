"""obs-131: /clear resets only its own topic, including across restart."""

import asyncio
import json
import shlex
import time
import uuid

import pytest

pytestmark = [pytest.mark.suite("obs131-clear")]


@pytest.mark.parametrize("restart", [False, True])
async def test_clear_preserves_child_and_queued_message(lane, restart):
    nonce = uuid.uuid4().hex[:8].upper()
    fifo = f"/workspace/runtime/obs131-{nonce}.fifo"
    ready_file = f"/workspace/runtime/obs131-{nonce}.ready"
    assert (await lane.exec("mkfifo", fifo))["rc"] == 0
    script = f"from pathlib import Path; Path({ready_file!r}).touch(); open({fifo!r}).read(1)"
    command = "python3 -c " + shlex.quote(script)
    topic = await lane.new_topic()
    parent_turn = await lane.turn(topic, f"Reply exactly PARENT-{nonce}; do not call tools.")
    team, parent = parent_turn.end["team"], parent_turn.end["agent_name"]
    mark = lane.events.mark()
    launched = await lane.control(
        "--json", "--as", "obs131-test", "launch", "--parent-team", team, "--parent", parent,
        "--name", f"Clear child {nonce}", "--fresh", "--prompt",
        "Call the Bash tool exactly once with this command and a 180000ms timeout: "
        + command + ". When that tool finishes, reply DONE and end your turn. "
        "If a later message arrives, follow its instruction.",
    )
    assert launched["rc"] == 0, launched
    data = json.loads(launched["stdout"])
    assert data["ok"], data
    fields = {k.strip(): v.strip() for line in data["text"].splitlines()
              for k, sep, v in [line.partition(":")] if sep}
    child = fields["agent_name"]
    start = await lane.wait("turn_start", agent=child, after=mark, timeout=180)
    deadline = time.monotonic() + 120
    while (await lane.exec("test", "-f", ready_file))["rc"] != 0:
        assert time.monotonic() < deadline, "child never entered its controlled tool call"
        await asyncio.sleep(0.25)  # obs-e2e-lint: allow (lane-owned readiness file has no event)
    queued = await lane.control(
        "--json", "--as", "obs131-test", "message", "--team", team, "--to", child,
        "--text", f"Reply exactly CHILD-QUEUED-{nonce}, then end your turn.",
    )
    assert queued["rc"] == 0 and json.loads(queued["stdout"]).get("ok"), queued
    await lane.wait("inbox_delivered", agent=child, match={"mode": "queued"}, after=start, timeout=120)
    await lane.command(topic, "/clear")
    deadline = time.monotonic() + 120
    while True:
        with lane.state_db() as db:
            row = db.execute(
                "SELECT parent_callback_discarded, status FROM task_handle_state "
                "WHERE agent_name=? ORDER BY updated_at DESC LIMIT 1", (child,),
            ).fetchone()
        if row and row[0] == 1:
            break
        assert time.monotonic() < deadline, ("clear not persisted", row)
        await asyncio.sleep(0.25)  # obs-e2e-lint: allow (route reset has no event)
    assert row[1] not in ("failed", "stopped"), row
    lane.assert_none("turn_end", agent=child, after=start)
    cleared = lane.events.mark()
    if restart:
        await lane.restart_obs("maintenance")
        await lane.wait("turn_start", agent=child, after=cleared, timeout=180)
    release = await lane.exec(
        "python3", "-c",
        "import os,sys; f=os.open(sys.argv[1], os.O_WRONLY|os.O_NONBLOCK); os.write(f,b'x'); os.close(f)", fifo,
    )
    if not restart:
        assert release["rc"] == 0, release
    end = await lane.wait("turn_end", agent=child, after=cleared, timeout=360)
    assert not end.get("failed"), end
    reply = await lane.wait(
        "telegram_send", agent=child,
        match=lambda e: str(e.get("text_head") or "").strip() == f"CHILD-QUEUED-{nonce}",
        after=cleared, timeout=360,
    )
    lane.assert_none("turn_start", agent=parent, after=cleared, before=reply)
