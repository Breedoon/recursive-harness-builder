"""A text that asks Daniel for a step agents do themselves stays unsent once the Stop hook has refused it (vault-2792).

The check itself is the vault's try_first.py. Its Stop hook refuses the last text of a turn and leaves the text's
fingerprint in `drop/`; the agent goes on, and OBS must not send what was refused. One refusal holds back one text once:
the same words later, after a real try, go out. Anything unexpected sends the text.
"""
import hashlib
import json
import logging
import os
import re
import time
from pathlib import Path

logger = logging.getLogger(__name__)
STATE = Path(os.environ.get("OBS_TRY_FIRST_STATE", "/workspace/runtime/state/try-first"))
FRESH_SECONDS = 900      # the agent goes on right after the refusal
_used: dict[str, int] = {}


def refused(text: str, session_id: str | None) -> bool:
    """Did the Stop hook just refuse exactly this text of this session? True once per refusal."""
    try:
        if not text.strip():
            return False
        name = hashlib.sha256(re.sub(r"\s+", "", text).encode()).hexdigest()
        path = STATE / "drop" / name
        if not path.exists():
            return False
        written = path.stat().st_mtime_ns
        session = json.loads(path.read_text()).get("session")
        if _used.get(name) == written or time.time() - written / 1e9 > FRESH_SECONDS:
            return False
        if session and session_id and session != session_id:
            return False
        _used[name] = written
        return True
    except Exception:
        logger.warning("[held_texts] refusal not readable; the text is sent", exc_info=True)
        return False
