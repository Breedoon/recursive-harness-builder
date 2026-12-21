"""Per-client turn provenance shared with the local cache proxy."""

# CACHE-PREFIX WARNING: this module supplies per-turn request settings.

from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
from pathlib import Path

HEADER = "x-obs-turn-key"
SPARK_ROUTE_HEADER = "x-obs-spark-route-key"
_SPARK_ROLES = ("pi", "check-ins-root")
STATE_DIR = Path(os.environ.get("OBS_TURN_PRIORITY_DIR", "/workspace/runtime/state/obs-turn-priority"))
_KEY = re.compile(r"[0-9a-f]{32}\Z")
_LEASES: dict[str, int] = {}


def _process_start(pid: int) -> str:
    stat = Path(f"/proc/{pid}/stat").read_text()
    return stat[stat.rfind(")") + 2:].split()[19]


def set_foreground(key: str, foreground: bool) -> None:
    """Publish only active foreground turns; absent or invalid means background."""
    _set_lease(key, f"obs-turn-{key}" if foreground else None)


def set_spark_route_role(key: str, role: str | None) -> None:
    if role is not None and role not in _SPARK_ROLES:
        raise ValueError("unknown Spark route role")
    _set_lease(key, f"obs-spark-{role}-{key}" if role is not None else None)


def _set_lease(key: str, name: str | None) -> None:
    if not _KEY.fullmatch(key):
        return
    path = STATE_DIR / key
    # The marker is only a locator. Closing the live lease revokes it even if unlink fails.
    old = _LEASES.pop(key, None)
    if old is not None:
        os.close(old)
    if name is None:
        try:
            path.unlink(missing_ok=True)
        except OSError:
            pass
        return
    fd = None
    temporary = STATE_DIR / (key + "." + secrets.token_hex(16))
    try:
        STATE_DIR.mkdir(parents=True, exist_ok=True, mode=0o700)
        pid = os.getpid()
        fd = os.memfd_create(name, os.MFD_CLOEXEC)
        temporary.write_text(json.dumps({"pid": pid, "start": _process_start(pid), "fd": fd}))
        os.replace(temporary, path)
        _LEASES[key], fd = fd, None
    except (AttributeError, OSError, ValueError, IndexError):
        pass
    finally:
        if fd is not None:
            os.close(fd)
        try:
            temporary.unlink(missing_ok=True)
        except OSError:
            pass


def _lease_link(key: str | None) -> str | None:
    if not isinstance(key, str) or not _KEY.fullmatch(key):
        return None
    try:
        record = json.loads((STATE_DIR / key).read_text())
        pid, fd = record["pid"], record["fd"]
        if not isinstance(pid, int) or pid <= 0 or not isinstance(fd, int) or fd < 0:
            return None
        if record["start"] != _process_start(pid):
            return None
        return os.readlink(f"/proc/{pid}/fd/{fd}")
    except (OSError, ValueError, TypeError, KeyError, IndexError):
        return None


def priority(key: str | None) -> str:
    return "foreground" if _lease_link(key) == f"/memfd:obs-turn-{key} (deleted)" else "background"


def spark_route_role(key: str | None) -> str | None:
    link = _lease_link(key)
    return next((role for role in _SPARK_ROLES if link == f"/memfd:obs-spark-{role}-{key} (deleted)"), None)


def set_manual(key: str, enabled: bool) -> bool:
    """Scheduling hint only. Never satisfies priority() or a route-role check."""
    manual = hashlib.sha256(("manual:" + key).encode()).hexdigest()[:32]
    _set_lease(manual, f"obs-manual-{manual}" if enabled else None)
    return manual in _LEASES


def manual_priority(key: str | None) -> bool:
    if not isinstance(key, str) or not _KEY.fullmatch(key):
        return False
    manual = hashlib.sha256(("manual:" + key).encode()).hexdigest()[:32]
    return _lease_link(manual) == f"/memfd:obs-manual-{manual} (deleted)"
