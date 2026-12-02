"""Per-client turn provenance shared with the local cache proxy."""

# CACHE-PREFIX WARNING: this module supplies per-turn request settings.

from __future__ import annotations

import json
import os
import re
import secrets
from pathlib import Path

HEADER = "x-obs-turn-key"
STATE_DIR = Path(os.environ.get("OBS_TURN_PRIORITY_DIR", "/workspace/runtime/state/obs-turn-priority"))
_KEY = re.compile(r"[0-9a-f]{32}\Z")
_LEASES: dict[str, int] = {}


def _process_start(pid: int) -> str:
    stat = Path(f"/proc/{pid}/stat").read_text()
    return stat[stat.rfind(")") + 2:].split()[19]


def set_foreground(key: str, foreground: bool) -> None:
    """Publish only active foreground turns; absent or invalid means background."""
    if not _KEY.fullmatch(key):
        return
    path = STATE_DIR / key
    # The marker is only a locator. Closing the live lease revokes it even if unlink fails.
    old = _LEASES.pop(key, None)
    if old is not None:
        os.close(old)
    if not foreground:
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
        fd = os.memfd_create(f"obs-turn-{key}", os.MFD_CLOEXEC)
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


def priority(key: str | None) -> str:
    if not isinstance(key, str) or not _KEY.fullmatch(key):
        return "background"
    try:
        record = json.loads((STATE_DIR / key).read_text())
        pid, fd = record["pid"], record["fd"]
        if not isinstance(pid, int) or pid <= 0 or not isinstance(fd, int) or fd < 0:
            return "background"
        if record["start"] != _process_start(pid):
            return "background"
        link = os.readlink(f"/proc/{pid}/fd/{fd}")
        return "foreground" if link == f"/memfd:obs-turn-{key} (deleted)" else "background"
    except (OSError, ValueError, TypeError, KeyError, IndexError):
        return "background"
