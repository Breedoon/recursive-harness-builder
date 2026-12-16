"""Fleet-down detector (obs-89): threshold, scattered errors, recovery, state-file atomicity.

Pure: a fake clock, a temporary directory, no OBS process, no network, no Telegram.
"""
import json
import os
import threading
from pathlib import Path

import pytest

from obs_agent import fleet_health as fh

PERM = "API Error: 502 {\"error\":\"[Errno 13] Permission denied\"}"


class Clock:
    def __init__(self, now=1_800_000_000.0):
        self.now = now

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


def make(tmp_path, clock=None, **kw):
    clock = clock or Clock()
    return fh.FleetHealth(tmp_path / "fleet-health.json", clock=clock, **kw), clock


def read(tmp_path):
    return json.loads((tmp_path / "fleet-health.json").read_text())


def fail(h, n, cls="permission-denied", clock=None, gap=5.0, first=0):
    out = None
    for i in range(first, first + n):
        out = h.record_failure(f"route-{i}", cls) or out
        if clock:
            clock.advance(gap)
    return out


# ---- classification -------------------------------------------------------------

@pytest.mark.parametrize("text,exc,expected", [
    (PERM, None, "permission-denied"),
    ("Spark API key file /x is unreadable (Permission denied)", None, "permission-denied"),
    ("API Error: 529 overloaded_error", None, "upstream-5xx"),
    ("API Error: 401 OAuth access token has been revoked", None, "auth-failed"),
    ("Command failed with exit code 143 (exit code: 143)", None, "cli-killed"),
    ("Command failed with exit code -15 (exit code: -15)", None, "cli-killed"),
    ("Command failed with exit code 1", None, "cli-crashed"),
    ("No space left on device", None, "disk-full"),
    ("Connection refused", None, "connection-failed"),
])
def test_infrastructure_errors_have_a_class(text, exc, expected):
    assert fh.classify_error(text, exc) == expected


@pytest.mark.parametrize("text", [
    "You've hit your limit · resets 11am (UTC)",
    "API Error: 429 rate_limit_error",
    "Prompt is too long",
    "API Error: 400 invalid_request_error",
    "Request was aborted",
    "some words nobody recognizes",
    None,
])
def test_ordinary_errors_are_not_counted(text):
    assert fh.classify_error(text, None) is None


def test_spark_night_reservation_is_not_auth_failed():
    # 2026-12-16 (ops-1192): the PI night drain's 403 tripped "auth-failed" on five local routes
    from obs_agent.spark_night import RESERVED
    body = json.dumps({"type": "error", "error": {"type": "permission_error", "message": RESERVED}})
    assert fh.classify_error(f"API Error: 403 {body}", None) is None
    assert fh.classify_error(None, RuntimeError(f"API Error: 403 {body}")) is None
    # a plain 403 is still an auth failure
    plain = 'API Error: 403 {"type":"error","error":{"type":"permission_error","message":"nope"}}'
    assert fh.classify_error(plain, None) == "auth-failed"


@pytest.mark.parametrize("exc", [
    RuntimeError("API Error: 429 rate_limit_error"),
    RuntimeError("Prompt is too long"),
    RuntimeError("Request was aborted"),
    RuntimeError("API Error: 400 invalid_request_error"),
    RuntimeError("You've hit your limit \u00b7 resets 11am (UTC)"),
])
def test_ordinary_errors_raised_as_exceptions_are_not_counted(exc):
    # an exception must not become "error:<Name>" just because it is an exception
    assert fh.classify_error(None, exc) is None
    assert fh.classify_error(f"{type(exc).__name__}: {exc}", exc) is None


def test_exception_chain_decides_the_class():
    hook = RuntimeError("Rejected user hook: hook path or Git verification failed")
    hook.__cause__ = PermissionError(13, "Permission denied", "/workspace/runtime")
    assert fh.classify_error("RuntimeError: Rejected user hook", hook) == "permission-denied"
    assert fh.classify_error(None, ValueError("odd")) == "error:ValueError"
    assert fh.classify_error(None, OSError(28, "No space left on device")) == "disk-full"


# ---- threshold ------------------------------------------------------------------

def test_trips_at_n_distinct_routes_inside_the_window(tmp_path):
    h, clock = make(tmp_path)
    assert fail(h, 4, clock=clock) is None
    assert h.state == fh.STATE_OK
    t = h.record_failure("route-4", "permission-denied")
    assert t is not None and t.kind == "down" and t.announce
    assert t.error_class == "permission-denied" and t.routes == 5
    assert h.state == fh.STATE_DOWN


def test_one_flaky_topic_never_trips(tmp_path):
    h, clock = make(tmp_path)
    for _ in range(200):
        assert h.record_failure("route-1", "permission-denied") is None
        clock.advance(1)
    assert h.state == fh.STATE_OK
    assert h.snapshot()["routes"] == 1


def test_scattered_errors_do_not_trip(tmp_path):
    h, clock = make(tmp_path)
    for i in range(12):  # twelve routes, but one every 2 minutes: never 5 inside 5 minutes
        assert h.record_failure(f"route-{i}", "permission-denied") is None
        clock.advance(120)
    assert h.state == fh.STATE_OK


def test_different_classes_do_not_add_up(tmp_path):
    h, _ = make(tmp_path)
    classes = ["permission-denied", "upstream-5xx", "cli-killed", "disk-full"]
    for i in range(8):
        assert h.record_failure(f"route-{i}", classes[i % 4]) is None
    assert h.state == fh.STATE_OK


def test_ordinary_failures_are_ignored(tmp_path):
    h, _ = make(tmp_path)
    for i in range(30):
        assert h.record_failure(f"route-{i}", None) is None
    assert h.state == fh.STATE_OK and h.snapshot()["routes"] == 0


def test_since_is_the_first_failure_in_the_window(tmp_path):
    h, clock = make(tmp_path)
    start = clock.now
    fail(h, 5, clock=clock, gap=10)
    assert h.since == start
    assert read_after_flush(h, tmp_path)["since_epoch"] == start


class Lines:
    """What Daniel would have read: feeds every transition in, keeps the lines that are announced."""

    def __init__(self, h):
        self.h, self.lines = h, []

    def take(self, transition):
        if transition is not None and transition.announce:
            self.lines.append(transition.kind)
        return transition

    def fail(self, n, clock=None, gap=1.0, first=0, cls="permission-denied"):
        for i in range(first, first + n):
            self.take(self.h.record_failure(f"route-{i}", cls))
            if clock:
                clock.advance(gap)

    def ok(self, *routes):
        for r in routes:
            self.take(self.h.record_success(r))

    def tick(self):
        return self.take(self.h.tick())


def test_the_dwell_before_working_again_is_five_minutes():
    assert fh.RECOVERY_DWELL_SECONDS == 300.0


def test_a_flap_never_leaves_working_again_as_the_last_word_while_down(tmp_path):
    """Reviewer's sequence (obs-89 VERIFY F1): fail, two routes work, fail again 68 s later."""
    h, clock = make(tmp_path)
    log = Lines(h)
    log.fail(5, clock, gap=2)  # t+0..8: down, announced
    clock.advance(2)
    log.ok("route-0", "route-1")  # t+10: state ok again, but nothing said yet
    assert h.state == fh.STATE_OK and log.lines == ["down"]
    clock.advance(68)
    log.fail(5, clock, gap=2, first=20)  # t+78: down again
    assert h.state == fh.STATE_DOWN
    assert log.lines == ["down"]  # no false "working again"; the first down line still stands
    assert log.tick() is None
    clock.advance(300 + 1)
    assert log.tick() is None  # still down: nothing to clear
    log.ok("route-20", "route-21")
    clock.advance(300 + 1)
    assert log.tick().kind == "all_clear"
    assert log.lines == ["down", "all_clear"]


def test_working_again_is_posted_once_after_the_dwell(tmp_path):
    h, clock = make(tmp_path)
    log = Lines(h)
    log.fail(5)
    log.ok("route-0", "route-1")
    assert log.lines == ["down"]
    clock.advance(300 - 1)
    assert log.tick() is None
    clock.advance(2)
    t = log.tick()
    assert t.kind == "all_clear" and t.announce and t.since == h._since_said
    assert log.tick() is None  # once
    clock.advance(1000)
    assert log.tick() is None
    assert log.lines == ["down", "all_clear"]


def test_a_down_after_a_sent_all_clear_is_always_announced(tmp_path):
    h, clock = make(tmp_path)  # default cooldown
    log = Lines(h)
    log.fail(5)
    log.ok("route-0", "route-1")
    clock.advance(300 + 1)
    log.tick()
    clock.advance(5)  # far inside the 10 minute cooldown
    log.fail(5, first=40)
    assert log.lines == ["down", "all_clear", "down"]
    log.ok("route-40", "route-41")
    clock.advance(300 + 1)
    log.tick()
    assert log.lines == ["down", "all_clear", "down", "all_clear"]


def test_consecutive_down_lines_obey_the_default_cooldown(tmp_path):
    assert fh.REPOST_COOLDOWN_SECONDS == 600.0
    h, clock = make(tmp_path)  # the production default
    log = Lines(h)
    log.fail(5)
    log.ok("route-0", "route-1")  # recovered, no line yet
    clock.advance(30)
    log.fail(5, first=10)  # down again before any all-clear: the first line still stands
    assert log.lines == ["down"]
    log.ok("route-10", "route-11")
    clock.advance(600 - 100)  # inside the cooldown, re-trip: silent
    log.fail(5, first=20)
    assert log.lines == ["down"]
    log.ok("route-20", "route-21")
    clock.advance(600 + 1)  # long after the last line, still no all-clear sent
    log.fail(5, first=30)
    assert log.lines == ["down", "down"]


# ---- recovery -------------------------------------------------------------------

def test_recovery_needs_two_routes_that_failed_to_work_again(tmp_path):
    h, clock = make(tmp_path)
    fail(h, 5)
    assert h.record_success("route-0") is None
    assert h.record_success("unaffected-route") is None  # never failed: proves nothing
    assert h.state == fh.STATE_DOWN
    t = h.record_success("route-1")
    assert t.kind == "recovered" and not t.announce and t.error_class == "permission-denied"
    assert h.state == fh.STATE_OK


def test_recovery_waits_while_the_class_still_fails_widely(tmp_path):
    h, clock = make(tmp_path)
    fail(h, 8)
    h.record_success("route-0")
    assert h.record_success("route-1") is None  # six routes still failing
    for i in range(2, 6):
        h.record_success(f"route-{i}")
    assert h.state == fh.STATE_OK  # fewer than 5 still failing and 2+ working


def test_recovery_by_ageing_out_of_the_window(tmp_path):
    h, clock = make(tmp_path)
    fail(h, 8)
    h.record_success("route-0")
    assert h.record_success("route-1") is None  # six routes are still failing
    clock.advance(h.window_seconds + 1)  # nothing new fails; the old failures leave the window
    t = h.tick()
    assert t is not None and t.kind == "recovered"


def test_recovery_resets_the_per_topic_counts(tmp_path):
    h, _ = make(tmp_path)
    fail(h, 5)
    h.record_success("route-0")
    h.record_success("route-1")
    assert h.snapshot()["routes"] == 0
    # the next burst needs five new failures, not the leftover ones
    assert fail(h, 4, first=20) is None


def test_a_new_error_class_during_an_episode_does_not_double_post(tmp_path):
    h, _ = make(tmp_path)
    fail(h, 5)
    assert fail(h, 6, cls="cli-killed", first=50) is None
    assert h.error_class == "permission-denied"


# ---- state file -------------------------------------------------------------------

def read_after_flush(h, tmp_path):
    assert h.flush() is True
    return read(tmp_path)


def test_state_file_schema(tmp_path):
    h, clock = make(tmp_path)
    data = read_after_flush(h, tmp_path)
    assert data["schema"] == 1 and data["state"] == "ok"
    assert data["error_class"] is None and data["routes"] == 0
    assert data["pid"] == os.getpid()
    for key in ("since", "since_epoch", "threshold_routes", "window_seconds", "last_failure",
                "last_success", "updated", "updated_epoch", "started"):
        assert key in data
    fail(h, 5)
    down = read_after_flush(h, tmp_path)
    assert down["state"] == "fleet_down" and down["error_class"] == "permission-denied"
    assert down["routes"] == 5 and down["since"].endswith("Z")
    assert down["last_failure"] is not None
    h.record_success("route-0"); h.record_success("route-1")
    ok = read_after_flush(h, tmp_path)
    assert ok["state"] == "ok" and ok["last_success"] is not None


def test_heartbeat_refreshes_updated(tmp_path):
    h, clock = make(tmp_path, heartbeat_seconds=60)
    h.flush()
    assert not h.needs_flush()
    clock.advance(61)
    assert h.needs_flush()
    h.flush()
    assert read(tmp_path)["updated_epoch"] == round(clock.now, 3)


def test_write_is_atomic_for_a_concurrent_reader(tmp_path):
    path = tmp_path / "state.json"
    stop = threading.Event()
    bad = []

    def reader():
        while not stop.is_set():
            try:
                json.loads(path.read_text())
            except FileNotFoundError:
                continue
            except ValueError as exc:  # a torn or empty file
                bad.append(exc)

    fh.atomic_write_json(path, {"n": 0})
    t = threading.Thread(target=reader)
    t.start()
    try:
        for i in range(300):
            fh.atomic_write_json(path, {"n": i, "pad": "x" * 20_000})
    finally:
        stop.set()
        t.join()
    assert bad == []
    assert [p.name for p in tmp_path.iterdir()] == ["state.json"]  # no temp file left behind


def test_failed_write_leaves_the_old_file_and_no_temp(tmp_path, monkeypatch):
    path = tmp_path / "state.json"
    fh.atomic_write_json(path, {"n": 1})

    def boom(*a, **k):
        raise OSError(13, "Permission denied")

    monkeypatch.setattr(os, "replace", boom)
    with pytest.raises(OSError):
        fh.atomic_write_json(path, {"n": 2})
    monkeypatch.undo()
    assert json.loads(path.read_text()) == {"n": 1}
    assert [p.name for p in tmp_path.iterdir()] == ["state.json"]


def test_flush_never_raises_when_the_directory_is_unwritable(tmp_path, monkeypatch):
    h, clock = make(tmp_path)

    def boom(*a, **k):
        raise PermissionError(13, "Permission denied")

    monkeypatch.setattr(fh, "atomic_write_json", boom)
    assert h.flush() is False
    assert not h.needs_flush()  # no tight retry loop while the disk is unreadable
    clock.advance(fh.WRITE_RETRY_SECONDS + 1)
    assert h.needs_flush()  # but it stays dirty and is retried


def test_no_path_means_no_file_and_no_error(tmp_path):
    h = fh.FleetHealth(None, clock=Clock())
    fail(h, 5)
    assert h.flush() is False and h.state == fh.STATE_DOWN


def test_fleet_down_survives_a_restart_and_recovers_on_two_working_routes(tmp_path):
    h, clock = make(tmp_path)
    fail(h, 5)
    h.flush()
    clock.advance(120)
    h2 = fh.FleetHealth(tmp_path / "fleet-health.json", clock=clock)
    assert h2.state == fh.STATE_DOWN and h2.since == h.since
    assert h2.record_success("a") is None
    t = h2.record_success("b")
    assert t.kind == "recovered" and not t.announce
    clock.advance(300 + 1)
    clear = h2.tick()  # the line from before the restart is the last word, so the all-clear is owed
    assert clear.kind == "all_clear" and clear.announce and clear.since == h.since


def test_a_stale_fleet_down_from_a_dead_process_is_not_trusted(tmp_path):
    h, clock = make(tmp_path)
    fail(h, 5)
    h.flush()
    clock.advance(fh.RESTORE_MAX_AGE_SECONDS + 1)
    assert fh.FleetHealth(tmp_path / "fleet-health.json", clock=clock).state == fh.STATE_OK


def test_unreadable_previous_file_starts_ok(tmp_path):
    (tmp_path / "fleet-health.json").write_text("{not json")
    assert fh.FleetHealth(tmp_path / "fleet-health.json", clock=Clock()).state == fh.STATE_OK


# ---- messages and configuration ----------------------------------------------------

def test_messages_are_plain_and_short():
    when = 1_800_000_000.0  # 2027-01-15 08:00:00 UTC -> 09:00 in Warsaw
    assert fh.down_message(when) == "Agents are failing across the board since 09:00. Checking."
    assert "working again" in fh.recovered_message(when)


def test_from_env_reads_threshold_and_path(tmp_path, monkeypatch):
    monkeypatch.delenv("OBS_FLEET_HEALTH_FILE", raising=False)
    monkeypatch.setenv("OBS_FLEET_DOWN_ROUTES", "3")
    monkeypatch.setenv("OBS_FLEET_DOWN_WINDOW_SECONDS", "60")
    h = fh.from_env(tmp_path)
    assert h.path == tmp_path / "fleet-health.json" and h.min_routes == 3 and h.window_seconds == 60
    monkeypatch.setenv("OBS_FLEET_HEALTH_FILE", "")
    assert fh.from_env(tmp_path).path is None


# ---- write rate and event-loop ownership ---------------------------------------------

def test_a_finished_turn_does_not_make_the_file_dirty(tmp_path):
    h, clock = make(tmp_path, heartbeat_seconds=60)
    assert h.flush()
    for i in range(50):
        h.record_success(f"route-{i}")
        h.record_failure(f"route-{i}", None)
        h.record_failure("flaky", "permission-denied")
        clock.advance(0.5)
    assert not h.needs_flush()  # only a state change or the minute heartbeat writes
    clock.advance(60)
    assert h.needs_flush()


def test_a_state_change_writes_at_once_and_the_heartbeat_is_the_only_other_write(tmp_path):
    h, clock = make(tmp_path, heartbeat_seconds=60)
    h.flush()
    clock.advance(1)
    fail(h, 5)
    assert h.needs_flush()  # trip: immediate
    h.flush()
    assert not h.needs_flush()
    h.record_success("route-0")
    h.record_success("route-1")  # recovery: immediate
    assert h.needs_flush()
    writes = 0
    for _ in range(300):  # five minutes of 1 s ticks
        h.tick()
        if h.needs_flush():
            h.flush()
            writes += 1
        clock.advance(1)
    assert writes <= 6  # the recovery write plus about one a minute


def test_prepare_then_write_elsewhere_matches_flush_and_failure_is_noted_on_the_owner(tmp_path):
    h, clock = make(tmp_path)
    data = h.prepare_flush()  # owner thread
    fh.atomic_write_json(h.path, data)  # any thread
    assert h.note_write(None) is True
    assert read(tmp_path)["state"] == "ok"
    h.record_success("x")
    clock.advance(1)
    data = h.prepare_flush()
    assert h.note_write(OSError(13, "Permission denied")) is False
    assert not h.needs_flush()  # waits
    clock.advance(fh.WRITE_RETRY_SECONDS + 1)
    assert h.needs_flush()


# ---- restarts: what Daniel was last told survives ---------------------------------------

def restart(tmp_path, clock, seconds):
    clock.advance(seconds)
    return fh.FleetHealth(tmp_path / "fleet-health.json", clock=clock)


def test_the_file_says_whether_a_failing_line_is_owed_its_working_again(tmp_path):
    h, clock = make(tmp_path)
    assert read_after_flush(h, tmp_path)["owes_all_clear"] is False
    fail(h, 5)
    data = read_after_flush(h, tmp_path)
    assert data["owes_all_clear"] is True and data["since_said_epoch"] == h.since
    h.record_success("route-0"); h.record_success("route-1")
    assert read_after_flush(h, tmp_path)["owes_all_clear"] is True  # recovered, line still owed
    clock.advance(301)
    assert h.tick().kind == "all_clear"
    assert read_after_flush(h, tmp_path)["owes_all_clear"] is False


def test_restart_during_the_dwell_resumes_it_and_sends_working_again_once(tmp_path):
    h, clock = make(tmp_path)
    log = Lines(h)
    log.fail(5)
    log.ok("route-0", "route-1")  # ok again, dwell running
    h.flush()
    h2 = restart(tmp_path, clock, 120)  # OBS restarts two minutes later
    log2 = Lines(h2)
    assert h2.state == fh.STATE_OK
    assert log2.tick() is None
    clock.advance(299)
    assert log2.tick() is None
    clock.advance(2)
    t = log2.tick()
    assert t.kind == "all_clear" and t.announce and t.since == h.since
    assert log2.lines == ["all_clear"] and log2.tick() is None  # no second failing line, one all-clear
    assert read_after_flush(h2, tmp_path)["owes_all_clear"] is False
    h3 = restart(tmp_path, clock, 10)  # and another restart owes nothing
    clock.advance(1000)
    assert h3.tick() is None


def test_restart_during_the_dwell_then_a_trip_keeps_quiet_and_clears_once_at_the_end(tmp_path):
    h, clock = make(tmp_path)
    Lines(h).fail(5)
    h.record_success("route-0"); h.record_success("route-1")
    h.flush()
    h2 = restart(tmp_path, clock, 60)
    log2 = Lines(h2)
    log2.fail(5, first=30)  # the fleet trips again: the episode is still open
    assert h2.state == fh.STATE_DOWN and log2.lines == []  # no duplicate "failing"
    log2.ok("route-30", "route-31")
    clock.advance(301)
    assert log2.tick().kind == "all_clear"
    assert log2.lines == ["all_clear"]


def test_restart_while_down_sends_no_second_failing_line_and_clears_once(tmp_path):
    h, clock = make(tmp_path)
    Lines(h).fail(5)
    h.flush()
    h2 = restart(tmp_path, clock, 90)
    log2 = Lines(h2)
    assert h2.state == fh.STATE_DOWN
    log2.fail(6, first=50)  # keeps failing after the restart
    assert log2.lines == []
    log2.ok("route-50", "route-51", "route-52")
    clock.advance(301)
    assert log2.tick().kind == "all_clear" and log2.lines == ["all_clear"]


def test_a_file_from_before_this_field_still_restores_a_down_episode(tmp_path):
    h, clock = make(tmp_path)
    fail(h, 5)
    data = h.snapshot()
    del data["owes_all_clear"], data["since_said_epoch"]
    fh.atomic_write_json(tmp_path / "fleet-health.json", data)
    h2 = restart(tmp_path, clock, 30)
    assert h2.state == fh.STATE_DOWN and h2._last_kind == "down" and h2._since_said == h.since


def test_nothing_owed_means_a_clean_start(tmp_path):
    h, clock = make(tmp_path)
    h.flush()
    h2 = restart(tmp_path, clock, 10)
    assert h2._pending_clear is None and h2._last_kind is None


@pytest.mark.parametrize("content", ["[]", "null", '"x"', "7", "true"])
def test_valid_json_that_is_not_an_object_is_treated_like_a_corrupt_file(tmp_path, content):
    (tmp_path / "fleet-health.json").write_text(content)
    h = fh.FleetHealth(tmp_path / "fleet-health.json", clock=Clock())
    assert h.state == fh.STATE_OK and h._last_kind is None
    assert h.flush() and read(tmp_path)["state"] == "ok"  # and it keeps writing state


def test_an_owed_line_about_an_episode_over_a_day_old_is_dropped_silently(tmp_path):
    assert fh.OWED_LINE_MAX_AGE_SECONDS == 24 * 3600.0
    h, clock = make(tmp_path)
    Lines(h).fail(5)
    h.record_success("route-0"); h.record_success("route-1")
    h.flush()
    old = restart(tmp_path, clock, 24 * 3600 + 10)  # a day later
    assert old._pending_clear is None and old._last_kind is None
    clock.advance(1000)
    assert old.tick() is None
    assert read_after_flush(old, tmp_path)["owes_all_clear"] is False  # and the file forgets it
    # one hour short of a day it is still owed
    h2, clock2 = make(tmp_path / "b")
    Lines(h2).fail(5)
    h2.record_success("route-0"); h2.record_success("route-1")
    h2.flush()
    young = restart(tmp_path / "b", clock2, 23 * 3600)
    assert young._pending_clear is not None and young._last_kind == "down"


def test_the_all_clear_is_written_at_once_not_at_the_next_heartbeat(tmp_path):
    h, clock = make(tmp_path, heartbeat_seconds=3600)
    Lines(h).fail(5)
    h.record_success("route-0"); h.record_success("route-1")
    h.flush()
    assert not h.needs_flush()
    clock.advance(301)
    assert h.tick().kind == "all_clear"
    assert h.needs_flush()  # immediately, far inside the hour-long heartbeat
    h.flush()
    assert read(tmp_path)["owes_all_clear"] is False
    assert not h.needs_flush()
