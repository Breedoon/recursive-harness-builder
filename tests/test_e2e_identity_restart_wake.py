"""Offline checks of the E2E identity rule for an OBS-started wake cut off by a recorded restart.

Shaped on run 20261203T161000Z-855abc (obs22 restart case): the child's idle notice woke its parent
0.1 s after the restart witness's turn began; the restart came 3.9 s later; 36.9 s after the restart
the new daemon continued the parent's session with a message-triggered turn (OBS's own resume
notice) that completed. The rule accepts this as session continuation, not as recovery of the
interrupted wake itself. Each mutation must stay SETUP-INVALID ("missing turn_end"); no live lane
is needed.
"""
from __future__ import annotations

import copy
import json
from pathlib import Path

import pytest

from tests.e2e.harness.identity import BUNDLED_PATH, lane_identity

TEAM, AGENT, SESSION = "team-obs22", "team-obs22", "33cd5871-6cf8-4204-a391-4a1fc28138a6"
OLD, NEW = 4549, 5100
WITNESS_BUILT, WAKE, RESTART, RESUME = 1000.0, 1000.1, 1003.9, 1040.8
WAKE_SEQ = 2


def _build(seq, ts, pid, source, session=SESSION):
    return {"ts": ts, "seq": seq, "kind": "session_build", "pid": pid, "team": TEAM, "agent_name": AGENT,
            "session_id": session, "source": source, "runtime": "cc-2.1.59", "version": "2.1.59"}


def _end(ts, pid, failed=False, session=SESSION):
    return {"ts": ts, "kind": "turn_end", "pid": pid, "team": TEAM, "agent_name": AGENT,
            "session_id": session, "failed": failed, "cli_runtime": "cc-2.1.59"}


def _proc(ts, pid, start):
    return {"ts": ts, "pid": pid, "start": start, "argv0": BUNDLED_PATH, "team": TEAM, "agent_name": AGENT}


def _case():
    events = [
        _build(1, 900.0, OLD, "fresh"), _end(902.0, OLD),
        {"ts": WAKE - 0.05, "kind": "turn_start", "pid": OLD, "team": TEAM, "agent_name": AGENT, "trigger": "none"},
        _build(WAKE_SEQ, WAKE, OLD, "resume"),
        _build(3, RESUME, NEW, "resume"), _end(RESUME + 12.7, NEW),
    ]
    processes = [_proc(900.1, 4637, 1), _proc(WAKE + 2.2, 4966, 2), _proc(RESUME + 0.1, 5200, 3)]
    start = {"id": "w1", "team": TEAM, "agent_name": "witness-child", "old_build_ts": WITNESS_BUILT,
             "old_daemon_pid": OLD, "restart_at": RESTART}
    finish = {"id": "w1", "new_daemon_pid": NEW, "restart_rc": 0, "snapshot_at": RESTART + 12.0,
              "restart_stdout": f"sent SIGUSR1 (maintenance restart) to telegram_main pid {OLD}",
              "after_processes": [{"pid": NEW, "start": 9, "state": "S"}]}
    return {"events": events, "processes": processes, "start": start, "finish": finish}


def _identity(tmp_path: Path, case: dict) -> dict:
    lane = tmp_path / "lanes" / "lane1"
    tests = tmp_path / "tests" / "lane1"
    lane.mkdir(parents=True)
    tests.mkdir(parents=True)
    def write(path, rows):
        path.write_text("".join(json.dumps(row) + "\n" for row in rows))
    write(lane / "events.jsonl", case["events"])
    write(lane / "cli-processes.jsonl", case["processes"])
    write(tests / "restart-start.jsonl", [case["start"]])
    write(tests / "restart-finish.jsonl", [case["finish"]])
    return lane_identity(lane, {})


def _mutate(kind):
    case = copy.deepcopy(_case())
    events = case["events"]
    if kind == "long_gap":
        # Restart and the continuation moved 900 s later: the wake is no longer inside the witness window.
        case["start"]["restart_at"] += 900
        case["finish"]["snapshot_at"] += 900
        for event in events:
            if event["pid"] == NEW:
                event["ts"] += 900
        for process in case["processes"]:
            if process["pid"] == 5200:
                process["ts"] += 900
    elif kind == "wake_before_witness":
        for event in events:
            if event["pid"] == OLD and event["ts"] >= WAKE - 0.05:
                event["ts"] -= 30
        case["processes"][1]["ts"] -= 30
    elif kind == "message_trigger":
        next(e for e in events if e["kind"] == "turn_start")["trigger"] = "message"
    elif kind == "resumed_failed":
        events[-1]["failed"] = True
    elif kind == "resumed_missing":
        events.pop()
    elif kind == "old_cli_survives":
        case["finish"]["after_processes"].append({"pid": 4966, "start": 2, "state": "S"})
    elif kind == "resume_too_late":
        for event in events:
            if event["pid"] == NEW:
                event["ts"] += 1000
        case["processes"][2]["ts"] += 1000
    elif kind == "other_team_witness":
        case["start"]["team"] = "another-team"
    else:
        raise ValueError(kind)
    return case


def test_captured_shape_matches(tmp_path):
    result = _identity(tmp_path, _case())
    assert result["status"] == "MATCH", result["errors"]
    assert any(row.get("session_continued_after_restart") for row in result["sessions"])


@pytest.mark.parametrize("kind", ["long_gap", "wake_before_witness", "message_trigger", "resumed_failed",
                                  "resumed_missing", "old_cli_survives", "resume_too_late", "other_team_witness"])
def test_mutations_stay_setup_invalid(tmp_path, kind):
    result = _identity(tmp_path, _mutate(kind))
    assert result["status"] == "SETUP-INVALID", kind
    assert {"agent_name": AGENT, "build_seq": WAKE_SEQ, "reason": "missing turn_end"} in [
        {"agent_name": e.get("agent_name"), "build_seq": e.get("build_seq"), "reason": e.get("reason")}
        for e in result["errors"]], (kind, result["errors"])
