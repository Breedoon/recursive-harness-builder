from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import hashlib
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import socket
import sqlite3
from threading import Event, Thread

import pytest

from obs_agent import spark_morning_fallback as helper


DAY = "2026-12-17"
KEY = "a" * 32
NOW = datetime(2026, 12, 17, 7, tzinfo=timezone.utc)
TARGET = (-1003941618845, 79605)
SECRET = "synthetic private report — <keep literal>"
BODY = " " + SECRET + "\n" + "🧪x" * 1490 + "\n Last line. \n"
TOKEN = "42:synthetic_token_only"


def _pin(state, body, *, tag=True, valid_digest=True):
    root = state / "pins"
    index = root / "managed-morning-index"
    index.mkdir(parents=True, exist_ok=True)
    source = root / "morning.md"
    tag_flag = "yes" if tag else "no"
    envelope = f"morning-update {DAY} tag: {tag_flag} team: synthetic holder: synthetic runner: synthetic\n{body}"
    source.write_text(f"## Sent to the trunk (synthetic)\n\n{envelope}\n")
    (index / f"{DAY}.json").write_text(json.dumps({
        "delivery_date": DAY, "morning_md": str(source), "start_line": 3,
        "end_line": 3 + envelope.count("\n"),
        "sha256": hashlib.sha256(envelope.encode()).hexdigest() if valid_digest else "0" * 64,
    }))


@pytest.fixture
def route():
    return TARGET


@pytest.fixture
def state(tmp_path, route):
    directory = tmp_path / "spark-pi-morning"
    directory.mkdir()
    spool = tmp_path / "spool"
    spool.mkdir()
    (spool / KEY).write_text(json.dumps([True, BODY]))
    _pin(tmp_path, BODY)
    marker = tmp_path / "spark-pi-night.enabled"
    marker.write_bytes(b"synthetic armed marker")
    with sqlite3.connect(directory / "receipts.sqlite3") as db:
        db.execute("""CREATE TABLE inbox (day TEXT PRIMARY KEY, key TEXT UNIQUE, chat INTEGER,
                   thread INTEGER, state TEXT, wakes INTEGER, planned INTEGER, ack TEXT,
                   reservation_retained INTEGER, finished_utc TEXT)""")
        db.execute("INSERT INTO inbox VALUES (?,?,?,?,'ambiguous',1,2,'[]',1,?)",
                   (DAY, KEY, *route, "2026-12-17T06:30:00Z"))
    return tmp_path


def _deliver(state, send, *, day=DAY, key=KEY, topic_status="unresolved", route=TARGET):
    return helper.deliver(day, key, topic_status=topic_status, send=send, state_dir=state,
                          spool=state / "spool", pin_root=state / "pins", clock=lambda: NOW, route=route)


def _fallback(state):
    return state / "spark-pi-morning" / "fallback"


def _receipt(state):
    return json.loads((_fallback(state) / f"{DAY}.direct-receipt.json").read_bytes())


def _assert_private(state, capsys, caplog, record):
    outward = capsys.readouterr()
    metadata = b"".join(path.read_bytes() for path in _fallback(state).iterdir() if path.is_file())
    for private_value in (SECRET, TOKEN, "private upstream exception"):
        assert private_value not in outward.out + outward.err + caplog.text + json.dumps(record)
        assert private_value.encode() not in metadata
    assert (state / "spark-pi-night.enabled").read_bytes() == b"synthetic armed marker"


@pytest.fixture
def api(state, route):
    calls = []
    effects = []
    planned = []
    entered, release = Event(), Event()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def do_POST(self):
            assert self.path == f"/bot{TOKEN}/sendMessage"
            args = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
            calls.append(args)
            claim = json.loads((_fallback(state) / f"{DAY}.claim").read_bytes())
            assert claim["status"] == "started" and claim["attempted"] == 0
            assert _receipt(state)["attempted"] == len(calls)
            plan = planned.pop(0) if planned else "ok"
            effects.append(args)
            if plan == "hold":
                entered.set()
                assert release.wait(5)
            if plan == "lose":
                self.connection.shutdown(socket.SHUT_RDWR)
                self.close_connection = True
                return
            result = {
                "chat": {"id": route[0] + (plan == "wrong-chat")},
                "message_thread_id": route[1] + (plan == "wrong-topic"),
                "message_id": 101 if plan == "duplicate-id" else 100 + len(effects),
                "date": int(NOW.timestamp()), "text": args["text"],
                "entities": args.get("entities", []),
            }
            if plan == "trim":
                result["text"] = result["text"].strip(" \t\r\n")
            if plan == "mutate":
                result["text"] = result["text"].replace("private", "changed", 1)
            if plan == "redirect":
                self.send_response(307)
                self.send_header("Location", "/must-not-follow")
                self.end_headers()
                return
            packet = json.dumps({"ok": True, "result": result}).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(packet)))
            self.end_headers()
            self.wfile.write(packet)

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        worker = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        worker.start()
        try:
            def connect(host, *, timeout):
                assert host == "api.telegram.org"
                return HTTPConnection("127.0.0.1", server.server_port, timeout=timeout)

            yield helper._bot_send(TOKEN, route=route, connect=connect, interval=0), calls, effects, planned, entered, release
        finally:
            release.set()
            server.shutdown()
            worker.join()


@pytest.mark.parametrize("route", [TARGET, (-1000123456789, 875)])
def test_retained_ambiguity_posts_once_to_exact_target(state, api, capsys, caplog, route):
    send, calls, effects, planned, entered, release = api
    planned[:] = ["hold", "trim"]
    before = (state / "spark-pi-morning" / "receipts.sqlite3").read_bytes()
    with ThreadPoolExecutor() as pool:
        first = pool.submit(_deliver, state, send, route=route)
        try:
            assert entered.wait(5)
            assert _deliver(state, send, route=route) == {"status": "already_claimed"}
        finally:
            release.set()
        record = first.result(timeout=5)
    assert record == _receipt(state)
    assert record == {
        "day": DAY, "chat_id": route[0], "message_thread_id": route[1], "status": "posted",
        "planned": 2, "attempted": 2, "accepted": 2, "telegram_message_ids": [101, 102],
        "telegram_posted_utc": NOW.isoformat(), "normalized_edge_parts": 1, "updated_utc": NOW.isoformat(),
    }
    assert len(calls) == len(effects) == 2
    assert all((part["chat_id"], part["message_thread_id"]) == route for part in calls)
    assert all(len(part["text"].encode("utf-16-le")) <= 6800 for part in calls)
    assert "".join(part["text"] for part in calls) == "Daniel\n\n" + BODY
    assert calls[0]["entities"][0]["length"] == 6 and not calls[0]["disable_notification"]
    assert "entities" not in calls[1] and calls[1]["disable_notification"]
    assert all("parse_mode" not in part and part["link_preview_options"]["is_disabled"] for part in calls)
    assert _deliver(state, send, route=route) == {"status": "already_claimed"}
    assert len(calls) == 2
    assert (state / "spark-pi-morning" / "receipts.sqlite3").read_bytes() == before
    _assert_private(state, capsys, caplog, record)


@pytest.mark.parametrize("plan", ["wrong-chat", "wrong-topic", "lose", "mutate", "redirect"])
def test_uncertain_first_send_never_replays(state, api, capsys, caplog, plan):
    send, calls, _, planned, _, _ = api
    planned[:] = [plan]
    record = _deliver(state, send)
    assert record == _receipt(state)
    assert record["status"] == "unknown" and record["attempted"] == 1 and record["accepted"] == 0
    assert record["telegram_message_ids"] == []
    assert _deliver(state, send) == {"status": "already_claimed"}
    assert len(calls) == 1
    _assert_private(state, capsys, caplog, record)


@pytest.mark.parametrize("plan", ["lose", "duplicate-id"])
def test_partial_delivery_retains_only_confirmed_ids(state, api, capsys, caplog, plan):
    send, calls, _, planned, _, _ = api
    planned[:] = ["ok", plan]
    record = _deliver(state, send)
    assert record == _receipt(state)
    assert record["status"] == "partial" and record["attempted"] == 2 and record["accepted"] == 1
    assert record["telegram_message_ids"] == [101]
    assert _deliver(state, send) == {"status": "already_claimed"}
    assert len(calls) == 2
    _assert_private(state, capsys, caplog, record)


def test_legacy_claim_is_never_transferred_or_overwritten(state, api):
    send, calls, *_ = api
    _fallback(state).mkdir()
    claim = _fallback(state) / f"{DAY}.claim"
    claim.write_bytes(b"legacy reservation, publication not known")
    assert _deliver(state, send) == {"status": "already_claimed"}
    assert claim.read_bytes() == b"legacy reservation, publication not known"
    assert not calls


@pytest.mark.parametrize("column, value", [
    ("reservation_retained", 0), ("state", "claimed"), ("state", "one"), ("state", "zero"),
    ("finished_utc", None), ("finished_utc", "2026-12-17T06:29:59"),
    ("finished_utc", "2026-12-17T06:30:00.001Z"), ("thread", 61234),
])
def test_receipt_must_be_exact_retained_terminal_and_past_deadline(state, api, column, value):
    send, calls, *_ = api
    with sqlite3.connect(state / "spark-pi-morning" / "receipts.sqlite3") as db:
        db.execute(f"UPDATE inbox SET {column}=?", (value,))
    assert _deliver(state, send) == {"status": "ineligible"}
    assert not calls and not _fallback(state).exists()


@pytest.mark.parametrize("override", [{"day": "2026-12-16"}, {"key": "b" * 32}, {"topic_status": ""}])
def test_exact_warsaw_day_key_and_operator_assertion_required(state, api, override):
    send, calls, *_ = api
    assert _deliver(state, send, **override) == {"status": "ineligible"}
    assert not calls and not _fallback(state).exists()


def test_retained_terminal_zero_uses_matching_spool_and_digest_pin_without_tag(state, api):
    send, calls, *_ = api
    with sqlite3.connect(state / "spark-pi-morning" / "receipts.sqlite3") as db:
        db.execute("UPDATE inbox SET state='zero',wakes=2")
    (state / "spool" / KEY).write_text(json.dumps([False, SECRET]))
    _pin(state, SECRET, tag=False)
    assert _deliver(state, send)["status"] == "posted"
    assert len(calls) == 1 and calls[0]["text"] == SECRET
    assert "entities" not in calls[0] and calls[0]["disable_notification"]


@pytest.mark.parametrize("fault", ["missing-spool", "missing-pin", "bad-digest", "changed-body", "changed-tag"])
def test_both_sealed_sources_must_verify_and_agree(state, api, fault):
    send, calls, *_ = api
    if fault == "missing-spool":
        (state / "spool" / KEY).unlink()
    elif fault == "missing-pin":
        (state / "pins" / "managed-morning-index" / f"{DAY}.json").unlink()
    else:
        _pin(state, BODY + ("substitute" if fault == "changed-body" else ""),
             tag=fault != "changed-tag", valid_digest=fault != "bad-digest")
    assert _deliver(state, send) == {"status": "unavailable"}
    assert not calls and not _fallback(state).exists()


@pytest.mark.parametrize("route", [(-1000123456789, 875)])
def test_fixture_route_rejects_source_outside_fixture(state, api, route):
    send, calls, *_ = api
    result = helper.deliver(DAY, KEY, topic_status="unresolved", send=send, state_dir=state,
                            spool=state / "spool", pin_root=state.parent / "outside-fixture",
                            clock=lambda: NOW, route=route)
    assert result == {"status": "ineligible"}
    assert not calls and not _fallback(state).exists()


def test_bound_bot_sender_rejects_route_mismatch_before_connect():
    def must_not_connect(*_args, **_kwargs):
        pytest.fail("a transport with the wrong bound route connected")

    send = helper._bot_send(TOKEN, connect=must_not_connect)
    with pytest.raises(ValueError):
        send(SECRET, False, target=(-1000123456789, 875))


def test_private_exceptions_are_not_logged(state, capsys, caplog):
    def fail(_text, _mention, *, target):
        assert target == TARGET
        raise RuntimeError(f"private upstream exception: {SECRET}")

    assert _deliver(state, fail)["status"] == "unknown"
    _assert_private(state, capsys, caplog, _receipt(state))


def test_disarmed_reservation_blocks_direct_fallback(state, api):
    send, calls, *_ = api
    (state / "spark-pi-night.enabled").unlink()
    assert _deliver(state, send) == {"status": "ineligible"}
    assert not calls and not _fallback(state).exists()


def test_original_present_durably_blocks_fallback(state, api):
    send, calls, *_ = api
    assert _deliver(state, send, topic_status="present") == {"status": "original_present"}
    assert _deliver(state, send, topic_status="unresolved") == {"status": "already_claimed"}
    assert not calls


def test_notice_readback_rejects_partial_result_and_wrong_key(state, api):
    send, calls, _, planned, _, _ = api
    planned[:] = ["ok", "lose"]
    assert _deliver(state, send)["status"] == "partial"
    lookup = dict(state_dir=state, clock=lambda: NOW)
    assert helper.posted_receipt(DAY, KEY, **lookup) == {"status": "not_verified"}
    assert helper.posted_receipt(DAY, "b" * 32, **lookup) == {"status": "ineligible"}
    assert len(calls) == 2
