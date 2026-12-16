"""obs-90.9.18: a resumed conversation on the bundled CLI moves to obs-cli only at a cold turn."""

from __future__ import annotations

import json
import time
from datetime import datetime, timezone

import pytest

from obs_agent import cli_runtime as cr

MODEL = "claude-sonnet-5-5"


@pytest.fixture()
def env(tmp_path, monkeypatch):
    releases = tmp_path / "releases"
    binary = releases / "abc1234" / "obs-cli"
    binary.parent.mkdir(parents=True)
    binary.write_bytes(b"#!/bin/sh\n")
    binary.chmod(0o755)
    monkeypatch.setattr(cr, "RELEASES_ROOT", str(releases))
    monkeypatch.delenv("OBS_CACHE_READINESS_TTLS", raising=False)
    return tmp_path, str(binary), tmp_path / "rt.sqlite3"


def _canary(tmp_path, binary, **extra):
    data = {"cli_path": binary, "percentage": 100, "models": [MODEL], **extra}
    path = tmp_path / "canary.json"
    path.write_text(json.dumps(data))
    return cr.load_canary(path)


def _transcript(tmp_path, age_seconds, name="t.jsonl"):
    stamp = datetime.fromtimestamp(time.time() - age_seconds, timezone.utc).isoformat().replace("+00:00", "Z")
    path = tmp_path / name
    path.write_text(json.dumps({
        "type": "assistant", "timestamp": stamp,
        "message": {"model": MODEL, "usage": {"input_tokens": 5, "cache_read_input_tokens": 1000}},
    }) + "\n")
    return path


def _select(canary, db, transcript, resume="s1", model=MODEL):
    return cr.select_runtime(
        canary=canary, agent_name=None, team_name=None, eligible=True,
        resume_session_id=resume, db_path=db, model=model, transcript_path=transcript,
    )


def _resume(canary, db, transcript, resume="s1"):
    """One resume build as session.py does it: select, then record against the resumed id."""
    selection = _select(canary, db, transcript, resume)
    if selection.record:
        cr.put_selection(db, resume, selection)
    return selection


def test_cold_bundled_resume_without_record_moves(env):
    tmp, binary, db = env
    sel = _select(_canary(tmp, binary, existing_when_cold=True), db, _transcript(tmp, 7200))
    assert sel.cli_path == binary
    assert sel.assignment == "percentage" and sel.percentage == 100
    assert sel.reason == "resume moves to obs-cli at a cold turn"


def test_cold_move_is_sticky_and_overwrites_bundled_record(env):
    tmp, binary, db = env
    cr.put_record(db, "s1", cr.BUNDLED_RUNTIME, None, assignment="percentage-bundled", percentage=100)
    canary = _canary(tmp, binary, existing_when_cold=True)
    assert _resume(canary, db, _transcript(tmp, 7200)).cli_path == binary
    record = cr.get_record(db, "s1")
    assert record.cli_path == binary and record.assignment == "percentage"
    # A later resume is warm now, yet stays on the binary (and without the transcript at all).
    later = _resume(canary, db, _transcript(tmp, 10, "warm.jsonl"))
    assert later.cli_path == binary and later.reason.startswith("resume stays on the recorded obs-cli")
    assert _resume(canary, db, None).cli_path == binary


def test_cold_move_overwrites_null_assignment_row(env):
    tmp, binary, db = env
    cr.put_record(db, "s1", cr.BUNDLED_RUNTIME, None)  # row written before the assignment column
    _resume(_canary(tmp, binary, existing_when_cold=True), db, _transcript(tmp, 7200))
    assert cr.get_record(db, "s1").assignment == "percentage"


def test_warm_resume_stays_bundled(env):
    tmp, binary, db = env
    sel = _resume(_canary(tmp, binary, existing_when_cold=True), db, _transcript(tmp, 60))
    assert sel.cli_path is None and sel.runtime == cr.BUNDLED_RUNTIME
    assert cr.get_record(db, "s1").cli_path is None


def test_missing_transcript_or_unknown_family_stays_bundled(env):
    tmp, binary, db = env
    canary = _canary(tmp, binary, existing_when_cold=True)
    assert _select(canary, db, None).cli_path is None
    assert _select(canary, db, tmp / "absent.jsonl").cli_path is None
    stamp = datetime.fromtimestamp(time.time() - 9000, timezone.utc).isoformat().replace("+00:00", "Z")
    odd = tmp / "odd.jsonl"
    odd.write_text(json.dumps({"type": "assistant", "timestamp": stamp, "message": {"model": "mystery-1"}}) + "\n")
    assert _select(canary, db, odd, model="mystery-1").cli_path is None  # model not in canary.models either


@pytest.mark.parametrize("extra", [{}, {"existing_when_cold": False}, {"existing_when_cold": "yes"}, {"existing_when_cold": 1}])
def test_key_absent_false_or_not_bool_is_todays_behaviour(env, extra):
    tmp, binary, db = env
    canary = _canary(tmp, binary, **extra)
    assert canary.existing_when_cold is False
    sel = _select(canary, db, _transcript(tmp, 7200))
    assert sel.cli_path is None and sel.reason == "resume stays on the bundled CLI (never drawn)"


def test_non_bool_warns_once(env, caplog):
    tmp, binary, _ = env
    with caplog.at_level("WARNING"):
        _canary(tmp, binary, existing_when_cold="yes")
        _canary(tmp, binary, existing_when_cold="yes")
    assert sum("existing_when_cold" in r.getMessage() for r in caplog.records) == 1


def test_lost_draw_keeps_todays_record(env, monkeypatch):
    tmp, binary, db = env
    monkeypatch.setattr(cr, "_draw", lambda percentage: False)
    cr.put_record(db, "s1", cr.BUNDLED_RUNTIME, None, assignment="percentage-bundled", percentage=50)
    sel = _resume(_canary(tmp, binary, existing_when_cold=True, percentage=50), db, _transcript(tmp, 7200))
    assert sel.cli_path is None and sel.assignment is None
    assert cr.get_record(db, "s1").assignment == "percentage-bundled"
    # The next cold resume draws again and can win.
    monkeypatch.setattr(cr, "_draw", lambda percentage: True)
    assert _select(_canary(tmp, binary, existing_when_cold=True, percentage=50), db, _transcript(tmp, 7200)).cli_path == binary


def test_percentage_zero_rolls_a_moved_session_back(env):
    tmp, binary, db = env
    _resume(_canary(tmp, binary, existing_when_cold=True), db, _transcript(tmp, 7200))
    for extra in ({"percentage": 0}, {"models": []}):
        sel = _select(_canary(tmp, binary, existing_when_cold=True, **extra), db, _transcript(tmp, 7200))
        assert sel.cli_path is None and sel.reason == "not selected"


def test_ttl_env_applies(env, monkeypatch):
    tmp, binary, db = env
    canary = _canary(tmp, binary, existing_when_cold=True)
    path = _transcript(tmp, 120)
    assert _select(canary, db, path).cli_path is None  # 2 min < default 58 min
    monkeypatch.setenv("OBS_CACHE_READINESS_TTLS", "claude=60")
    assert _select(canary, db, path).cli_path == binary


def test_named_agent_branch_unchanged(env):
    tmp, binary, db = env
    canary = _canary(tmp, binary, existing_when_cold=True, agents=["a"])
    sel = cr.select_runtime(
        canary=canary, agent_name="a", team_name=None, eligible=True,
        resume_session_id="s1", db_path=db, model=MODEL, transcript_path=_transcript(tmp, 7200),
    )
    assert sel.reason == "resume stays on the bundled CLI"
