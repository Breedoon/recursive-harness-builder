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


def test_repeat_trip_inside_cooldown_moves_the_file_but_posts_nothing(tmp_path):
    h, clock = make(tmp_path, repost_cooldown_seconds=600)
    assert fail(h, 5).announce
    for i in range(2):
        h.record_success(f"route-{i}")
    assert h.state == fh.STATE_OK
    clock.advance(30)
    second = fail(h, 5, first=10)
    assert second.kind == "down" and second.announce is False
    assert h.state == fh.STATE_DOWN
    for i in range(10, 12):
        recovered = h.record_success(f"route-{i}")
    assert recovered.kind == "recovered" and recovered.announce is False


# ---- recovery -------------------------------------------------------------------

def test_recovery_needs_two_routes_that_failed_to_work_again(tmp_path):
    h, clock = make(tmp_path)
    fail(h, 5)
    assert h.record_success("route-0") is None
    assert h.record_success("unaffected-route") is None  # never failed: proves nothing
    assert h.state == fh.STATE_DOWN
    t = h.record_success("route-1")
    assert t.kind == "recovered" and t.announce and t.error_class == "permission-denied"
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
    assert t.kind == "recovered" and t.announce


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
