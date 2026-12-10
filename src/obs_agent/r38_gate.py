"""R38 gate (obs-76.3): a local recording agent's words reach a hosted model only as a fixed status shape.

Daniel's R38 (2026-11-26): hosted and API models never read his recordings, their transcripts or anything
derived from them. A local agent that reads them may send a hosted agent only a status such as ``Done``, or,
when its launcher asked for them, Daniel's exact words to agents as quoted lines. Prompt rules alone did not
hold (a final reply on 2026-12-09 07:23Z and an inbox message on 2026-12-10 06:26Z), so OBS enforces it.

How it works:

* A route is *marked* when it is launched with ``env={"OBS_R38_RECORDING_LOCAL": "status"|"quotes"}`` (the
  key is removed from the child's environment), when it is launched by or forked from a marked route, or when
  it receives a marked route's words unfiltered because it is itself local. Marks persist across restarts and
  never clear by themselves; ``python -m obs_agent.r38_gate`` lists, sets and clears them.
* A marked route runs only on a local model: OBS refuses to launch one on a hosted model.
* Whatever a marked route sends to a recipient that is not a local model (a hosted parent's completion
  notice, a hosted caller's AgentTaskOutput, a hosted or unknown inbox recipient, an external script) passes
  :func:`gate_text`. The text passes only if its first line is exactly one status word and, in ``quotes``
  mode, every further line is one quoted line. The wording is never judged: anything else is *held*. The
  hosted side gets the status word (or "Status withheld") and a hold id; the full text goes to a 0600 file
  under ``<state>/r38-held/`` for a local model or Daniel.
* Logs carry the hold id, surface, sender, recipient and length, never the text.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import secrets
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

ENV_MARKER = "OBS_R38_RECORDING_LOCAL"
MODE_STATUS = "status"
MODE_QUOTES = "quotes"
_MODES = (MODE_STATUS, MODE_QUOTES)
# PASS/FAIL: a local recording check reports a verdict only (deliverable gate).
STATUSES = ("Done", "Blocked", "Failed", "Running", "Waiting", "Stopped", "Started", "PASS", "FAIL")
_STATUS_BY_KEY = {s.lower(): s for s in STATUSES}
MAX_QUOTE_LINES = 12
MAX_QUOTE_CHARS = 600
# One whole line: optional "Daniel:" / "Daniel to agents:" label, then one pair of straight or curly double
# quotes around text that contains no double quote of either kind.
_QUOTE_LINE = re.compile(
    r'^(?:Daniel(?: to agents)?:\s*)?(?:"([^"\u201c\u201d]{1,%d})"|\u201c([^"\u201c\u201d]{1,%d})\u201d)$'
    % (MAX_QUOTE_CHARS, MAX_QUOTE_CHARS)
)
WITHHELD_STATUS = "Status withheld"


def parse_mode(value: Any) -> str | None:
    """Launch marker value -> mode. Empty means unmarked; an unknown value is an error, never a guess."""
    if value is None:
        return None
    text = str(value).strip().lower()
    if not text or text in {"0", "false", "no", "off", "none"}:
        return None
    if text in {"1", "true", "yes", "on"}:
        return MODE_STATUS
    if text in _MODES:
        return text
    raise ValueError(f"{ENV_MARKER} must be 'status' or 'quotes', not {value!r}")


def stricter(a: str | None, b: str | None) -> str | None:
    if a is None:
        return b
    if b is None:
        return a
    return MODE_STATUS if MODE_STATUS in (a, b) else MODE_QUOTES


def is_local_model(model: Any) -> bool:
    """Same rule as maintenance_restart.is_local_model: local models are named ``local-*``."""
    return isinstance(model, str) and model.strip().lower().startswith("local-")


def _status_word(line: str) -> str | None:
    key = line.strip().rstrip(".").strip().lower()
    return _STATUS_BY_KEY.get(key)


@dataclass(frozen=True)
class GateResult:
    passed: bool
    text: str  # what may go to the hosted side when passed
    status: str | None  # the status word when the first line was one


def gate_text(text: str | None, mode: str) -> GateResult:
    """Shape check only. Never inspects meaning; anything outside the fixed shape fails."""
    lines = [line.strip() for line in str(text or "").strip().splitlines() if line.strip()]
    if not lines:
        return GateResult(True, "", None)
    status = _status_word(lines[0])
    if status is None:
        return GateResult(False, "", None)
    rest = lines[1:]
    if not rest:
        return GateResult(True, status, status)
    if mode != MODE_QUOTES or len(rest) > MAX_QUOTE_LINES:
        return GateResult(False, "", status)
    quotes: list[str] = []
    for line in rest:
        match = _QUOTE_LINE.match(line)
        if match is None:
            return GateResult(False, "", status)
        quotes.append('Daniel to agents: "%s"' % (match.group(1) or match.group(2)))
    return GateResult(True, "\n".join([status, *quotes]), status)


def held_notice(status: str | None, hold_id: str | None) -> str:
    where = f"held locally as {hold_id}" if hold_id else "dropped (it could not be stored)"
    return (
        f"{status or WITHHELD_STATUS}. (R38 gate: the sender reads Daniel's recordings, so the rest of its "
        f"text was {where}; only a local model or Daniel may read it.)"
    )


class R38Store:
    """Marks (route key -> mode) and held texts, under the OBS state directory."""

    def __init__(self, state_dir: Path) -> None:
        self.state_dir = Path(state_dir)
        self.marks_path = self.state_dir / "r38-marks.json"
        self.held_dir = self.state_dir / "r38-held"
        self._lock = threading.Lock()
        self._marks: dict[str, dict[str, Any]] = {}
        # A marks file that exists but cannot be read leaves the store degraded: every local route then
        # counts as marked, so a lost mark can only over-filter local-to-hosted text, never let it through.
        self.degraded = False
        self._mtime_ns: int | None = None
        # One hold per distinct (text, recipient), so repeated AgentTaskOutput polls do not pile up files.
        # Digests stay in memory only.
        self._held_ids: dict[str, str] = {}
        self._load()

    @staticmethod
    def route_key(chat_id: int, thread_id: int | None) -> str:
        return f"{int(chat_id)}:{'' if thread_id is None else int(thread_id)}"

    @staticmethod
    def session_key(session_id: str) -> str:
        return f"session:{str(session_id).strip()}"

    def _load(self) -> None:
        try:
            self._mtime_ns = self.marks_path.stat().st_mtime_ns
            raw = self.marks_path.read_text(encoding="utf-8")
        except FileNotFoundError:
            self._mtime_ns = None
            return
        except OSError:
            logger.error("[r38] marks file unreadable; every local route counts as marked", exc_info=True)
            self.degraded = True
            return
        try:
            data = json.loads(raw)
            if not isinstance(data, dict):
                raise ValueError("not an object")
            self._marks = {
                str(k): v for k, v in data.items() if isinstance(v, dict) and v.get("mode") in _MODES
            }
            self.degraded = False
        except ValueError:
            logger.error("[r38] marks file corrupt; every local route counts as marked")
            self.degraded = True

    def _refresh(self) -> None:
        """Pick up changes made by another process (the CLI below); a stat per call."""
        try:
            mtime = self.marks_path.stat().st_mtime_ns
        except FileNotFoundError:
            mtime = None
        except OSError:
            return
        if mtime != self._mtime_ns:
            self._load()

    def _save(self) -> None:
        self.state_dir.mkdir(parents=True, exist_ok=True)
        tmp = self.marks_path.with_name(self.marks_path.name + f".tmp{os.getpid()}")
        with tmp.open("w", encoding="utf-8") as stream:
            json.dump(self._marks, stream, ensure_ascii=True, indent=1, sort_keys=True)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp, self.marks_path)
        self._mtime_ns = self.marks_path.stat().st_mtime_ns

    def mode(self, key: str) -> str | None:
        with self._lock:
            self._refresh()
            entry = self._marks.get(key)
        return entry.get("mode") if entry else None

    def mark(self, key: str, mode: str, *, reason: str) -> str:
        """Set or tighten a mark; returns the resulting mode. A mark never loosens here."""
        if mode not in _MODES:
            raise ValueError(f"unknown R38 mode {mode!r}")
        with self._lock:
            self._refresh()
            current = (self._marks.get(key) or {}).get("mode")
            new = stricter(current, mode)
            if new != current:
                self._marks[key] = {"mode": new, "reason": reason, "at": round(time.time(), 3)}
                if not self.degraded:  # never overwrite an unreadable file and lose the marks in it
                    try:
                        self._save()
                    except OSError:
                        # Kept in memory: this process still gates; delivery must not break on a disk error.
                        logger.error("[r38] could not save marks; mark kept in memory only", exc_info=True)
                logger.info("[r38] marked route=%s mode=%s reason=%s", key, new, reason)
        return new

    def clear(self, key: str) -> bool:
        with self._lock:
            self._refresh()
            if self.degraded:
                raise RuntimeError(f"{self.marks_path} is unreadable; repair it before clearing marks")
            removed = self._marks.pop(key, None) is not None
            if removed:
                self._save()
        return removed

    def all_marks(self) -> dict[str, dict[str, Any]]:
        with self._lock:
            self._refresh()
            return {k: dict(v) for k, v in self._marks.items()}

    def hold(self, text: str, *, surface: str, sender: str, recipient: str) -> str | None:
        """Keep a withheld text in a private file; return its id (None if it could not be written)."""
        hold_id = f"r38-{time.strftime('%Y%m%dT%H%M%SZ', time.gmtime())}-{secrets.token_hex(4)}"
        try:
            self.held_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
            path = self.held_dir / f"{hold_id}.json"
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                json.dump(
                    {"id": hold_id, "surface": surface, "sender": sender, "recipient": recipient,
                     "at": time.time(), "text": text},
                    stream, ensure_ascii=False,
                )
        except OSError:
            logger.error("[r38] could not store held text id=%s surface=%s sender=%s recipient=%s chars=%d",
                         hold_id, surface, sender, recipient, len(text or ""))
            return None
        logger.warning("[r38] held id=%s surface=%s sender=%s recipient=%s chars=%d",
                       hold_id, surface, sender, recipient, len(text or ""))
        return hold_id

    def filter_outbound(self, text: str | None, mode: str, *, surface: str, sender: str, recipient: str) -> str:
        """What a hosted recipient may receive from a route marked with ``mode``."""
        result = gate_text(text, mode)
        if result.passed:
            return result.text
        digest = hashlib.sha256(f"{sender}\0{recipient}\0{text or ''}".encode("utf-8", "replace")).hexdigest()
        hold_id = self._held_ids.get(digest)
        if hold_id is None:
            hold_id = self.hold(str(text or ""), surface=surface, sender=sender, recipient=recipient)
            if hold_id is not None:
                if len(self._held_ids) > 4096:
                    self._held_ids.clear()
                self._held_ids[digest] = hold_id
        return held_notice(result.status, hold_id)


def _main(argv: list[str] | None = None) -> int:
    import argparse

    ap = argparse.ArgumentParser(description="List, set or clear R38 route marks (obs-76.3).")
    ap.add_argument("--state-dir", default=os.environ.get("OBS_STATE_DIR", "/workspace/runtime/state"))
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("list")
    m = sub.add_parser("mark")
    m.add_argument("route", help="chat_id:thread_id")
    m.add_argument("--mode", choices=_MODES, default=MODE_STATUS)
    m.add_argument("--reason", default="manual")
    c = sub.add_parser("clear")
    c.add_argument("route")
    a = ap.parse_args(argv)
    store = R38Store(Path(a.state_dir))
    if a.cmd == "list":
        print(json.dumps(store.all_marks(), indent=1, sort_keys=True))
    elif a.cmd == "mark":
        print(store.mark(a.route, a.mode, reason=a.reason))
    else:
        print("cleared" if store.clear(a.route) else "not marked")
    return 0


if __name__ == "__main__":
    raise SystemExit(_main())
