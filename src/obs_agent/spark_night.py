"""Warsaw PI reservation for the shared Sparks (vault-2069). No content reads."""

from __future__ import annotations

from datetime import datetime, time, timedelta, timezone
from pathlib import Path
import sqlite3
from zoneinfo import ZoneInfo

PI_TEAM = "2026-10-19-17-24-pi"
PI_RUNNER_ROUTE = (-1003941618845, 104051)
CHECK_INS_ROOT_ROUTE = (-1003941618845, 79605)
ENABLE = Path("/workspace/runtime/state/spark-pi-night.enabled")
PROOF = Path("/workspace/runtime/personal-intelligence/proof")
STATE_DB = Path("/workspace/runtime/state/telegram-state.sqlite3")
WARSAW = ZoneInfo("Europe/Warsaw")
RESERVED = "Sparks are reserved for the nightly PI run until it finishes or 08:00 Warsaw. Use a hosted model if the task permits, or resume after the reservation."


def is_reservation_error(text: str | None) -> bool:
    return bool(text and RESERVED[:40].casefold() in text.casefold())


def disarm(*, enable: Path = ENABLE) -> None:
    """The enable marker is the only mutable control; in-flight work is untouched."""
    enable.unlink(missing_ok=True)


def phase(now: datetime | None = None, *, enable: Path = ENABLE, proof: Path = PROOF) -> str:
    """off, drain (01:30), cutoff (01:55), or pi (02:00 until done/08:00)."""
    local = (now or datetime.now(timezone.utc)).astimezone(WARSAW)
    clock = local.time()
    if not time(1, 30) <= clock < time(8):
        return "off"
    try:
        enable.stat()
    except FileNotFoundError:
        return "off"
    try:
        (proof / (local.date() - timedelta(days=1)).isoformat() / "night.json").stat()
    except FileNotFoundError:
        pass
    else:
        return "off"
    if clock >= time(2):
        return "pi"
    return "cutoff" if clock >= time(1, 55) else "drain"


def session_team(session_id: str, *, db: Path = STATE_DB) -> str | None:
    """Return the trusted PI launch scope for a uniquely bound live session, or None."""
    if not session_id:
        return None
    con = sqlite3.connect(f"{db.as_uri()}?mode=ro", uri=True, timeout=0.25)
    try:
        rows = con.execute(
            "select chat_id, thread_id, spark_night_pi from route_state where session_id=? limit 2",
            (session_id,),
        ).fetchall()
        if len(rows) != 1:
            return None
        chat_id, thread_id, pi_at_birth = rows[0]
        return PI_TEAM if (chat_id, thread_id) == PI_RUNNER_ROUTE or pi_at_birth == 1 else None
    finally:
        con.close()
