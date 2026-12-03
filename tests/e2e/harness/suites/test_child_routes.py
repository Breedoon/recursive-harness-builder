"""ops-641.3 pre-deploy smoke: every launched child gets a working route, or is torn down loudly.

Live checks against real Telegram on an isolated lane:
1. ten children launched in a burst (nine through the control socket's AgentTask path, one by
   the parent model itself with an explicit agent_name that differs from its display name) each
   finish a turn and have a team-worker binding and a search_team projection entry, and the
   explicit name is the name their lineage computes;
2. a message delivered to every child gets a reply back;
3. after a child's topic is really deleted, OBS tears that child down completely (no live
   binding, a terminal task handle, further messages refused) and leaves the others alone.

The at-launch case (topic reported missing while the child is being set up) cannot be
triggered on demand live; tests/test_launch_identity_and_loss.py covers it.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
import time
import uuid

import pytest

pytestmark = [pytest.mark.suite("child-routes")]

_CALLER = "e2e641"
_REPLY_TO = f"external:{_CALLER}"
_CHILDREN = 10
_OUTBOX = f"/workspace/runtime/state/obs-control/external-replies/{_CALLER}.jsonl"


def _nonce() -> str:
    return uuid.uuid4().hex[:6].upper()


def _lineage_name(lineage: list[str]) -> str:
    """agent_name_for_lineage for a child, re-implemented so the harness needs no OBS import."""
    norm = [" ".join(str(n).split()).strip() for n in lineage]
    parent_hash = hashlib.sha1("\x1f".join(norm[:-1]).encode("utf-8")).hexdigest()[:10]
    slug = re.sub(r"[^A-Za-z0-9]+", "-", norm[-1]).strip("-").lower() or "node"
    return f"{parent_hash}-{slug}"


def _child_prompt(nonce: str, index: int, team: str) -> str:
    return (
        "Isolated E2E routing fixture; no exploration, registration or helpers. "
        f"Now reply exactly READY-{nonce}-{index} and end your turn. Later you will receive an inbox "
        f"message containing PING-{nonce}-{index}; when it arrives, call mcp__obs-agent__SendInboxMessage "
        f"exactly once with recipient \"{_REPLY_TO}\", team_name \"{team}\" and content "
        f"\"PONG-{nonce}-{index}\", then end your turn without other tools."
    )


async def _read(lane, path: str) -> str:
    result = await lane.exec("cat", path)
    return (result.get("stdout") or "") if result.get("rc") == 0 else ""


def _worker_rows(lane, team: str) -> dict[str, tuple]:
    connection = lane.state_db()
    try:
        rows = connection.execute(
            "SELECT agent_name, task_id, child_thread_id, status FROM team_worker_state WHERE team_name=?",
            (team,),
        ).fetchall()
    finally:
        connection.close()
    return {row[0]: row[1:] for row in rows}


async def _message(lane, team: str, to: str, text: str) -> dict:
    result = await lane.control("--json", "--as", _CALLER, "message", "--team", team, "--to", to, "--text", text)
    try:
        return json.loads(result.get("stdout") or "{}") | {"_rc": result.get("rc")}
    except json.JSONDecodeError:
        return {"_rc": result.get("rc"), "_raw": result}


def _teardown_diagnosis(lane, victim, topic_id, deleted, poke, deleted_mark, log, log_offset) -> dict:
    """Record what was observed when a deleted topic's child stays bound, without judging cause.
    OBS's teardown is triggered by Telegram refusing a send to the topic ("message thread not
    found"); runs 20261202T154000Z-855abc and 20261203T161000Z-855abc recorded 200 OK for every
    send to the thread after the delete RPC reported it gone."""
    accepted = [e.get("message_id") for e in lane.find("telegram_send", agent=victim, after=deleted_mark)
                if e.get("topic_id") == topic_id and e.get("message_id")]
    reported = []
    if log.exists():
        with log.open("rb") as stream:
            stream.seek(log_offset)
            reported = [line for line in stream.read().decode("utf-8", errors="replace").splitlines()
                        if "Topic reported deleted" in line and f"thread_id={topic_id})" in line]
    if reported:
        observed = "DELETION-REPORTED: OBS logged Telegram reporting the thread deleted, and the child is still bound"
    elif accepted:
        observed = ("SENDS-ACCEPTED: Telegram returned message ids for OBS's sends to the thread after the delete "
                    "RPC, and OBS logged no deletion report for it")
    else:
        observed = "NO-SEND: OBS made no send to the thread after the delete RPC"
    return {"victim_still_bound": victim, "observed": observed, "telegram_accepted_message_ids": accepted,
            "deletion_reports": reported[:3], "delete": deleted, "poke": poke}


async def test_burst_of_children_all_routable_then_loud_teardown(lane):
    nonce = _nonce()
    topic = await lane.new_topic()
    ready = await lane.turn(topic, f"Reply with exactly READY-{nonce}; do not call tools.")
    team, parent = ready.end["team"], ready.end["agent_name"]
    mark = lane.events.mark()

    # Nine children through the control socket, back to back.
    launched: dict[str, int] = {}
    for index in range(1, _CHILDREN):
        result = await lane.control(
            "--json", "--as", _CALLER, "launch", "--parent-team", team, "--parent", parent,
            "--name", f"Routing child {index} {nonce}", "--fresh", "--prompt", _child_prompt(nonce, index, team),
        )
        assert result["rc"] == 0, result
        response = json.loads(result["stdout"])
        assert response["ok"], response
        fields = {key.strip(): value.strip() for line in response["text"].splitlines()
                  for key, sep, value in [line.partition(":")] if sep}
        launched[fields["agent_name"]] = index

    # One child launched by the parent model, with an explicit agent_name unlike its display name.
    prefix = next(iter(launched)).split("-", 1)[0]
    explicit = f"{prefix}-explicit-name-{nonce.lower()}"
    payload = {"display_name": f"Routing check different display {nonce}", "agent_name": explicit,
               "fork": False, "inherit_schedules": "false", "prompt": _child_prompt(nonce, 0, team)}
    await lane.send(topic, "Call the `mcp__obs-agent__AgentTask` tool exactly once with these exact arguments, "
                           "then reply LAUNCHED; do not use any other tool.\n" + json.dumps(payload))
    launched[explicit] = 0

    ends = await asyncio.gather(*(lane.wait("turn_end", agent=name, after=mark, timeout=300) for name in launched))
    for end in ends:
        assert end.get("failed") is False, end

    rows = _worker_rows(lane, team)
    config = json.loads(await _read(lane, f"/home/agent/.claude/teams/{team}/config.json") or "{}")
    members = {m.get("name"): m for m in config.get("members") or [] if isinstance(m, dict)}
    for name in launched:
        assert name in rows, (name, sorted(rows))
        assert rows[name][2] not in ("failed", "stopped"), (name, rows[name])
        assert name in members, (name, sorted(members))
    lineage = (members[explicit].get("obs") or {}).get("lineage")
    assert lineage and _lineage_name(lineage) == explicit, (explicit, lineage)

    # A message to every child; a reply back from every child.
    for name, index in launched.items():
        sent = await _message(lane, team, name, f"PING-{nonce}-{index}")
        assert sent.get("ok"), (name, sent)
    await asyncio.gather(*(
        lane.wait("turn_end", agent=name, after=max(float(e["ts"]) for e in ends), timeout=300)
        for name in launched
    ))
    replies = await _read(lane, _OUTBOX)
    for index in launched.values():
        assert f"PONG-{nonce}-{index}" in replies, (index, replies[-3000:])

    # A really deleted topic: complete teardown of that child only.
    victim = next(name for name, index in launched.items() if index == 1)
    victim_topic = int(rows[victim][1])
    teardown_file = lane.run_dir / "tests" / lane.name / "expected-teardown.jsonl"
    teardown_file.parent.mkdir(parents=True, exist_ok=True)
    with teardown_file.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps({"team": team, "agent_name": victim, "deleted_at": time.time()}) + "\n")
    log = lane.lane_dir / "logs" / "telegram-prod.log"
    log_offset = log.stat().st_size if log.exists() else 0
    deleted_mark = lane.events.mark()
    deleted = await lane.delete_topic(victim_topic)
    assert deleted["deleted"], deleted
    poke = await _message(lane, team, victim, f"PING-{nonce}-1 again")
    loop = asyncio.get_running_loop()
    deadline = loop.time() + 120
    while victim in _worker_rows(lane, team):  # obs-e2e-lint: allow (state-db poll; teardown emits no tap event)
        if loop.time() >= deadline:
            raise AssertionError(_teardown_diagnosis(lane, victim, victim_topic, deleted, poke, deleted_mark, log, log_offset))
        await asyncio.sleep(2)  # obs-e2e-lint: allow (bounded teardown poll)
    connection = lane.state_db()
    try:
        status = connection.execute(
            "SELECT status FROM task_handle_state WHERE agent_name=? ORDER BY updated_at DESC LIMIT 1", (victim,)
        ).fetchone()
        route_left = connection.execute("SELECT count(*) FROM route_state WHERE thread_id=?", (victim_topic,)).fetchone()[0]
    finally:
        connection.close()
    # Torn down: the handle is either gone with the route or terminal, never live.
    assert status is None or status[0] in ("failed", "stopped", "completed"), status
    assert route_left == 0, route_left
    refused = await _message(lane, team, victim, "should be refused")
    assert not refused.get("ok"), refused
    survivors = _worker_rows(lane, team)
    for name in launched:
        if name != victim:
            assert name in survivors, name
