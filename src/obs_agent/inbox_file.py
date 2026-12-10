"""Cross-process serialization and atomic persistence for OBS inbox JSON files.

Every writer must use the same lock for a read/modify/write transaction. This
module alone does not make legacy writers safe until all of them are migrated.
"""
from __future__ import annotations

import asyncio
import contextlib
import fcntl
import json
import os
import stat
import tempfile
from pathlib import Path
from typing import Iterator


def _lock_fd(path: Path) -> int:
    path.parent.mkdir(parents=True, exist_ok=True)
    lock_dir = path.parent / ".locks"
    lock_dir.mkdir(mode=0o700, exist_ok=True)
    return os.open(lock_dir / (path.name + ".lock"), os.O_CREAT | os.O_RDWR, 0o600)


@contextlib.contextmanager
def inbox_transaction(path: Path) -> Iterator[None]:
    fd = _lock_fd(path)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


@contextlib.asynccontextmanager
async def async_inbox_transaction(path: Path):
    fd = _lock_fd(path)
    try:
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                await asyncio.sleep(0.05)
        yield
    finally:
        os.close(fd)


def write_inbox_atomic(path: Path, entries: list) -> None:
    data = json.dumps(entries, ensure_ascii=True).encode("utf-8")
    fd, name = tempfile.mkstemp(prefix="." + path.name + ".", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as handle:
            if path.exists():
                os.fchmod(handle.fileno(), stat.S_IMODE(path.stat().st_mode))
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(name, path)
        directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(name)


def remove_inbox(path: Path) -> None:
    path.unlink(missing_ok=True)
    directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(directory)
    finally:
        os.close(directory)


def _external_matches(entries: list, delivery_id: str, message: dict) -> bool:
    existing = [item for item in entries if item.get("_obs_delivery_id") == delivery_id]
    if not existing:
        return False
    ignored = {"_obs_delivery_id", "read", "replied"}
    if len(existing) != 1 or ({key: value for key, value in existing[0].items() if key not in ignored}
                              != {key: value for key, value in message.items() if key not in ignored}):
        raise ValueError("external delivery id conflicts with existing message")
    return True


def external_inbox_contains(path: Path, delivery_id: str, message: dict) -> bool:
    if not delivery_id or "_obs_delivery_id" in message:
        raise ValueError("a new external delivery requires a unique id")
    with inbox_transaction(path):
        if not path.exists():
            return False
        entries = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(entries, list) or not all(isinstance(item, dict) for item in entries):
            raise ValueError("inbox must contain a list of messages")
        return _external_matches(entries, delivery_id, message)


def append_external_once(path: Path, delivery_id: str, message: dict) -> bool:
    if not delivery_id or "_obs_delivery_id" in message:
        raise ValueError("a new external delivery requires a unique id")
    with inbox_transaction(path):
        if path.exists():
            entries = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(entries, list) or not all(isinstance(item, dict) for item in entries):
                raise ValueError("inbox must contain a list of messages")
        else:
            entries = []
        if _external_matches(entries, delivery_id, message):
            return False
        entries.append({**message, "_obs_delivery_id": delivery_id})
        write_inbox_atomic(path, entries)
        return True
