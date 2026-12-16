"""Fleet-down detector and its machine-readable state file (bead obs-89).

On 2026-11-10 the ``/workspace`` tree became unreadable and every agent turn failed.
OBS posted one raw error per topic, then logged "repeat failure, error message
suppressed" 21 times, and the fleet was silent for 80 minutes until Daniel noticed.
This module is the missing signal: when the same infrastructure error class hits
:attr:`FleetHealth.min_routes` different routes inside :attr:`FleetHealth.window_seconds`,
the fleet is "down"; when turns work again it is "ok" again.

Pure logic plus one atomic JSON file; no Telegram, no asyncio. ``telegram.py`` feeds it
the outcome of every route turn (``record_failure`` / ``record_success``), posts the one
message a transition asks for, and flushes the file. The host watchdog ``obs-fleetwatch``
reads the file from outside the container (see ``docs/fleet-health.md``).

Not a cache-prefix change: nothing here touches a request, history or a session.
"""
from __future__ import annotations

import errno
import json
import logging
import os
import re
import tempfile
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable
from zoneinfo import ZoneInfo

from obs_agent import credit_limit as _credit_limit
from obs_agent.spark_night import RESERVED as _SPARK_RESERVED

logger = logging.getLogger(__name__)

SCHEMA = 1
STATE_OK = "ok"
STATE_DOWN = "fleet_down"

# Evidence (obs-89, INVESTIGATION-report.md section B and STAB-B-report.md): the 2026-11-10 outage
# killed 15 mid-turn routes with 502 "Permission denied" within 5.5 minutes of the first error
# (14:55:26-15:00:52) and 21 routes in all; the hook, replay and Spark failures that followed were
# the same permission denial. In the 2026-12-11..13 production logs the only burst was 24 routes in
# two minutes (CLIs killed with SIGTERM during a headroom incident); a single route erroring
# otherwise happened zero times in two days. Five routes in five minutes catches the first and
# stays far above one flaky topic or a few ordinary API errors.
DEFAULT_MIN_ROUTES = 5
DEFAULT_WINDOW_SECONDS = 300.0
# Routes that must have worked again, after failing in this episode, before the all-clear.
RECOVER_ROUTES = 2
# A second "fleet down" line is not sent while the last line Daniel got is already a "fleet down"
# one, unless this long has passed. A down line that follows a sent all-clear is always sent.
REPOST_COOLDOWN_SECONDS = 600.0
# "Working again" is posted only after the fleet has stayed ok this long, so a flap says nothing
# misleading; a re-trip inside it cancels the pending line.
RECOVERY_DWELL_SECONDS = 300.0
HEARTBEAT_SECONDS = 60.0
# After a failed write (for example while /workspace is unreadable) the next try waits this long.
WRITE_RETRY_SECONDS = 5.0
# An owed "working again" about an episode older than this is dropped silently at start: a dateless line
# about a day-old outage would only confuse.
OWED_LINE_MAX_AGE_SECONDS = 24 * 3600.0
# A fleet_down left in the file by a process that died is trusted for this long after its last update.
RESTORE_MAX_AGE_SECONDS = 6 * 3600.0
# An owed "working again" about an episode older than this is dropped silently at start: a line with
# only a clock time about a day-old outage would confuse more than it tells.
OWED_LINE_MAX_AGE_SECONDS = 24 * 3600.0
_CHAIN_DEPTH = 8

_PERMISSION_RX = re.compile(r"permission denied|\bEACCES\b|\bEPERM\b|PermissionError|operation not permitted", re.I)
_DISK_RX = re.compile(r"no space left on device|\bENOSPC\b|disk quota exceeded", re.I)
_READONLY_RX = re.compile(r"read-only file ?system|\bEROFS\b", re.I)
_FILES_RX = re.compile(r"too many open files|\bEMFILE\b|\bENFILE\b", re.I)
_MEMORY_RX = re.compile(r"cannot allocate memory|\bENOMEM\b|out of memory|MemoryError", re.I)
_AUTH_RX = re.compile(
    r"API Error:\s*40[13]\b|oauth (?:access )?token (?:has been )?(?:revoked|expired)|authentication_error|"
    r"invalid x-api-key|invalid api key",
    re.I,
)
_UPSTREAM_RX = re.compile(
    r"API Error:\s*5\d\d\b|overloaded_error|\bbad gateway\b|\bservice unavailable\b|\bgateway time-?out\b|"
    r"\bupstream (?:error|connect)",
    re.I,
)
_CONNECTION_RX = re.compile(
    r"connection (?:refused|reset|aborted)|\bConnectError\b|name or service not known|"
    r"temporary failure in name resolution|network is unreachable|cannot reach|connect timeout|"
    r"\bECONNREFUSED\b|\bECONNRESET\b",
    re.I,
)
_KILLED_RX = re.compile(r"exit code:?\s*(?:143|137|-15|-9)\b", re.I)
_CRASHED_RX = re.compile(r"exit code:?\s*-?\d+", re.I)
# Errors that are about one request or one quota, never about the fleet's footing.
_ORDINARY_RX = re.compile(
    r"prompt is too long|context (?:window|length)|exceed(?:s|ed)? the context|request was aborted|"
    r"API Error:\s*4(?:00|04|08|13|22|29)\b|rate[ _-]?limit|too many requests|content (?:filter|policy)|"
    r"invalid_request_error|interrupted|\bcancell?ed\b",
    re.I,
)
# The Spark proxy's PI night reservation (vault-2069) refuses non-PI local requests with a 403
# permission_error carrying this text. It is an intended state, not a broken credential: on
# 2026-12-16 00:38Z five local GLM routes refused this way read as "auth-failed" and Daniel was told
# agents were failing across the board (ops-1192).
_SPARK_RESERVED_RX = re.compile(re.escape(_SPARK_RESERVED[:40]), re.I)

_ERRNO_CLASS = {
    errno.EACCES: "permission-denied",
    errno.EPERM: "permission-denied",
    errno.ENOSPC: "disk-full",
    errno.EDQUOT: "disk-full",
    errno.EROFS: "read-only-filesystem",
    errno.EMFILE: "too-many-open-files",
    errno.ENFILE: "too-many-open-files",
    errno.ENOMEM: "out-of-memory",
    errno.ECONNREFUSED: "connection-failed",
    errno.ECONNRESET: "connection-failed",
}


def _chain(exc: BaseException | None) -> list[BaseException]:
    out: list[BaseException] = []
    seen: set[int] = set()
    while exc is not None and id(exc) not in seen and len(out) < _CHAIN_DEPTH:
        out.append(exc)
        seen.add(id(exc))
        exc = exc.__cause__ or exc.__context__
    return out


def classify_error(error_text: str | None, exc: BaseException | None = None) -> str | None:
    """Name the infrastructure error class of a failed turn, or None for an ordinary failure.

    None means "one request's problem" (quota, rate limit, oversized prompt, a 4xx the caller
    caused, an interrupt) and is never counted towards a fleet-down. An exception with no
    recognizable shape counts under ``error:<ExceptionName>``: the same unknown exception on
    five routes in five minutes is a shared cause. Unrecognized plain error text is ordinary.
    """
    chain = _chain(exc)
    texts = [error_text or ""] + [f"{type(e).__name__}: {e}" for e in chain]
    blob = "\n".join(texts)
    if _credit_limit.is_credit_limit_error(blob) or _SPARK_RESERVED_RX.search(blob):
        return None
    for e in chain:
        if isinstance(e, MemoryError):
            return "out-of-memory"
        number = getattr(e, "errno", None)
        if isinstance(e, OSError) and number in _ERRNO_CLASS:
            return _ERRNO_CLASS[number]
        if isinstance(e, PermissionError):
            return "permission-denied"
    for rx, name in (
        (_PERMISSION_RX, "permission-denied"),
        (_DISK_RX, "disk-full"),
        (_READONLY_RX, "read-only-filesystem"),
        (_FILES_RX, "too-many-open-files"),
        (_MEMORY_RX, "out-of-memory"),
        (_AUTH_RX, "auth-failed"),
        (_UPSTREAM_RX, "upstream-5xx"),
        (_CONNECTION_RX, "connection-failed"),
        (_KILLED_RX, "cli-killed"),
    ):
        if rx.search(blob):
            return name
    if any(isinstance(e, ConnectionError) for e in chain):
        return "connection-failed"
    if _ORDINARY_RX.search(blob):
        return None
    if _CRASHED_RX.search(blob):
        return "cli-crashed"
    if chain:
        return f"error:{type(chain[0]).__name__}"
    return None


def _clock_text(epoch: float, zone: str = "Europe/Warsaw") -> str:
    return datetime.fromtimestamp(epoch, ZoneInfo(zone)).strftime("%H:%M")


def down_message(since_epoch: float) -> str:
    """The one line Daniel gets when the fleet goes down (his local clock, no jargon)."""
    return f"Agents are failing across the board since {_clock_text(since_epoch)}. Checking."


def recovered_message(since_epoch: float) -> str:
    return f"Agents are working again (they were failing since {_clock_text(since_epoch)})."


@dataclass(frozen=True)
class Transition:
    """What a call changed. ``kind``: ``down``; ``recovered`` (state back to ok, never announced);
    ``all_clear`` (the fleet stayed ok for the dwell: the one "working again" line)."""

    kind: str
    since: float
    error_class: str
    routes: int
    announce: bool  # the caller posts a message for this one


def _iso(epoch: float | None) -> str | None:
    if epoch is None:
        return None
    return datetime.fromtimestamp(epoch, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def atomic_write_json(path: Path, data: dict) -> None:
    """Write ``data`` so a reader sees the old file or the new one, never a torn one."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=path.name + ".", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w") as fh:
            json.dump(data, fh, indent=1, sort_keys=True)
            fh.write("\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp, 0o644)  # the host watchdog reads it as root, other readers as themselves
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


class FleetHealth:
    """Counts distinct failing routes per error class in a sliding window; owns the state file."""

    def __init__(
        self,
        path: Path | str | None,
        *,
        min_routes: int = DEFAULT_MIN_ROUTES,
        window_seconds: float = DEFAULT_WINDOW_SECONDS,
        recover_routes: int = RECOVER_ROUTES,
        repost_cooldown_seconds: float = REPOST_COOLDOWN_SECONDS,
        recovery_dwell_seconds: float = RECOVERY_DWELL_SECONDS,
        heartbeat_seconds: float = HEARTBEAT_SECONDS,
        clock: Callable[[], float] = time.time,
        pid: int | None = None,
    ) -> None:
        self.path = Path(path) if path else None
        self.min_routes = max(int(min_routes), 1)
        self.window_seconds = float(window_seconds)
        self.recover_routes = max(int(recover_routes), 1)
        self.repost_cooldown_seconds = float(repost_cooldown_seconds)
        self.recovery_dwell_seconds = float(recovery_dwell_seconds)
        self.heartbeat_seconds = float(heartbeat_seconds)
        self._clock = clock
        self._pid = os.getpid() if pid is None else pid
        now = clock()
        self.started = now
        self.state = STATE_OK
        self.since = now
        self.error_class: str | None = None
        self.last_failure: float | None = None
        self.last_success: float | None = None
        self._failures: dict[str, dict[object, float]] = {}  # class -> route -> last failure time
        self._episode_class: str | None = None
        self._seq = 0  # event order, so a failure and a success in the same clock tick still compare
        self._fail_last: dict[object, tuple[float, int]] = {}  # this episode, tripped class only
        self._ok_last: dict[object, int] = {}
        self._restored = False
        # What Daniel last heard from us: "down", "all_clear" or None, when, and the since in that line.
        self._last_kind: str | None = None
        self._last_post: float | None = None
        self._since_said: float | None = None
        self._pending_clear: float | None = None  # when the state went back to ok, awaiting the dwell
        self._dirty = True
        self._last_flush = 0.0
        self._last_write_error = 0.0
        self._retry_after = 0.0
        self._restore()

    # ------------------------------------------------------------------ persistence
    def _restore(self) -> None:
        """Carry what Daniel was last told across an OBS restart.

        A ``fleet_down`` is trusted for a few hours. Independently of the state, a file that says a
        "failing" line was sent without a later "working again" (``owes_all_clear``) keeps that debt:
        the 5-minute ok dwell restarts from this start and the line is sent when it completes, and a
        second "failing" line is not sent for the same outage.
        """
        if self.path is None:
            return
        try:
            data = json.loads(self.path.read_text())
            if not isinstance(data, dict):  # valid JSON, wrong shape: treated like a corrupt file
                return
            state = data.get("state")
            owes = bool(data.get("owes_all_clear", state == STATE_DOWN))
            said = data.get("since_said_epoch")
            if state == STATE_DOWN:
                updated = float(data["updated_epoch"])
                if self.started - updated > RESTORE_MAX_AGE_SECONDS:
                    state = None
                else:
                    self.since = float(data["since_epoch"])
                    self.error_class = str(data.get("error_class") or "unknown")
            if said is not None:
                said = float(said)
        except (OSError, ValueError, KeyError, TypeError):
            return
        if owes and said is None and state == STATE_DOWN:
            said = self.since
        if owes and said is not None and self.started - said > OWED_LINE_MAX_AGE_SECONDS:
            logger.warning("[fleet_health] dropping an owed working-again line about an episode over a day old")
            owes = False
            self._dirty = True
        if state == STATE_DOWN:
            self.state = STATE_DOWN
            self._episode_class = self.error_class
            self._restored = True
            logger.warning("[fleet_health] restored fleet_down since=%s class=%s", _iso(self.since), self.error_class)
        if owes and said is not None:
            self._last_kind = "down"  # the "failing" line from before the restart is still the last word
            self._last_post = self.started
            self._since_said = said
            if self.state == STATE_OK:
                self._pending_clear = self.started  # the ok dwell starts again from this start
                logger.warning("[fleet_health] restored: a failing line is owed its working-again line")
            self._dirty = True

    def snapshot(self) -> dict:
        """The state file's content (schema in docs/fleet-health.md)."""
        now = self._clock()
        self._prune(now)
        cls, routes = self._leading()
        return {
            "schema": SCHEMA,
            "state": self.state,
            "since": _iso(self.since),
            "since_epoch": round(self.since, 3),
            "error_class": cls,
            "routes": routes,
            "threshold_routes": self.min_routes,
            "window_seconds": self.window_seconds,
            "last_failure": _iso(self.last_failure),
            "last_success": _iso(self.last_success),
            "updated": _iso(now),
            "updated_epoch": round(now, 3),
            "started": _iso(self.started),
            "pid": self._pid,
            "owes_all_clear": self._last_kind == "down",
            "since_said_epoch": None if self._since_said is None else round(self._since_said, 3),
        }

    def needs_flush(self) -> bool:
        """A write is due: immediately after a state change, otherwise one heartbeat per minute."""
        now = self._clock()
        if self.path is None or now < self._retry_after:
            return False
        return self._dirty or (now - self._last_flush) >= self.heartbeat_seconds

    def prepare_flush(self) -> dict | None:
        """Build the next file content. Call on the thread that owns the detector (the event loop);
        hand the result to :func:`atomic_write_json` anywhere, then report with :meth:`note_write`."""
        self._dirty = False
        self._last_flush = self._clock()
        return None if self.path is None else self.snapshot()

    def note_write(self, error: BaseException | None) -> bool:
        """Record the outcome of a write. A failure stays dirty, retries after 5 s, logs once a minute."""
        if error is None:
            return True
        self._dirty = True
        self._retry_after = self._last_flush + WRITE_RETRY_SECONDS
        if self._last_flush - self._last_write_error >= 60.0:
            self._last_write_error = self._last_flush
            logger.warning("[fleet_health] state file write failed path=%s: %s", self.path, error)
        return False

    def flush(self) -> bool:
        """prepare + write + note in one call, all on the calling thread. Never raises."""
        data = self.prepare_flush()
        if data is None:
            return False
        try:
            atomic_write_json(self.path, data)
        except Exception as exc:
            return self.note_write(exc)
        return self.note_write(None)

    # ------------------------------------------------------------------ detector
    def _prune(self, now: float) -> None:
        horizon = now - self.window_seconds
        for cls in list(self._failures):
            routes = {r: t for r, t in self._failures[cls].items() if t >= horizon}
            if routes:
                self._failures[cls] = routes
            else:
                del self._failures[cls]

    def _leading(self) -> tuple[str | None, int]:
        if self.state == STATE_DOWN and self._episode_class:
            if self._restored and not self._fail_last:
                return self._episode_class, 0
            return self._episode_class, len(self._still_failing(self._clock()))
        best: tuple[str | None, int] = (None, 0)
        for cls, routes in self._failures.items():
            if len(routes) > best[1]:
                best = (cls, len(routes))
        return best

    def _still_failing(self, now: float) -> list[object]:
        horizon = now - self.window_seconds
        return [
            r for r, (t, seq) in self._fail_last.items()
            if t >= horizon and seq > self._ok_last.get(r, -1)
        ]

    def record_failure(self, route: object, error_class: str | None) -> Transition | None:
        """A turn on ``route`` failed with ``error_class`` (None = ordinary failure, not counted)."""
        if error_class is None:
            return None
        now = self._clock()
        self.last_failure = now
        self._failures.setdefault(error_class, {})[route] = now
        self._prune(now)
        if self.state == STATE_DOWN:
            if error_class == self._episode_class:
                self._seq += 1
                self._fail_last[route] = (now, self._seq)
            return self._maybe_recover(now)
        routes = self._failures.get(error_class, {})
        if len(routes) < self.min_routes:
            return None
        return self._trip(now, error_class, routes)

    def _trip(self, now: float, error_class: str, routes: dict[object, float]) -> Transition:
        self.state = STATE_DOWN
        self.since = min(routes.values())
        self.error_class = error_class
        self._episode_class = error_class
        self._fail_last = {r: (t, 0) for r, t in routes.items()}
        self._ok_last = {}
        self._restored = False
        self._pending_clear = None  # a re-trip cancels a "working again" line that was still waiting
        announce = (
            self._last_kind != "down"
            or self._last_post is None
            or now - self._last_post >= self.repost_cooldown_seconds
        )
        if announce:
            self._last_kind, self._last_post, self._since_said = "down", now, self.since
        self._dirty = True
        logger.error(
            "[fleet_health] FLEET DOWN class=%s routes=%d since=%s announce=%s",
            error_class, len(routes), _iso(self.since), announce,
        )
        return Transition("down", self.since, error_class, len(routes), announce)

    def record_success(self, route: object) -> Transition | None:
        """A real model turn on ``route`` finished without error."""
        now = self._clock()
        self.last_success = now
        if self.state != STATE_DOWN:
            return None
        self._seq += 1
        self._ok_last[route] = self._seq
        return self._maybe_recover(now)

    def tick(self) -> Transition | None:
        """Called periodically: lets old failures age out (and so can recover) and, once the fleet
        has stayed ok for the dwell, returns the single ``all_clear`` that says so."""
        now = self._clock()
        self._prune(now)
        if self.state == STATE_DOWN:
            return self._maybe_recover(now)
        if self._pending_clear is not None and now - self._pending_clear >= self.recovery_dwell_seconds:
            self._pending_clear = None
            since = self._since_said if self._since_said is not None else self.since
            self._last_kind, self._last_post = "all_clear", now
            self._dirty = True
            return Transition("all_clear", since, "", 0, True)
        return None

    def _maybe_recover(self, now: float) -> Transition | None:
        if self.state != STATE_DOWN:
            return None
        if self._restored:
            worked = len(self._ok_last)
        else:
            worked = sum(1 for r, seq in self._ok_last.items() if r in self._fail_last and seq > self._fail_last[r][1])
        if worked < self.recover_routes or len(self._still_failing(now)) >= self.min_routes:
            return None
        since, cls = self.since, self._episode_class or "unknown"
        routes = len(self._ok_last)
        self.state = STATE_OK
        self.since = now
        self.error_class = None
        self._episode_class = None
        self._fail_last = {}
        self._ok_last = {}
        self._failures.pop(cls, None)  # the per-topic counts of the old episode start over
        self._restored = False
        self._pending_clear = now if self._last_kind == "down" else None
        self._dirty = True
        logger.warning("[fleet_health] fleet recovered class=%s routes_working=%d", cls, routes)
        return Transition("recovered", since, cls, routes, False)


def from_env(state_dir: Path, *, clock: Callable[[], float] = time.time) -> FleetHealth:
    """Build the detector for a daemon whose state directory is ``state_dir``.

    ``OBS_FLEET_HEALTH_FILE`` overrides the file (empty string: no file),
    ``OBS_FLEET_DOWN_ROUTES`` and ``OBS_FLEET_DOWN_WINDOW_SECONDS`` the threshold.
    """
    raw = os.environ.get("OBS_FLEET_HEALTH_FILE")
    path = Path(raw) if raw else (None if raw == "" else state_dir / "fleet-health.json")

    def _num(name: str, default: float) -> float:
        try:
            return float(os.environ.get(name, "") or default)
        except ValueError:
            return default

    return FleetHealth(
        path,
        min_routes=int(_num("OBS_FLEET_DOWN_ROUTES", DEFAULT_MIN_ROUTES)),
        window_seconds=_num("OBS_FLEET_DOWN_WINDOW_SECONDS", DEFAULT_WINDOW_SECONDS),
        clock=clock,
    )
