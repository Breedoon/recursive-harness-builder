"""Keep sessions that predate the 500K default on their old budget (obs-115).

When OBS's default context budget dropped from the model's own window (1M for
Claude) to 500K, sessions already running could sit above the new line: resumed
under it, they would compact or be checkpoint-stopped at once. Daniel's rule
(2026-12-10): existing sessions keep their budget until their next checkpoint
or reset. A checkpoint or reset starts a new session, so a session's birth time
decides: a session whose transcript began before the cutover keeps the model's
own window; one that began after gets the new default. Forks and recoveries
copy their source rows unchanged (timestamps included), so a fork of an old
session is old too, which is what a fork that copied a large history needs.

The cutover is the first time this code planned any session; it is written once
to ``context-default-cutover.json`` beside the OBS state database (never
overwritten; delete it only to move the cutover deliberately).
"""

from __future__ import annotations

import json
import logging
import os
from datetime import datetime, timezone
from functools import lru_cache
from pathlib import Path

logger = logging.getLogger(__name__)

CUTOVER_FILENAME = "context-default-cutover.json"
_HEAD_ROWS = 50


def _parse_ts(value: object) -> float | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def cutover_timestamp(state_dir: Path, *, now: float | None = None) -> float | None:
    """The cutover time, recording it now if this is the first call. None if unknown."""
    path = Path(state_dir) / CUTOVER_FILENAME
    try:
        data = json.loads(path.read_text())
        ts = _parse_ts(data.get("cutover"))
        if ts is not None:
            return ts
    except FileNotFoundError:
        pass
    except (OSError, ValueError, AttributeError) as exc:
        logger.warning("context default cutover unreadable at %s: %s", path, exc)
        return None
    stamp = datetime.fromtimestamp(now if now is not None else datetime.now(timezone.utc).timestamp(), timezone.utc)
    record = {
        "cutover": stamp.isoformat().replace("+00:00", "Z"),
        "why": "obs-115: sessions born before this keep the model's own window until their next checkpoint or reset",
    }
    try:
        tmp = path.with_suffix(f".tmp{os.getpid()}")
        tmp.write_text(json.dumps(record) + "\n")
        try:
            os.link(tmp, path)  # first writer wins; never overwrite an existing cutover
        except FileExistsError:
            pass
        finally:
            tmp.unlink(missing_ok=True)
        return cutover_timestamp(state_dir, now=now) if path.exists() else None
    except OSError as exc:
        logger.warning("could not record context default cutover at %s: %s", path, exc)
        return None


@lru_cache(maxsize=4096)
def _birth_cached(path: str, size_hint: int) -> float | None:
    del size_hint  # part of the cache key only: a file that was empty may gain rows
    try:
        with open(path, "rb") as fh:
            for n, raw in enumerate(fh):
                if n >= _HEAD_ROWS:
                    break
                if b'"timestamp"' not in raw:
                    continue
                try:
                    row = json.loads(raw)
                except (ValueError, UnicodeDecodeError):
                    continue
                ts = _parse_ts(row.get("timestamp")) if isinstance(row, dict) else None
                if ts is not None:
                    return ts
    except OSError:
        return None
    return None


def session_birth(jsonl_path: Path | None) -> float | None:
    """Timestamp of the first timestamped row in a session transcript."""
    if jsonl_path is None:
        return None
    try:
        size = Path(jsonl_path).stat().st_size
    except OSError:
        return None
    birth = _birth_cached(str(jsonl_path), 0 if size == 0 else 1)
    return birth


def predates_cutover(*, session_id: str | None, cwd: Path, state_dir: Path | None) -> bool:
    """True when this session began before the 500K default took effect.

    Unknown (no session id, no transcript, no state dir) means False: a session
    that cannot be shown to be old is a new one and gets the new default.
    """
    if state_dir is None or not Path(state_dir).is_dir():
        return False
    from obs_agent.context_jsonl import find_session_jsonl

    # Recorded on the first plan of any session, fresh ones included, so no
    # session planned by this code can have been born before the cutover.
    cutover = cutover_timestamp(state_dir)
    if cutover is None or not session_id:
        return False
    birth = session_birth(find_session_jsonl(session_id=session_id, cwd=cwd))
    return birth is not None and birth < cutover
