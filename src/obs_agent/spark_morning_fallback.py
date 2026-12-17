"""One-shot retained PI delivery, called by the attested local OBS route."""
from __future__ import annotations
from contextlib import closing
from datetime import date, datetime, timedelta, timezone
import hashlib
from http.client import HTTPSConnection
import json
import os
from pathlib import Path
import re
import sqlite3
import tempfile
from time import monotonic, sleep

from obs_agent.spark_morning import HEADER
from obs_agent.spark_night import CHECK_INS_ROOT_ROUTE, ENABLE, PROOF, WARSAW

SPOOL = PROOF.parent / "managed-morning"
PIN_ROOT = Path("/workspace/runtime/git/obs-artifacts/Drafts/Artifacts/2026-10-19-17-24-pi")
REQUEST_PREFIX = "pi-direct-fallback "
REQUEST = re.compile(r"pi-direct-fallback (\d{4}-\d{2}-\d{2}) ([0-9a-f]{32}) (present|absent|unresolved|receipt)")
KEY = re.compile(r"[0-9a-f]{32}")
UTC = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|\+00:00)")
HEADING = re.compile(rb"## Sent to the trunk \([^()\r\n]+\)")
EDGE_WHITESPACE = " \t\r\n"
PART_UTF16_BYTES = 6800
MENTION_USER = 227177188


def _now():
    return datetime.now(timezone.utc)


def _eligible(db_path: Path, day: str, key: str, now: datetime, route: tuple[int, int], *, delay=30) -> bool:
    with closing(sqlite3.connect(db_path.as_uri() + "?mode=ro", uri=True)) as db:
        row = db.execute(
            "SELECT chat, thread, state, wakes, reservation_retained, finished_utc "
            "FROM inbox WHERE day=? AND key=?", (day, key),
        ).fetchone()
    if row is None:
        return False
    chat, thread, state, wakes, retained, finished = row
    if ((chat, thread) != route or retained != 1
            or not (state == "ambiguous" and wakes in (1, 2) or state == "zero" and wakes == 2)
            or not isinstance(finished, str) or not UTC.fullmatch(finished)):
        return False
    observed = datetime.fromisoformat(finished)
    return now - observed >= timedelta(minutes=delay)


def posted_receipt(day: str, key: str, *, state_dir=ENABLE.parent, clock=_now) -> dict:
    """Repair the root's notice from durable metadata only; never send to Telegram."""
    route = CHECK_INS_ROOT_ROUTE
    now = clock()
    directory = state_dir / "spark-pi-morning"
    if (date.fromisoformat(day).isoformat() != day or not KEY.fullmatch(key)
            or not _eligible(directory / "receipts.sqlite3", day, key, now, route, delay=0)):
        return {"status": "ineligible"}
    path = directory / "fallback" / f"{day}.direct-receipt.json"
    if not path.is_file():
        return {"status": "not_verified"}
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW), "rb") as handle:
        record = json.load(handle)
    ids, sent_at = record.get("telegram_message_ids"), record.get("telegram_posted_utc")
    if (record.get("status") != "posted" or record.get("day") != day
            or (record.get("chat_id"), record.get("message_thread_id")) != route
            or not isinstance(ids, list) or not ids or any(type(i) is not int or i <= 0 for i in ids)
            or len(set(ids)) != len(ids) or not len(ids) == record.get("accepted")
            == record.get("attempted") == record.get("planned")
            or not isinstance(sent_at, str) or not UTC.fullmatch(sent_at)):
        return {"status": "not_verified"}
    return {"status": "posted", "day": day, "chat_id": route[0], "message_thread_id": route[1],
            "telegram_message_ids": ids, "telegram_posted_utc": sent_at}


def _pinned_body(root: Path, day: str) -> tuple[bool, str]:
    index = root / "managed-morning-index" / f"{day}.json"
    if index.resolve(strict=True) != index or not index.is_file():
        raise ValueError
    record = json.loads(index.read_bytes())
    if (record.keys() != {"delivery_date", "morning_md", "start_line", "end_line", "sha256"}
            or record["delivery_date"] != day):
        raise ValueError
    source = Path(record["morning_md"])
    first, last = record["start_line"], record["end_line"]
    if (source.name != "morning.md" or source.resolve(strict=True) != source or not source.is_file()
            or not source.is_relative_to(root) or source.relative_to(root).parts[0] == index.parent.name
            or type(first) is not int or type(last) is not int):
        raise ValueError
    lines = source.read_bytes().split(b"\n")
    if not 2 <= first < last < len(lines):
        raise ValueError
    before = first - 2
    while before >= 0 and not lines[before].strip():
        before -= 1
    raw = b"\n".join(lines[first - 1:last])  # Inclusive span, without its one separator LF.
    if before < 0 or not HEADING.fullmatch(lines[before]) or hashlib.sha256(raw).hexdigest() != record["sha256"]:
        raise ValueError
    header, _, body = raw.decode("utf-8").partition("\n")
    matched = HEADER.fullmatch(header)
    if not matched or matched[1] != day or not body.strip():
        raise ValueError
    return matched[2] == "yes", body


def _body(spool: Path, pin_root: Path, day: str, key: str) -> tuple[bool, str]:
    with os.fdopen(os.open(spool / key, os.O_RDONLY | os.O_NOFOLLOW), "rb") as source:
        record = json.load(source)
    pinned = _pinned_body(pin_root, day)
    if (not isinstance(record, list) or len(record) != 2 or type(record[0]) is not bool
            or tuple(record) != pinned):
        raise ValueError
    return pinned


def _parts(body: str, tag: bool) -> list[str]:
    """Split the original plaintext on conservative UTF-16 boundaries without trimming."""
    message = "Daniel\n\n" + body if tag else body
    chunks = []
    while len(wire := message.encode("utf-16-le")) > PART_UTF16_BYTES:
        limit = len(wire[:PART_UTF16_BYTES].decode("utf-16-le", errors="ignore"))
        end = next((i for i in range(limit, max(0, limit - 128), -1)
                    if not message[i - 1].isspace() and not message[i].isspace()), limit)
        chunks.append(message[:end])
        message = message[end:]
    chunks.append(message)
    if any(not chunk.strip(EDGE_WHITESPACE) for chunk in chunks):
        raise ValueError
    return chunks


def _bot_send(token: str, *, route=CHECK_INS_ROOT_ROUTE, connect=HTTPSConnection, interval=1.2):
    if not re.fullmatch(r"[0-9]+:[A-Za-z0-9_-]+", token):
        raise ValueError
    next_send = 0.0

    def send(text: str, mention: bool, *, target: tuple[int, int]) -> dict:
        nonlocal next_send
        if target != route:
            raise ValueError
        if (delay := next_send - monotonic()) > 0:
            sleep(delay)
        next_send = monotonic() + interval
        chat, thread = route
        request = {
            "chat_id": chat, "message_thread_id": thread, "text": text,
            "disable_notification": not mention, "link_preview_options": {"is_disabled": True},
        }
        if mention:
            request["entities"] = [{"type": "text_mention", "offset": 0, "length": 6,
                                    "user": {"id": MENTION_USER, "is_bot": False, "first_name": "Daniel"}}]
        # http.client follows no redirects and makes no application-level retries.
        conn = connect("api.telegram.org", timeout=20)
        try:
            conn.request("POST", f"/bot{token}/sendMessage", json.dumps(request).encode("utf-8"),
                         {"Content-Type": "application/json"})
            with conn.getresponse() as response:
                if response.status != 200:
                    raise ValueError
                packet = json.loads(response.read(256 * 1024))
                if packet.get("ok") is not True:
                    raise ValueError
                return packet["result"]
        finally:
            conn.close()

    return send


def _confirm(result: dict, chunk: str, mention: bool, accepted: list[int],
             route: tuple[int, int]) -> tuple[int, str, bool]:
    chat, thread = route
    message_id, sent_text, sent_at = result["message_id"], result["text"], result["date"]
    if (result["chat"]["id"] != chat or result["message_thread_id"] != thread
            or type(message_id) is not int or message_id <= 0 or message_id in accepted
            or not isinstance(sent_text, str) or type(sent_at) is not int or sent_at <= 0):
        raise ValueError
    # Telegram may trim ASCII whitespace at a message's edges. Send the original
    # unchanged, allow only that edge normalization on readback, and record it.
    # No interior whitespace, Unicode, Markdown, or other substitutions match.
    trimmed = sent_text != chunk
    if trimmed and sent_text != chunk.strip(EDGE_WHITESPACE):
        raise ValueError
    if mention and not any(entity.get("type") == "text_mention" and entity.get("offset") == 0
                           and entity.get("length") == 6 and entity.get("user", {}).get("id") == MENTION_USER
                           for entity in result.get("entities", [])):
        raise ValueError
    return message_id, datetime.fromtimestamp(sent_at, timezone.utc).isoformat(), trimmed


def _sync_dir(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _write(handle, record: dict) -> None:
    handle.write(json.dumps(record) + "\n")
    handle.flush()
    os.fsync(handle.fileno())


def _save(path: Path, record: dict) -> None:
    with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, delete=False) as handle:
        temp = Path(handle.name)
        try:
            _write(handle, record)
            os.replace(temp, path)
            _sync_dir(path.parent)
        finally:
            temp.unlink(missing_ok=True)


def deliver(day: str, key: str, *, topic_status: str, send, state_dir=ENABLE.parent,
            spool=SPOOL, pin_root=PIN_ROOT, clock=_now, route=CHECK_INS_ROOT_ROUTE) -> dict:
    """Apply the exact local root's history decision to the retained date/key."""
    started = False
    try:
        now = clock()
        if (topic_status not in {"present", "absent", "unresolved"} or date.fromisoformat(day).isoformat() != day
                or now.astimezone(WARSAW).date().isoformat() != day or not KEY.fullmatch(key)):
            return {"status": "ineligible"}
        directory = state_dir / "spark-pi-morning"
        db_path = directory / "receipts.sqlite3"
        fallback = directory / "fallback"
        if (not isinstance(route, tuple) or len(route) != 2 or any(type(i) is not int for i in route)
                or route[0] >= 0 or route[1] <= 0):
            return {"status": "ineligible"}
        if route != CHECK_INS_ROOT_ROUTE:
            root = state_dir.resolve()
            live_roots = (ENABLE.parent, PROOF.parent, PIN_ROOT)
            if (any(root.is_relative_to(live) or live.is_relative_to(root) for live in live_roots)
                    or any(not p.resolve().is_relative_to(root) for p in (db_path, fallback, spool, pin_root))):
                return {"status": "ineligible"}
        claim = fallback / f"{day}.claim"
        receipt = fallback / f"{day}.direct-receipt.json"
        if os.path.lexists(claim) or os.path.lexists(receipt):
            return {"status": "already_claimed"}
        present = topic_status == "present"
        if ((not present and not (state_dir / ENABLE.name).is_file())
                or not _eligible(db_path, day, key, now, route, delay=30 if topic_status == "unresolved" else 0)):
            return {"status": "ineligible"}
        tag, parts = False, []
        if not present:
            tag, body = _body(spool, pin_root, day, key)
            parts = _parts(body, tag)
        fallback.mkdir(mode=0o700, exist_ok=True)
        _sync_dir(directory)
        if fallback.is_symlink():
            raise ValueError
        chat, thread = route
        record = {
            "day": day, "chat_id": chat, "message_thread_id": thread,
            "status": "original_present" if present else "started",
            "planned": len(parts), "attempted": 0, "accepted": 0, "telegram_message_ids": [],
            "telegram_posted_utc": None, "normalized_edge_parts": 0, "updated_utc": now.isoformat(),
        }
        # Any legacy, concurrent, interrupted or completed claim blocks. Never
        # delete/replace this file, regardless of which side of send failed.
        try:
            fd = os.open(claim, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        except FileExistsError:
            return {"status": "already_claimed"}
        started = True
        with os.fdopen(fd, "w") as handle:
            _write(handle, record)
        _sync_dir(fallback)
        if present:
            return {"status": "original_present"}
        _save(receipt, record)
        for index, chunk in enumerate(parts):
            record["attempted"] = index + 1
            record["updated_utc"] = clock().isoformat()
            _save(receipt, record)
            try:
                mention = tag and index == 0
                message_id, posted_at, trimmed = _confirm(send(chunk, mention, target=route), chunk, mention,
                                                          record["telegram_message_ids"], route)
            except Exception:
                record["status"] = "partial" if record["accepted"] else "unknown"
                record["updated_utc"] = clock().isoformat()
                _save(receipt, record)
                return record
            record["telegram_message_ids"].append(message_id)
            record["accepted"] += 1
            record["telegram_posted_utc"] = posted_at
            record["normalized_edge_parts"] += int(trimmed)
            record["status"] = "posted" if record["accepted"] == len(parts) else "started"
            record["updated_utc"] = clock().isoformat()
            _save(receipt, record)
        return record
    except (Exception, KeyboardInterrupt):
        # Exception messages, paths, Telegram responses, token and body must not
        # cross to stdout, stderr, an inbox, or a traceback.
        return {"status": "interrupted" if started else "unavailable"}
