"""Keep sessions that predate the 500K default on their old budget (obs-115).

When OBS's default context budget dropped from the model's own window (1M for
Claude) to 500K, sessions already running could sit above the new line: resumed
under it, they would compact or be checkpoint-stopped at once. Daniel's rule
(2026-12-10): existing sessions keep their budget until their next checkpoint
or reset. A checkpoint or reset starts a new session, and a native compaction
empties the context, so a session's birth (its first row, or its last
compact_boundary) decides: born before the cutover, it keeps the model's own
window; born after, it gets the new default. Forks and recoveries copy their
source rows unchanged (timestamps included), so a fork of an old session is old
too; and any session whose last call already holds more than the new line keeps
the window whatever its age (keeps_model_window).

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


@lru_cache(maxsize=1024)
def _scan(path: str, revision: int, core: bool) -> tuple[float | None, float | None, int | None]:
    """(first timestamp, last compact_boundary timestamp, last call's context tokens)."""
    first = boundary = None
    last_ctx: int | None = None
    try:
        from obs_agent.context_jsonl import committed_lines
        with open(path, "rb") as fh:
            for n, raw in enumerate(committed_lines(fh, core=core)):
                if first is None and n < _HEAD_ROWS and b'"timestamp"' in raw:
                    try:
                        row = json.loads(raw)
                        first = _parse_ts(row.get("timestamp")) if isinstance(row, dict) else None
                    except (ValueError, UnicodeDecodeError):
                        pass
                if b'"compact_boundary"' in raw:
                    try:
                        row = json.loads(raw)
                    except (ValueError, UnicodeDecodeError):
                        continue
                    if isinstance(row, dict) and row.get("subtype") == "compact_boundary":
                        ts = _parse_ts(row.get("timestamp"))
                        if ts is not None:
                            boundary = ts
                            last_ctx = 0  # the history before it is gone
                elif b'"usage"' in raw and b'"assistant"' in raw:
                    try:
                        row = json.loads(raw)
                    except (ValueError, UnicodeDecodeError):
                        continue
                    msg = row.get("message") if isinstance(row, dict) else None
                    usage = msg.get("usage") if isinstance(msg, dict) else None
                    if isinstance(usage, dict):
                        ctx = sum(int(usage.get(k) or 0) for k in (
                            "input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens"))
                        if ctx:
                            last_ctx = ctx
    except OSError:
        return None, None, None
    del revision  # cache key only
    return first, boundary, last_ctx


def keeps_model_window(
    *, session_id: str | None, cwd: Path, state_dir: Path | None, line_tokens: int,
) -> bool:
    """Whether a session must keep the model's own window instead of the default.

    Daniel 2026-12-10: existing sessions keep their budget until their next
    checkpoint or reset; nobody is forced over the line. So a session keeps the
    window when any of these holds:

    * its last call's context is already above ``line_tokens`` (the new
      checkpoint line): a fork, recovery or resume that copied a large history,
      including a fork of an explicit [1m] session whose suffix the transcript
      does not carry;
    * it began before the cutover and has not compacted since (a native
      compaction after the cutover counts as its reset: context is small then);
    * it has history but the cutover cannot be read or recorded (fail toward the
      larger budget, never toward pushing a session over).

    A fresh session (no id, or no transcript yet: no history to push over) gets
    the default.
    """
    if not session_id:
        return False
    from obs_agent.context_jsonl import find_session_jsonl, uses_core_fence

    path = find_session_jsonl(session_id=session_id, cwd=cwd)
    if path is None:
        return False
    try:
        # Neither an in-place commit nor a handback needs to change the size.
        with path.open('rb') as fh:
            revision = os.fstat(fh.fileno()).st_ctime_ns
            core = uses_core_fence(fh)
    except OSError:
        return True
    first, boundary, last_ctx = _scan(str(path), revision, core)
    if last_ctx is not None and last_ctx > line_tokens:
        return True
    if state_dir is None or not Path(state_dir).is_dir():
        return first is not None
    cutover = cutover_timestamp(state_dir)
    if cutover is None:
        return first is not None
    birth = boundary if boundary is not None else first
    return birth is not None and birth < cutover
