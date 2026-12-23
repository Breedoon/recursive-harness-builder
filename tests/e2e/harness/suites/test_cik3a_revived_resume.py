"""vault-cik3a: an agent woken after a stop is resumed after a restart; a real stop stays a stop."""

import asyncio
import json
import shlex
import time
import uuid

import pytest

pytestmark = [pytest.mark.suite("cik3a-revived-resume")]

_CALLER = "cik3a-test"


def _block(lane_nonce: str) -> tuple[str, str, str]:
    """A Bash command that holds a turn open until the FIFO is written."""
    fifo = f"/workspace/runtime/cik3a-{lane_nonce}.fifo"
    ready = f"/workspace/runtime/cik3a-{lane_nonce}.ready"
    script = f"from pathlib import Path; Path({ready!r}).touch(); open({fifo!r}).read(1)"
    return fifo, ready, "python3 -c " + shlex.quote(script)


async def _blocking_prompt(lane) -> tuple[str, str, str]:
    fifo, ready, command = _block(uuid.uuid4().hex[:8])
    assert (await lane.exec("mkfifo", fifo))["rc"] == 0
    return fifo, ready, (
        "Call the Bash tool exactly once with this command and a 600000ms timeout: "
        + command + ". When that tool finishes, reply DONE and end your turn."
    )


async def _entered(lane, ready: str) -> None:
    deadline = time.monotonic() + 180
    while (await lane.exec("test", "-f", ready))["rc"] != 0:
        assert time.monotonic() < deadline, "the turn never entered its blocking tool call"
        await asyncio.sleep(0.25)  # obs-e2e-lint: allow (lane-owned readiness file has no event)


async def _release(lane, fifo: str) -> None:
    # Fails harmlessly when no reader is left (the resumed turn did not rerun the command).
    await lane.exec(
        "python3", "-c",
        "import os,sys; f=os.open(sys.argv[1], os.O_WRONLY|os.O_NONBLOCK); os.write(f,b'x'); os.close(f)", fifo,
    )


async def _control(lane, *args: str) -> dict:
    result = await lane.control("--json", "--as", _CALLER, *args)
    assert result["rc"] == 0, result
    data = json.loads(result["stdout"])
    assert data["ok"], data
    return data


def _handle(lane, child: str):
    with lane.state_db() as db:
        return db.execute(
            "SELECT task_id,status,launch_parent_message_id,child_thread_id,terminal_request "
            "FROM task_handle_state WHERE agent_name=? ORDER BY updated_at DESC LIMIT 1", (child,),
        ).fetchone()


async def _handle_when(lane, child: str, statuses: tuple[str, ...]):
    deadline = time.monotonic() + 180
    while True:
        row = _handle(lane, child)
        if row and row[1] in statuses:
            return row
        assert time.monotonic() < deadline, ("handle", row)
        await asyncio.sleep(0.25)  # obs-e2e-lint: allow (state-db row has no event)


async def _parent_and_child(lane, prompt: str):
    nonce = uuid.uuid4().hex[:8]
    topic = await lane.new_topic()
    ready = await lane.turn(topic, f"Reply exactly PARENT-{nonce}; do not call tools.")
    team, parent = ready.end["team"], ready.end["agent_name"]
    mark = lane.events.mark()
    data = await _control(
        lane, "launch", "--parent-team", team, "--parent", parent,
        "--name", f"Stopped child {nonce}", "--fresh", "--prompt", prompt,
    )
    fields = {k.strip(): v.strip() for line in data["text"].splitlines()
              for k, sep, v in [line.partition(":")] if sep}
    return team, parent, fields["agent_name"], mark


async def _stop(lane, how: str, team: str, parent: str, child: str) -> None:
    row = _handle(lane, child)
    if how == "task":
        await _control(
            lane, "stop", "--parent-team", team, "--parent", parent, "--team", team, "--agent", child,
            "--expected-task-id", row[0], "--expected-launch-parent-message-id", str(row[2]),
        )
    else:
        await lane.command(row[3], "/stop" if how == "slash" else "/stop_branch")


@pytest.mark.parametrize("how", ["task", "slash"])
async def test_woken_after_stop_is_resumed_after_restart(lane, how):
    fifo, ready, blocking = await _blocking_prompt(lane)
    # The child takes the wake instruction from its launch prompt: it rightly
    # refuses a command that only an outside message asks for.
    team, parent, child, mark = await _parent_and_child(
        lane, "For now reply exactly READY and end your turn. The next time a message arrives, "
              "do this, which I am asking you for now: " + blocking,
    )
    await lane.wait("turn_end", agent=child, after=mark, timeout=300)
    row = await _handle_when(lane, child, ("completed",))
    await _stop(lane, how, team, parent, child)
    if how == "task":
        await _handle_when(lane, child, ("stopped",))
    else:
        await lane.wait("telegram_send", agent=child,
                        match=lambda e: "interrupt sent" in str(e.get("text_head") or "").lower(),
                        after=mark, timeout=120)

    woken = lane.events.mark()
    go = "Now do what your launch prompt asked for when a message arrives."
    if how == "task":
        await _control(lane, "message", "--team", team, "--to", child, "--text", go)
    else:
        await lane.send(row[3], go)
    await _entered(lane, ready)

    restarted = lane.events.mark()
    assert restarted != woken
    await lane.restart_obs("maintenance")
    await lane.wait("turn_start", agent=child, after=restarted, timeout=240)
    await _release(lane, fifo)
    end = await lane.wait("turn_end", agent=child, after=restarted, timeout=360)
    assert not end.get("failed"), end


@pytest.mark.parametrize("how", ["task", "slash", "branch"])
async def test_stopped_and_never_woken_stays_stopped_after_restart(lane, how):
    fifo, ready, prompt = await _blocking_prompt(lane)
    team, parent, child, mark = await _parent_and_child(lane, prompt)
    await _entered(lane, ready)
    await _stop(lane, how, team, parent, child)
    await lane.wait("turn_end", agent=child, after=mark, timeout=180)
    await _handle_when(lane, child, ("stopped",))

    # A second, unrelated busy route proves that the restart resume did run.
    other_fifo, other_ready, other_prompt = await _blocking_prompt(lane)
    other = await lane.new_topic()
    other_agent = (await lane.turn(other, "Reply exactly OTHER; do not call tools.")).end["agent_name"]
    await lane.send(other, other_prompt)
    await _entered(lane, other_ready)

    restarted = lane.events.mark()
    await lane.restart_obs("maintenance")
    await lane.wait("turn_start", agent=other_agent, after=restarted, timeout=240)
    await _release(lane, other_fifo)
    await lane.wait("turn_end", agent=other_agent, after=restarted, timeout=360)
    lane.assert_none("turn_start", agent=child, after=restarted)
    assert _handle(lane, child)[1] == "stopped"
